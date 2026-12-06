"""Scene router, DecisionFrame safety boundary, deterministic policies and LLM strategy policies."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial

from spiremind.agent.mechanics.effects import (
    end_turn_block,
    facts_of,
    free_rage_action,
    incoming_from,
    numeric,
    tainted_gain,
)
from spiremind.agent.mechanics.planner import (
    assess,
    early_boss_potion_action,
    forced_combat_selection_action,
    forced_survival_action,
)
from spiremind.agent.prompt import ContextCompiler
from spiremind.agent.route import last_known_shop_before_boss, route_options
from spiremind.config import GameConfig, StrategyConfig
from spiremind.domain.decision import (
    ContextOverflow,
    Decision,
    DecisionProvider,
    MemoryContext,
    ProviderError,
)
from spiremind.domain.safety import ActionValidator
from spiremind.domain.state import Action, ActionKind, GameState, Scene, owner_for
from spiremind.knowledge.loader import supported_version

# Situation thresholds for the deterministic rules (fractions of max HP unless noted).
CRITICAL_HP_FRACTION = 0.35  # critical-HP shop inspection; fallback potion urgency
LOW_HP_ROUTE_FRACTION = 0.5  # below this, prefer a shared route that avoids an elite
SHOP_BOSS_FLOOR_WINDOW = 3  # floors before the boss within which the last shop matters
ROUTE_BOSS_FLOOR_WINDOW = 4

# Outage-fallback scoring. Higher is better; risk tags are penalised, progress is mildly rewarded.
RISK_COST = {
    "lethal": 1000,
    "incoming_damage": 80,
    "hp_loss": 50,
    "curse": 40,
    "automatic_consumable": 25,
    "deck_thickening": 15,
    "irreversible": 8,
}

FallbackPolicy = Callable[[GameState, MemoryContext | None], Decision]


@dataclass(frozen=True)
class DecisionFrame:
    """One decision's observed state, policy-visible state and exclusions, bound to its assessment."""

    observed: GameState
    policy_state: GameState
    memory: MemoryContext | None
    excluded: dict[str, str]

    @classmethod
    def prepare(
        cls,
        state: GameState,
        memory: MemoryContext | None,
        assessor: Callable[..., dict] = assess,
    ) -> DecisionFrame:
        facts, excluded = None, {}
        if state.scene == Scene.COMBAT and state.combat:
            facts = dict(
                assessor(state, lost_hp_this_turn=bool(memory and memory.working.get("lost_hp_this_turn")))
            )
            facts["binding"] = [state.decision_id, state.revision]
            if supported_version(state.game_version):
                excluded = {
                    row["action_id"]: "visible_hp_cost_exhausts_hp"
                    for row in facts.get("evaluated_actions", [])
                    if row.get("self_lethal") and row.get("status_effect_known")
                }
        legal = tuple(action for action in state.legal_actions if action.id not in excluded)
        if not legal:
            raise ValueError("No action satisfies the visible HP-cost constraint")
        policy_state = state.model_copy(update={"legal_actions": legal})
        context = memory
        if facts is not None:
            context = replace(memory or MemoryContext(run={}, working={}), assessment=facts)
        return cls(state, policy_state, context, excluded)

    def validate(self, decision: Decision) -> None:
        ActionValidator().validate(self.observed, decision.action)
        if decision.action.id in self.excluded:
            raise ValueError(f"Action blocked: {self.excluded[decision.action.id]}")


class SceneRouter:
    def __init__(self, combat, run, map_strategy, event):
        self.strategies = {"combat": combat, "run": run, "map": map_strategy, "event": event}

    def route(self, state: GameState):
        if state.terminal:
            raise ValueError("Terminal states do not require a strategy")
        return self.strategies[owner_for(state)]


