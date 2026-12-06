"""In-memory run tracker: run memory, working memory and validated strategy updates."""

from __future__ import annotations

import math
import re
from typing import Any

from spiremind.agent.deck import DeckAnalyzer
from spiremind.agent.route import chosen_route_horizon
from spiremind.domain.decision import (
    CardCatalog,
    CombatFeedback,
    MemoryContext,
    RunIntent,
    RunMemory,
    StrategyUpdate,
    WorkingMemory,
)
from spiremind.domain.state import Action, ActionKind, GameState, Scene, in_combat, owner_for

ANALYSIS_FIELDS = (
    "archetype_scores",
    "needs",
    "strengths",
    "weaknesses",
    "elite_readiness",
    "derived_metrics",
)

# Run-memory fields exposed to each decision owner's prompt.
VIEWS = {
    "combat": ("archetype_scores", "boss_plan", "potion_policy", "derived_metrics", "intent"),
    "run": (
        "needs",
        "strengths",
        "weaknesses",
        "archetype_scores",
        "boss_plan",
        "potion_policy",
        "gold_policy",
        "route_preferences",
        "route_horizon",
        "elite_readiness",
        "derived_metrics",
        "key_decisions",
        "intent",
        "combat_feedback",
    ),
    "map": (
        "needs",
        "boss_plan",
        "potion_policy",
        "gold_policy",
        "route_preferences",
        "route_horizon",
        "elite_readiness",
        "intent",
        "combat_feedback",
    ),
    "event": (
        "needs",
        "weaknesses",
        "archetype_scores",
        "boss_plan",
        "potion_policy",
        "gold_policy",
        "route_horizon",
        "intent",
        "combat_feedback",
    ),
}

RUN_STRATEGY_SCENES = {Scene.CARD_REWARD, Scene.SHOP, Scene.REST, Scene.MAP}
UPDATE_LIMITS = {
    "boss_plan": 240,
    "potion_policy": 180,
    "gold_policy": 180,
    "route_preferences": 5,
    "current_goal": 180,
}
# Actions worth remembering as "key decisions" for later scenes.
KEY_DECISION_KINDS = {
    ActionKind.CHOOSE_CARD,
    ActionKind.SKIP,
    ActionKind.CHOOSE_MAP_NODE,
    ActionKind.BUY_ITEM,
    ActionKind.REMOVE_CARD,
    ActionKind.UPGRADE_CARD,
    ActionKind.CHOOSE_EVENT_OPTION,
    ActionKind.REST,
    ActionKind.CHOOSE_TREASURE_RELIC,
}
MAX_PERSISTENT_CHANGES_PER_STEP = 2
MAX_KEY_DECISIONS = 12
MAX_COMBAT_FEEDBACK = 5
LOW_HP_RESERVE_FRACTION = 0.25
DECK_GAP_PRIORITY_THRESHOLD = 0.6


def plan_run(state: GameState, analysis: dict, feedback: list[CombatFeedback]) -> RunIntent:
    needs = analysis.get("needs", {})
    priorities = sorted(
        (key for key in needs if needs[key] > DECK_GAP_PRIORITY_THRESHOLD), key=lambda key: (-needs[key], key)
    )[:3]
    evidence = [f"deck_gap:{key}={needs[key]:.3f}" for key in priorities]
    recent = [row for row in feedback if row.act == state.run.act and row.ended][-3:]
    if recent:
        evidence.append(f"observed_hp_loss_last_{len(recent)}_combats={sum(row.hp_lost for row in recent)}")
    reserve = math.ceil(state.run.max_hp * LOW_HP_RESERVE_FRACTION)
    if state.run.hp <= reserve:
        priorities = ["immediate_survival", *priorities[:2]]
        evidence.append(f"hp={state.run.hp}/{state.run.max_hp}")
    return RunIntent(
        act=state.run.act,
        observed_revision=state.revision,
        boss=state.run.boss,
        priorities=priorities,
        hp_reserve=reserve,
        evidence=evidence,
    )