def _fallback_score(
    state: GameState, memory: MemoryContext | None, action: Action, unblocked_damage: int
) -> float:
    value = -sum(RISK_COST.get(tag, 0) for tag in action.risk_tags)
    text = f"{action.label} {action.description}".lower()
    if "discard_potion" in action.id or "close_main_menu" in action.id or "cancel" in action.id:
        value -= 50
    if state.scene == Scene.SHOP:
        if action.kind in {ActionKind.BUY_ITEM, ActionKind.REMOVE_CARD}:
            value -= 10
        if action.id in {"shop:close_inventory", "shop:proceed"}:
            value += 20
    if action.kind == ActionKind.PLAY_CARD:
        value += 15
        if state.combat:
            evaluated_rows = ((memory.assessment if memory else None) or {}).get("evaluated_actions", [])
            eval_row = next(
                (row for row in evaluated_rows if row.get("action_id") == action.id),
                None,
            )
            if eval_row and eval_row.get("verified_lethal"):
                value += 200
            if eval_row:
                net_harm = max(
                    0,
                    (eval_row.get("hp_loss") or 0)
                    + max(0, eval_row.get("tainted_incoming_increase") or 0)
                    - (eval_row.get("heal") or 0),
                )
                if net_harm > 0:
                    value -= 15 + net_harm * 6
            card = next((c for c in state.combat.hand if action.card_id in {c.id, c.ref}), None)
            if card and ("block" in card.text.lower() or "格挡" in card.text):
                value += 15 if unblocked_damage else -10
            if card:
                values = card.values.unpack()
                block = values.get("CalculatedBlock", values.get("Block", 0))
                damage = (
                    eval_row["hp_damage"]
                    if eval_row and isinstance(eval_row.get("hp_damage"), (int, float))
                    else values.get("CalculatedDamage", values.get("Damage", 0))
                )
                if isinstance(block, (int, float)):
                    value += min(max(block, 0), unblocked_damage) * 2
                if isinstance(damage, (int, float)):
                    value += min(max(damage, 0), 30) / 3
    if action.kind == ActionKind.END_TURN:
        value -= 10
        value -= unblocked_damage * 3
    if action.kind == ActionKind.USE_POTION:
        value += 20 if unblocked_damage >= state.run.hp > 0 else -15
    if action.kind == ActionKind.CHOOSE_MAP_NODE and state.map:
        node = next((n for n in state.map.nodes if n.id == action.node_id), None)
        if node and "elite" in node.type.lower():
            readiness = memory.run.get("elite_readiness", 0) if memory else 0
            value -= 25 * (1 - readiness)
    if state.scene == Scene.CARD_REWARD and action.kind == ActionKind.SKIP:
        value += 5  # don't bloat a deck during an outage without card valuation
    if state.scene == Scene.CARD_REWARD:
        if action.id.startswith("reward:claim:"):
            # The reward overview contains gold, potion, relic and card-reward entry actions.
            # Claim these before the destructive "leave remaining rewards" action.
            value += 100
            if "gold" in text or "金币" in text:
                value += 20
        if action.id == "reward:proceed":
            value -= 100
    if action.kind == ActionKind.CHOOSE_EVENT_OPTION:
        numbers = [int(item) for item in re.findall(r"\d+", text)]
        amount = max(numbers, default=0)
        if any(marker in text for marker in ("最大生命", "max hp", "maximum hp")) and any(
            marker in text for marker in ("失去", "lose", "loss")
        ):
            value -= 100 + amount
        elif any(marker in text for marker in ("失去", "lose", "take")) and any(
            marker in text for marker in ("生命", " hp", "damage", "伤害")
        ):
            value -= 30 + amount
        if any(marker in text for marker in ("离开", "停止", "leave", "stop", "decline")):
            value += 40
    if action.kind == ActionKind.PROCEED:
        value += 2
    return value


def conservative_choice(
    state: GameState, memory: MemoryContext | None, *, combat_guards: bool = True
) -> Decision:
    """Deterministic outage policy: survive first, avoid irreversible/costly options, make progress."""
    if combat_guards and state.scene == Scene.COMBAT:
        facts = memory.assessment if memory and memory.assessment is not None else assess(state)
        forced = forced_survival_action(state, facts)
        if forced:
            action, rule = forced
            return Decision(
                action=action,
                reason=f"Deterministic outage safety rule: {rule}",
                confidence=0,
                fallback=True,
                policy_rule=f"fallback_{rule}",
            )
    unblocked_damage = (
        max(
            0,
            sum(incoming_from(enemy) for enemy in state.combat.enemies)
            - state.combat.block
            - end_turn_block(state),
        )
        if state.combat
        else 0
    )
    action = max(
        state.legal_actions, key=lambda candidate: _fallback_score(state, memory, candidate, unblocked_damage)
    )
    return Decision(action=action, reason="Deterministic conservative fallback", confidence=0, fallback=True)


def lifecycle_decision(state: GameState, config: GameConfig, *, new_run: bool = False) -> Decision | None:
    """Menu navigation: open a run, pick the configured character/ascension and embark."""
    if state.scene == Scene.MAIN_MENU:
        if new_run and any(a.kind == ActionKind.CONTINUE_RUN for a in state.legal_actions):
            raise ValueError(
                "An existing run is available. Use resume, or finish/abandon it in the game first."
            )
        for kind in (ActionKind.OPEN_RUN,) if new_run else (ActionKind.CONTINUE_RUN, ActionKind.OPEN_RUN):
            action = next((a for a in state.legal_actions if a.kind == kind), None)
            if action:
                return Decision(
                    action=action, reason="Continue existing run or open standard character select"
                )
        close_submenu = next((a for a in state.legal_actions if a.kind == ActionKind.CLOSE_MENU), None)
        if close_submenu:
            return Decision(action=close_submenu, reason="Close the current submenu to reveal run entry")
        raise ValueError("No supported standard run entry on the main menu")
    if state.scene == Scene.CHARACTER_SELECT:
        facts = state.scene_facts.unpack()
        if facts.get("is_multiplayer") or facts.get("is_custom"):
            raise ValueError("v1 lifecycle supports standard single-player runs")
        action = next(
            (
                a
                for a in state.legal_actions
                if a.kind == ActionKind.SELECT_CHARACTER
                and a.character == config.character.lower()
                and a.ascension == config.ascension
            ),
            None,
        )
        if action:
            return Decision(action=action, reason="Select configured character and exact ascension")
        selected = str(facts.get("selected_character_id", "")).lower()
        if selected != config.character.lower() or facts.get("ascension") != config.ascension:
            raise ValueError("Configured character/ascension is not available")
        action = next((a for a in state.legal_actions if a.kind == ActionKind.EMBARK), None)
        if action:
            return Decision(action=action, reason="Start configured standard run")
        raise ValueError("Configured run cannot embark yet")
    return None


class LLMStrategy:
    """Ask the model to pick among legal actions; fall back to a deterministic policy on failure."""

    name = "event"
    task = "Choose the most useful legal option."

    def __init__(
        self,
        compiler: ContextCompiler | None = None,
        provider: DecisionProvider | None = None,
        fallback: FallbackPolicy | None = None,
    ) -> None:
        self.compiler = compiler
        self.provider = provider
        self.fallback = fallback if fallback is not None else conservative_choice

    def task_for(self, state: GameState, memory: MemoryContext | None, assessment: dict | None = None) -> str:
        return self.task

    async def decide(
        self, state: GameState, memory: MemoryContext | None, *, task_override: str | None = None
    ) -> Decision:
        if not state.legal_actions:
            raise ValueError("No legal actions at this decision")
        if len(state.legal_actions) == 1:
            return Decision(action=state.legal_actions[0], reason="Only one legal action", confidence=1)
        if self.provider is None:
            return self.fallback(state, memory)
        if self.compiler is None:
            raise ValueError("Model decisions require a context compiler")
        try:
            context = await self.compiler.build(
                state, self.name, memory, task_override or self.task_for(state, memory)
            )
            result = await self.provider.choose(context, {a.id for a in state.legal_actions})
            choice = result.choice
            return Decision(
                action=next(a for a in state.legal_actions if a.id == choice.action_id),
                reason=choice.reason,
                confidence=choice.confidence,
                strategy_update=choice.strategy_update,
                model_name=result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                calculations=list(result.calculations),
                action_evaluation=next(
                    (row for row in context.action_evaluations if row["action_id"] == choice.action_id), None
                ),
            )
        except (ProviderError, ContextOverflow) as error:
            decision = self.fallback(state, memory)
            decision.provider_error = str(error)
            if isinstance(error, ProviderError):
                decision.input_tokens = error.input_tokens
                decision.output_tokens = error.output_tokens
            return decision