class RunTracker:
    """Run-scoped memory shared by every decision owner (combat, run, map, event)."""

    def __init__(self, cards: CardCatalog | None = None) -> None:
        self.cards = cards
        self.run: RunMemory | None = None
        self.working = WorkingMemory()
        self.scopes: dict[tuple[str, str], WorkingMemory] = {}
        self._analysis_key: tuple | None = None

    def reset(self) -> None:
        self.run = None
        self._forget_scopes()

    def _forget_scopes(self) -> None:
        self.working = WorkingMemory()
        self.scopes = {}
        self._analysis_key = None

    def _sync_run(self, state: GameState) -> RunMemory:
        """Create a fresh run memory when the run (or a finished run's successor) changes."""
        stale = (
            self.run is None
            or (self.run.run_id, self.run.game_version) != (state.run.id, state.game_version)
            or (self.run.outcome is not None and not state.terminal)
        )
        if stale:
            self.run = RunMemory(run_id=state.run.id, game_version=state.game_version)
            self._forget_scopes()
        assert self.run is not None

        if self.run.boss_plan and self._unsupported_strength_source(state, self.run.boss_plan):
            self.run.boss_plan = ""

        horizon = self.run.route_horizon
        if horizon and (
            horizon.get("act") != state.run.act
            or state.run.floor > max(horizon.get("boss_game_floors") or [0])
        ):
            self.run.route_horizon = {}
        return self.run

    def _sync_working(self, state: GameState) -> None:
        """Reset per-turn flags when the combat turn changes within the active scope."""
        if state.combat and (
            self.working.combat_floor != state.run.floor or self.working.combat_turn != state.combat.turn
        ):
            self.working.combat_floor = state.run.floor
            self.working.combat_turn = state.combat.turn
            self.working.lost_hp_this_turn = False

    def ensure_run(self, state: GameState) -> RunMemory:
        run = self._sync_run(state)
        self._sync_working(state)
        return run

    def _select(self, state: GameState, agent: str) -> None:
        """Switch the working-memory scope for ``agent``; run memory is synced first."""
        self._sync_run(state)
        if agent in {"combat", "run"}:
            task = f"{agent}:{state.run.act}:{state.run.floor}"
        elif agent == "map":
            task = f"map:{state.run.act}"
        else:
            task = f"{state.scene.value}:{state.run.act}:{state.run.floor}"
        self.working = self.scopes.setdefault((agent, task), WorkingMemory())
        self._sync_working(state)
        if state.scene == Scene.SHOP and any(a.kind == ActionKind.CLOSE_SHOP for a in state.legal_actions):
            self.working.shop_inventory_seen = True

    def ensure_analysis(self, state: GameState, analyzer: DeckAnalyzer) -> None:
        """Refresh deck analysis and run intent, once per observed decision."""
        run_mem = self.ensure_run(state)
        key = (
            state.run.id,
            state.decision_id,
            state.revision,
            state.run.hp,
            state.run.max_hp,
            self.cards,
            self.cards.generation if self.cards is not None else None,
        )
        if self._analysis_key == key:
            return
        analysis = analyzer.analyze(state)
        for field in ANALYSIS_FIELDS:
            if field in analysis:
                setattr(run_mem, field, analysis[field])
        run_mem.intent = plan_run(state, analysis, run_mem.combat_feedback)
        self._analysis_key = key

    async def context_for(self, state: GameState, agent: str) -> MemoryContext:
        self._select(state, agent)
        assert self.run is not None
        data = self.run.model_dump(mode="json")
        run_view = {key: data[key] for key in VIEWS.get(agent, VIEWS["event"])}
        return MemoryContext(run=run_view, working=self.working.model_dump(mode="json"))

    @staticmethod
    def _clean_text(value: str) -> str:
        return " ".join(value.split())

    def _unsupported_strength_source(self, state: GameState, plan: str) -> bool:
        """Reject an explicit named-card Strength claim contradicted by static card facts."""
        if not self.cards:
            return False
        match = re.search(
            r"(?:build|gain|stack|generate)\s+strength\s+(?:with|via|using|from)\s+(.+)",
            plan,
            flags=re.IGNORECASE,
        )
        if not match:
            return False
        source_phrase = match.group(1).lower()
        named = []
        for card in state.run.deck:
            alias = card.id.replace("_", " ")
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", source_phrase) or (
                card.name and card.name.lower() in source_phrase
            ):
                named.append(card)
        if not named:
            return False
        facts = {
            (fact.card_id, fact.upgraded): fact
            for fact in self.cards.lookup({(card.id, card.upgraded) for card in named}, state.game_version)
        }
        for card in named:
            fact = facts.get((card.id, card.upgraded))
            if not fact:
                return False
            values = fact.values.unpack()
            if any("strength" in key.lower() and value for key, value in values.items()):
                return False
            text = re.sub(r"\[[^\]]+\]", "", fact.text).lower()
            if re.search(r"(?:获得|gain).{0,24}(?:点力量|strength)", text):
                return False
        return True

    def _validated_update(
        self,
        state: GameState,
        proposal: StrategyUpdate,
        producer: str,
    ) -> dict[str, Any]:
        assert self.run is not None
        proposed = proposal.model_dump(exclude_none=True)
        applied: dict[str, Any] = {}
        rejected: dict[str, str] = {}
        owners = {
            "boss_plan": "run",
            "potion_policy": "run",
            "gold_policy": "run",
            "route_preferences": "map",
        }
        persistent_changes = 0
        allowed_strategy_scene = state.scene in RUN_STRATEGY_SCENES or (
            state.scene == Scene.CARD_SELECTION and not in_combat(state)
        )
        for key, raw_value in proposed.items():
            if key != "current_goal" and not allowed_strategy_scene:
                rejected[key] = "scene_not_run_or_map_strategy"
                continue
            if key in owners and owners[key] != producer:
                rejected[key] = "field_owned_by_" + owners[key]
                continue
            if key == "route_preferences" and state.scene != Scene.MAP:
                rejected[key] = "route_preferences_require_map_scene"
                continue
            if key == "boss_plan" and not state.run.boss:
                rejected[key] = "boss_plan_requires_visible_boss"
                continue
            if isinstance(raw_value, str):
                value: Any = self._clean_text(raw_value)
                if not value:
                    rejected[key] = "empty"
                    continue
                if len(value) > UPDATE_LIMITS[key]:
                    rejected[key] = "too_long"
                    continue
                if key == "boss_plan" and self._unsupported_strength_source(state, value):
                    rejected[key] = "unsupported_strength_source"
                    continue
            else:
                value = [self._clean_text(item) for item in raw_value if self._clean_text(item)]
                if len(value) > UPDATE_LIMITS[key] or any(len(item) > 120 for item in value):
                    rejected[key] = "too_long"
                    continue
            current = self.working.current_goal if key == "current_goal" else getattr(self.run, key)
            if value == current:
                rejected[key] = "unchanged"
                continue
            if key != "current_goal":
                if persistent_changes >= MAX_PERSISTENT_CHANGES_PER_STEP:
                    rejected[key] = "persistent_change_limit"
                    continue
                persistent_changes += 1
            applied[key] = value
        return {"proposed": proposed, "applied": applied, "rejected": rejected}

    def _apply_strategy_update(
        self,
        state: GameState,
        proposal: StrategyUpdate,
        producer: str,
        semantic_success: bool,
    ) -> dict[str, Any]:
        assert self.run is not None
        if semantic_success:
            audit = self._validated_update(state, proposal, producer)
        else:
            proposed = proposal.model_dump(exclude_none=True)
            audit = {
                "proposed": proposed,
                "applied": {},
                "rejected": {key: "action_not_semantically_verified" for key in proposed},
            }
        for key, value in audit["applied"].items():
            if key == "current_goal":
                self.working.current_goal = value
            else:
                setattr(self.run, key, value)
        return audit

    def _record_combat_feedback(
        self, run_mem: RunMemory, old_state: GameState, action: Action, new_state: GameState
    ) -> None:
        feedback = run_mem.combat_feedback
        if (
            not feedback
            or (feedback[-1].act, feedback[-1].floor) != (old_state.run.act, old_state.run.floor)
            or feedback[-1].ended
        ):
            feedback.append(CombatFeedback(act=old_state.run.act, floor=old_state.run.floor))
        report = feedback[-1]
        report.hp_lost += max(0, old_state.run.hp - new_state.run.hp)
        report.hp_restored += max(0, new_state.run.hp - old_state.run.hp)
        report.potions_used += int(action.kind == ActionKind.USE_POTION)
        report.observed_actions += 1
        if action.kind == ActionKind.END_TURN and old_state.combat:
            report.unspent_energy += old_state.combat.energy
        report.ended = not in_combat(new_state)
        run_mem.combat_feedback = feedback[-MAX_COMBAT_FEEDBACK:]

    def update(
        self,
        old_state: GameState,
        action: Action,
        new_state: GameState,
        proposal: StrategyUpdate | None = None,
        *,
        semantic_success: bool = True,
        producer: str | None = None,
        analyzer: DeckAnalyzer | None = None,
    ) -> dict[str, Any] | None:
        """Fold one executed step into memory; returns the strategy-update audit, if any."""
        if producer is None:
            producer = owner_for(old_state) if old_state.scene != Scene.UNKNOWN else "event"
        self._select(old_state, producer)
        run_mem = self.ensure_run(new_state)
        if (
            semantic_success
            and old_state.combat
            and new_state.combat
            and old_state.run.floor == new_state.run.floor
            and old_state.combat.turn == new_state.combat.turn
            and new_state.run.hp < old_state.run.hp
        ):
            self.working.lost_hp_this_turn = True

        audit = (
            self._apply_strategy_update(old_state, proposal, producer, semantic_success)
            if proposal is not None
            else None
        )

        if semantic_success and old_state.scene != Scene.COMBAT and action.kind in KEY_DECISION_KINDS:
            entry = f"Floor {old_state.run.floor}: {action.label or action.kind.value}"
            run_mem.key_decisions = (run_mem.key_decisions + [entry])[-MAX_KEY_DECISIONS:]

        map_transition_observed = (
            new_state.run.id == old_state.run.id
            and new_state.run.act == old_state.run.act
            and new_state.run.floor > old_state.run.floor
        )
        if old_state.scene == Scene.MAP and action.node_id and (semantic_success or map_transition_observed):
            run_mem.route_horizon = chosen_route_horizon(old_state, action) or {}

        was_in_combat, now_in_combat = in_combat(old_state), in_combat(new_state)
        if semantic_success and was_in_combat:
            self._record_combat_feedback(run_mem, old_state, action, new_state)
        if was_in_combat and not now_in_combat:
            self.scopes = {key: value for key, value in self.scopes.items() if key[0] != "combat"}
            self.working = WorkingMemory()

        if analyzer is not None and not new_state.terminal:
            self.ensure_analysis(new_state, analyzer)
        if new_state.terminal:
            run_mem.outcome = "victory" if new_state.victory else "death"
        return audit

    def summary(self) -> dict[str, Any]:
        if self.run is None:
            return {"working": self.working.model_dump(mode="json")}
        data = self.run.model_dump(mode="json")
        data["working"] = self.working.model_dump(mode="json")
        return data