def assessment_view(facts: dict, legal_ids: set[str]) -> dict:
    """Keep non-default tactical facts without repeating action_evaluations or empty search scaffolding."""
    action_nonzero_keys = {
        "hp_loss",
        "energy_gain",
        "heal",
        "draw",
        "rage_per_attack",
        "tainted_gain",
        "self_lethal",
        "verified_lethal",
        "intent_reduction_estimate",
        "triggers_visible_stun",
    }
    always_keep = {
        "incoming_attack_damage",
        "unblocked_attack_damage",
        "hp_after_intents_if_end_now",
        "minimum_additional_block_to_survive",
        "survival_status",
    }
    skip_top = {
        "scope",
        "binding",
        "action_evaluations",
        "evaluated_actions",
        "same_attack_twice_hp_scenario",
        "player_strength",
        "survival_search",
        "damage_search",
    }
    result: dict = {}
    for key, value in facts.items():
        if key in skip_top:
            continue
        if key in ("visible_setup_options", "visible_self_harm_options"):
            value = [row for row in value if row["action_id"] in legal_ids]
        if key in always_keep:
            if value is not None:
                result[key] = value
        elif value not in (None, False, 0, [], {}):
            result[key] = value

    evaluated = []
    base_incoming = facts.get("incoming_attack_damage")
    for row in facts.get("evaluated_actions", []):
        if row["action_id"] not in legal_ids:
            continue
        compact = {
            key: value
            for key, value in row.items()
            if key in action_nonzero_keys and value not in (None, False, 0)
        }
        for hp_key in ("hp_after_intents", "hp_after_intents_if_played"):
            if row.get(hp_key) is not None:
                compact[hp_key] = row[hp_key]
        after_status = row.get("incoming_damage_after_status")
        if after_status is not None and after_status != base_incoming:
            compact["incoming_damage_after_status"] = after_status
        if not row.get("status_effect_known", True):
            compact["status_effect_known"] = False
        if compact:
            evaluated.append({"action_id": row["action_id"], **compact})
    if evaluated:
        result["evaluated_actions"] = evaluated

    for search_key in ("survival_search", "damage_search"):
        search = facts.get(search_key)
        if isinstance(search, dict) and search.get("truncated"):
            result[search_key] = {"truncated": True, "transition_limit": search.get("transition_limit")}
    return result


class CombatStrategy(LLMStrategy):
    name = "combat"
    task = (
        "Choose one legal combat action. Compare whole-turn damage, HP saved and setup value using "
        "live effects. Respect energy, targeting, hand space and future resources; harmful plays "
        "can be worse than ending."
    )
    combat_rules = (
        " Enemy Strength never belongs to you. target_hp_after and verified_lethal are authoritative "
        "only for supported effects. Unknown mechanics require live text reasoning. Respect damage "
        "caps, remaining_card_plays, setup costs and Minion leader death. Compare whole-turn offense "
        "and survival; when minimum_additional_block_to_survive is 0, weigh Block's HP saving "
        "against turns-to-kill. Never choose self_lethal. Spend HP only for a better complete "
        "turn with a credible reserve. Potions remain legal at zero energy; use boss scaling "
        "potions early. Slow changes received damage only. Searches include shown Plating; "
        "other unknown/end-turn effects remain unmodeled. Truncation cannot prove safety "
        "or impossibility.\ncombat_check="
    )

    def __init__(
        self,
        compiler: ContextCompiler | None = None,
        provider: DecisionProvider | None = None,
        fallback: FallbackPolicy | None = None,
        settings: StrategyConfig | None = None,
    ) -> None:
        super().__init__(
            compiler,
            provider,
            fallback if fallback is not None else partial(conservative_choice, combat_guards=False),
        )
        self.settings = settings or StrategyConfig()

    def task_for(self, state: GameState, memory: MemoryContext | None, assessment: dict | None = None) -> str:
        if state.scene == Scene.CARD_SELECTION:
            facts = state.scene_facts.unpack()
            selection_check = {
                key: value
                for key, value in facts.items()
                if key in {"operation", "operation_effect", "in_combat"}
            }
            return (
                self.task
                + " This is a selection operation, not a card play. Apply operation and operation_effect "
                "literally; never claim the selected card's text happens now. Preserve cards needed to "
                "survive the combat_summary incoming damage.\nselection_check="
                + json.dumps(selection_check, ensure_ascii=False, separators=(",", ":"))
            )
        facts = assessment if assessment is not None else self._bound_facts(state, memory) or {}
        legal_ids = {action.id for action in state.legal_actions}
        return (
            self.task
            + self.combat_rules
            + json.dumps(assessment_view(facts, legal_ids), ensure_ascii=False, separators=(",", ":"))
        )

    @staticmethod
    def _assessment(state: GameState, memory: MemoryContext | None) -> dict:
        return assess(state, lost_hp_this_turn=bool(memory and memory.working.get("lost_hp_this_turn")))

    def _bound_facts(self, state: GameState, memory: MemoryContext | None) -> dict | None:
        """The frame's assessment if it belongs to this exact decision, else a fresh one for combat."""
        facts = memory.assessment if memory else None
        if facts and facts.get("binding") != [state.decision_id, state.revision]:
            facts = None
        if facts is None and state.scene == Scene.COMBAT:
            facts = self._assessment(state, memory)
        return facts

    @staticmethod
    def _has_meta_upside_before_lethal(state: GameState, facts: dict) -> bool:
        if not state.combat:
            return False
        lethal_ids = set(facts.get("verified_lethal_plan") or ())
        rows = {row["action_id"]: row for row in facts.get("evaluated_actions", [])}
        cards = {card.ref: card for card in state.combat.hand}
        meta_markers = (
            "max hp",
            "maximum hp",
            "最大生命",
            "gold",
            "金币",
            "upgrade",
            "升级",
            "potion",
            "药水",
            "permanent",
            "永久",
        )
        heal_markers = ("heal", "回复", "恢复")
        for candidate in state.legal_actions:
            if candidate.kind != ActionKind.PLAY_CARD or candidate.id in lethal_ids:
                continue
            card = cards.get(candidate.card_id)
            row = rows.get(candidate.id, {})
            if not card or row.get("self_lethal"):
                continue
            if (row.get("heal") or 0) > 0:
                return True
            text = re.sub(r"\[[^\]]*\]", "", card.text or "").lower()
            if any(marker in text for marker in meta_markers) or any(
                marker in text for marker in heal_markers
            ):
                return True
        return False

    def _card_block_covers_potion(self, state: GameState, facts: dict) -> bool:
        combat = state.combat
        if not combat:
            return False
        danger = facts.get("hp_after_intents_if_end_now", 1) <= 0
        if danger:
            needed = facts.get("minimum_additional_block_to_survive") or 1
        else:
            threshold = state.run.max_hp * self.settings.boss_potion_damage_fraction
            needed = max(1, math.ceil(facts.get("unblocked_attack_damage", 0) - threshold + 1e-9))
        rows = {row["action_id"]: row for row in facts.get("evaluated_actions", [])}
        cards = {card.ref: card for card in combat.hand}
        for candidate in state.legal_actions:
            if candidate.kind != ActionKind.PLAY_CARD:
                continue
            card = cards.get(candidate.card_id)
            row = rows.get(candidate.id, {})
            if (
                not card
                or row.get("self_lethal")
                or not isinstance(card.cost, int)
                or not 0 <= card.cost <= combat.energy
                or tainted_gain(card) != 0
            ):
                continue
            vals = facts_of(card.values)
            if (numeric(vals.get("HpLoss")) or 0) > 0:
                continue
            live_block = math.floor(max(0, numeric(vals.get("CalculatedBlock", vals.get("Block"))) or 0))
            if live_block >= needed:
                return True
        return False

    def _guard_decision(self, state: GameState, facts: dict) -> Decision | None:
        """Deterministic combat rules that are provable from visible facts; otherwise defer to the model."""
        forced = forced_survival_action(state, facts, self.settings.boss_potion_damage_fraction)
        if forced:
            action, rule = forced
            by_id = {candidate.id: candidate for candidate in state.legal_actions}
            uses_potion = action.kind == ActionKind.USE_POTION or (
                rule == "follow_visible_survival_plan"
                and any(
                    by_id.get(step) is not None and by_id[step].kind == ActionKind.USE_POTION
                    for step in (facts.get("visible_survival_plan") or ())
                )
            )
            if (
                self.provider is not None
                and rule in {"take_verified_lethal", "follow_verified_lethal_plan"}
                and facts.get("hp_after_intents_if_end_now", 0) > 0
                and self._has_meta_upside_before_lethal(state, facts)
            ):
                return None
            if self.provider is not None and uses_potion and self._card_block_covers_potion(state, facts):
                return None
            return Decision(
                action=action,
                policy_rule=rule,
                confidence=0.95,
                reason=f"{rule}; end-now HP from visible intents={facts['hp_after_intents_if_end_now']}",
            )
        rage = free_rage_action(state)
        if rage:
            return Decision(
                action=rage,
                policy_rule="play_free_rage_before_attack",
                confidence=0.95,
                reason="Free Rage increases Block from later attacks; "
                "local ordering only, survival remains conditional",
            )
        early_potion = early_boss_potion_action(state, facts)
        if early_potion:
            action, rule = early_potion
            return Decision(
                action=action,
                policy_rule=rule,
                confidence=0.8,
                reason=f"{rule}; use the persistent benefit while the boss still has substantial HP",
            )
        if (
            facts.get("survival_status") == "dead"
            and len(state.legal_actions) == 1
            and state.legal_actions[0].kind == ActionKind.END_TURN
        ):
            return Decision(
                action=state.legal_actions[0],
                policy_rule="forced_lethal_end_turn",
                confidence=1,
                reason="forced_lethal_end_turn; all supported visible survival actions are exhausted",
            )
        return None

    async def decide(self, state: GameState, memory: MemoryContext | None) -> Decision:
        forced_selection = (
            forced_combat_selection_action(state, allow_ethereal_skip=self.provider is not None)
            if self.settings.combat_guards
            else None
        )
        if forced_selection:
            action, rule = forced_selection
            return Decision(
                action=action,
                policy_rule=rule,
                confidence=1,
                reason=f"{rule}; selection operation exhausts the chosen card without playing it",
            )
        facts = self._bound_facts(state, memory)
        if self.settings.combat_guards and state.scene == Scene.COMBAT and facts is not None:
            guarded = self._guard_decision(state, facts)
            if guarded:
                return guarded
        if facts is not None:
            memory = replace(memory or MemoryContext(run={}, working={}), assessment=facts)
        task = self.task_for(state, memory, facts) if self.provider and len(state.legal_actions) > 1 else None
        return await super().decide(state, memory, task_override=task)


class RunStrategy(LLMStrategy):
    name = "run"
    task = (
        "Choose a reward, purchase, removal, upgrade, rest or deck selection. Improve current deck "
        "needs and prepare for the known boss; skip weak additions. Evaluate price and survival. "
        "Use strategy_update to maintain a short boss plan and resource/route policy across scenes."
    )
    reward_task = (
        "Resolve combat rewards deliberately. An open_card_reward action only reveals the offered cards "
        "and never adds one to the deck. Claim free material rewards before leaving. Once concrete "
        "card choices are visible, compare every card with skipping and choose skip_reward_cards when "
        "none improves the deck. Check L4_deck_facts for the actual effects of cards already owned; "
        "do not infer effects from names or claim that a card grants Strength without evidence. "
        "For a Power card, estimate how many remaining turns and concrete deck triggers can repay "
        "its setup energy; do not reject Powers as a class, and do not take one merely because it "
        "is persistent. Treat explicit HpLoss as a resource cost and explicit Energy as its return."
    )
    shop_task = (
        "Shopping is optional. Buy only when an option's marginal value clearly exceeds keeping the gold, "
        "and reassess after every purchase instead of chaining purchases. Compare each purchase and "
        "removal with saving gold for a later shop only when a later shop is visible or plausible; "
        "affordability or synergy alone does not justify spending, and never open the inventory or "
        "buy merely because something is available. If nothing clears that bar, leave with no purchase: "
        "shop:close_inventory returns to the shop overview, then shop:proceed leaves. A plan to buy one "
        "named item is complete once it is owned; then prefer leaving unless a separate exceptional "
        "purchase is independently justified."
    )
    last_shop_task = (
        " The visible route has no later shop before the boss. Do not reserve gold for a nonexistent "
        "later shop: evaluate immediate boss value of potions, cards, relics and removal, especially "
        "at low HP. Opening inventory only reveals legal purchases; it does not commit gold. Leaving "
        "is still correct if every offer is weak."
    )

    def task_for(self, state: GameState, memory: MemoryContext | None, assessment: dict | None = None) -> str:
        if state.scene == Scene.CARD_REWARD:
            return self.reward_task
        if state.scene == Scene.SHOP:
            horizon = memory.run.get("route_horizon", {}) if memory else {}
            if last_known_shop_before_boss(state, horizon):
                return self.shop_task + self.last_shop_task
            return self.shop_task
        return self.task

    async def decide(self, state: GameState, memory: MemoryContext | None) -> Decision:
        unopened = next(
            (action for action in state.legal_actions if action.kind == ActionKind.OPEN_CARD_REWARD),
            None,
        )
        if unopened is not None:
            return Decision(
                action=unopened,
                reason="Card candidates are still hidden; "
                "this action only reveals them and does not add a card",
                confidence=1,
                policy_rule="inspect_card_reward_before_skip",
            )
        if state.scene == Scene.SHOP and state.run.max_hp:
            horizon = memory.run.get("route_horizon", {}) if memory else {}
            boss_floors = horizon.get("boss_game_floors", [])
            affordable = any(
                choice.price is not None and choice.price <= state.run.gold for choice in state.choices
            )
            open_shop = next((a for a in state.legal_actions if a.kind == ActionKind.OPEN_SHOP), None)
            if (
                open_shop is not None
                and not (memory and memory.working.get("shop_inventory_seen"))
                and state.run.hp / state.run.max_hp <= CRITICAL_HP_FRACTION
                and last_known_shop_before_boss(state, horizon)
                and min(boss_floors) - state.run.floor <= SHOP_BOSS_FLOOR_WINDOW
                and (affordable or not state.choices)
            ):
                return Decision(
                    action=open_shop,
                    reason="Critical HP at the last visible shop before the boss; inspect affordable options",
                    confidence=1,
                    policy_rule="inspect_critical_last_shop",
                )
        return await super().decide(state, memory)


class MapStrategy(LLMStrategy):
    name = "map"
    task = (
        "Compare L1_current_state.route_options before choosing a reachable map node. Treat shared "
        "reachable shops/rests as available after multiple choices, not a unique benefit of one route. "
        "Compare unavoidable elites, HP risk, potion supply and boss distance before valuing rewards. "
        "The fewest_elites_path is a visible map path, not a combat outcome prediction."
    )

    def _safer_shared_route(self, state: GameState) -> Action | None:
        """Prefer a non-elite first step that keeps the elite branch's downstream options."""
        if state.map is None:
            return None
        horizon = route_options(state)
        options = horizon["options"] if horizon else []
        successors = {node.id: frozenset(node.children) for node in state.map.nodes}
        for safer in options:
            if safer["node_type"] == "Elite" or not safer["all_paths_to_boss"]:
                continue
            safe_path = [node["node_id"] for node in safer["fewest_elites_path"]]
            bosses = safer["boss_game_floors"]
            if not bosses or min(bosses) - state.run.floor > ROUTE_BOSS_FLOOR_WINDOW:
                continue
            for elite in options:
                elite_path = [node["node_id"] for node in elite["fewest_elites_path"]]
                if (
                    elite["node_type"] == "Elite"
                    and elite["all_paths_to_boss"]
                    and safer["min_elites"] < elite["min_elites"]
                    and successors[elite["node_id"]] <= successors[safer["node_id"]]
                    and safe_path[1:] == elite_path[1:]
                ):
                    return next(a for a in state.legal_actions if a.id == safer["action_id"])
        return None

    async def decide(self, state: GameState, memory: MemoryContext | None) -> Decision:
        if state.run.max_hp and state.run.hp / state.run.max_hp <= LOW_HP_ROUTE_FRACTION:
            safer = self._safer_shared_route(state)
            if safer is not None:
                return Decision(
                    action=safer,
                    reason="Lower-risk route reaches the same downstream nodes before the boss",
                    confidence=1,
                    policy_rule="low_hp_shared_route_avoid_elite",
                )
        return await super().decide(state, memory)


class EventStrategy(LLMStrategy):
    name = "event"
    task = (
        "Choose an event, treasure or modal option using its visible costs and outcomes, deck needs, "
        "HP/gold policy and relic interactions. Do not assume undisclosed outcomes."
    )
