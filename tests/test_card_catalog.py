"""The static card catalog is synced from the live bridge and reaches prompts, analysis and the tracker."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from spiremind.agent.deck import DeckAnalyzer
from spiremind.agent.mechanics.planner import assess
from spiremind.agent.prompt import ContextCompiler
from spiremind.agent.session import AgentSession
from spiremind.bridge.client import PROTOCOL, MCPEnvironment
from spiremind.config import Config
from spiremind.domain.decision import ContextBudget, EnvironmentError, MemoryContext
from spiremind.domain.state import (
    Action,
    ActionKind,
    Card,
    CardFact,
    Choice,
    CombatState,
    Enemy,
    GameState,
    Intent,
    PublicFacts,
    RunState,
    Scene,
)
from spiremind.knowledge.loader import CardDB, StrategyLibrary
from tests.helpers import MockEnvironment, demo_states

VERSION = "v0.111.0"


def _fact(card_id: str = "pommel_strike", text: str = "Deal 9 damage. Draw 1 card.") -> CardFact:
    return CardFact(
        card_id=card_id,
        game_version=VERSION,
        source_version=f"loaded_game_model:{VERSION}:mod-1",
        text=text,
        cost=1,
        type="attack",
        values=PublicFacts.of({"Damage": 9, "Cards": 1}),
    )


class CatalogEnvironment(MockEnvironment):
    """A scripted environment that also offers the bridge's version handshake and card export."""

    def __init__(self, *, mod_version: str = "1", fail_export: bool = False):
        super().__init__(demo_states())
        self.game_version = "unknown"
        self.mod_version = mod_version
        self.fail_export = fail_export
        self.exports = 0

    async def health(self) -> dict:
        self.game_version = VERSION
        return {"game_version": VERSION, "mod_version": self.mod_version}

    async def card_facts(self) -> list[CardFact]:
        self.exports += 1
        if self.fail_export:
            raise EnvironmentError("export unavailable")
        return [
            _fact().model_copy(
                update={"source_version": f"loaded_game_model:{VERSION}:mod-{self.mod_version}"}
            )
        ]


def _config(tmp_path: Path) -> Config:
    return Config.model_validate({"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0}})


async def test_session_syncs_catalog_once_per_mod_build_and_shares_it(tmp_path: Path) -> None:
    session = AgentSession(_config(tmp_path))
    env = CatalogEnvironment()
    assert session.cards is None

    await session._prepare_environment(env)

    assert env.game_version == VERSION
    assert env.exports == 1
    assert session.cards is not None and session.cards.count(VERSION) == 1
    assert session.compiler.cards is session.analyzer.cards is session.tracker.cards is session.cards
    assert (tmp_path / "cards.sqlite").exists()

    other = CatalogEnvironment()
    await session._prepare_environment(other)
    assert other.game_version == VERSION
    assert other.exports == 0

    upgraded = CatalogEnvironment(mod_version="2")
    await session._prepare_environment(upgraded)
    assert upgraded.exports == 1

    downgraded = CatalogEnvironment()
    await session._prepare_environment(downgraded)
    assert downgraded.exports == 1
    assert session.cards is not None
    assert session.cards.lookup({"pommel_strike"}, VERSION)[0].source_version == _fact().source_version
    session.close()
    assert session.cards is None and session.compiler.cards is None


async def test_catalog_survives_restart_without_reexport(tmp_path: Path) -> None:
    first = AgentSession(_config(tmp_path))
    await first._prepare_environment(CatalogEnvironment())
    first.close()

    second = AgentSession(_config(tmp_path))
    env = CatalogEnvironment()
    await second._prepare_environment(env)

    assert env.exports == 0
    assert second.cards is not None and second.cards.lookup({("pommel_strike", False)}, VERSION)
    second.close()


async def test_failed_export_warns_but_never_blocks_play(tmp_path: Path) -> None:
    session = AgentSession(_config(tmp_path))
    events = session.subscribe()
    await session._prepare_environment(CatalogEnvironment())
    env = CatalogEnvironment(mod_version="2", fail_export=True)

    summary = await session.run_until_done(run_mode="start", policy="rules", env=env, validate_initial=True)

    assert summary["outcome"] == "death"
    assert session.cards is session.compiler.cards is session.analyzer.cards is session.tracker.cards is None
    warnings = []
    state_warnings = []
    while not events.empty():
        packet = events.get_nowait()
        if packet["type"] == "warning":
            warnings.append(packet["data"])
        if packet["type"] == "state_updated":
            state_warnings.append(packet["data"]["catalog_warning"])
    assert warnings and warnings[0]["stage"] == "card_catalog"
    assert warnings[0]["message"] in state_warnings
    assert session.snapshot()["catalog_warning"] == warnings[0]["message"]
    recovered = CatalogEnvironment(mod_version="2")
    await session._prepare_environment(recovered)
    assert recovered.exports == 1
    assert session.snapshot()["catalog_warning"] is None
    session.close()


@pytest.mark.parametrize("operation", ["health", "observe"])
async def test_continuous_run_retries_transient_bridge_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    env = CatalogEnvironment()
    original = getattr(env, operation)
    attempts = 0

    async def disconnect_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("bridge briefly disconnected")
        return await original()

    monkeypatch.setattr(env, operation, disconnect_once)
    environments = iter((CatalogEnvironment(), env))
    with closing(AgentSession(_config(tmp_path), env_factory=lambda _cfg: next(environments))) as session:
        summary = await session.run_until_done(run_mode="start", policy="rules")

        assert summary["outcome"] == "death"
        assert summary["verified_actions"] == len(env.executed) == len(env.states) - 1
        assert attempts >= 2
        assert session.last_error is None


async def test_changing_runs_dir_closes_and_reopens_the_catalog(tmp_path: Path) -> None:
    with closing(AgentSession(_config(tmp_path))) as session:
        await session._prepare_environment(CatalogEnvironment())
        installed = session.cards
        assert installed is not None

        new_dir = tmp_path / "new-runs"
        session.update_config(_config(new_dir))

        assert session.cards is None
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            installed.count(VERSION)

        await session._prepare_environment(CatalogEnvironment())
        assert session.cards is not None
        assert (new_dir / "cards.sqlite").is_file()


async def test_plain_environments_skip_the_handshake(tmp_path: Path) -> None:
    session = AgentSession(_config(tmp_path))
    await session._prepare_environment(MockEnvironment())
    assert session.cards is None
    assert not (tmp_path / "cards.sqlite").exists()


async def test_observation_through_the_bridge_carries_the_game_version(raw_decision, tmp_path: Path) -> None:
    """Without the handshake every version-gated rule stays disabled (`unknown` matches no pattern)."""
    health = {
        "protocol_version": PROTOCOL,
        "state_version": 16,
        "decision_version": 7,
        "capabilities": {"decision_v2": True},
        "game_version": VERSION,
        "mod_version": "m1",
    }
    export = {
        "metadata": {"game_version": VERSION, "mod_version": "m1"},
        "collections": {
            "cards": {
                "STRIKE": {
                    "description": "Deal 6 damage.",
                    "cost": 1,
                    "type": "Attack",
                    "vars": {"Damage": 6},
                }
            }
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=health)
        if request.url.path == "/v2/data/export":
            return httpx.Response(200, json={"ok": True, "data": export})
        return httpx.Response(200, json={"ok": True, "data": {"available": True, "decision": raw_decision}})

    def factory(cfg: Config) -> MCPEnvironment:
        client = httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(handler))
        return MCPEnvironment(cfg.game, None, client)

    session = AgentSession(_config(tmp_path), env_factory=factory)
    state = await session.observe_once()

    assert state.game_version == VERSION
    assert session.cards is not None and session.cards.count(VERSION) == 1
    session.close()


def _reward_state(*, deck: tuple[Card, ...], offer_text: str = "Gain 2 Strength.") -> GameState:
    offered = Card(id="inflame", ref="c9", type="power", cost=1, text=offer_text)
    return GameState(
        scene=Scene.CARD_REWARD,
        run=RunState(id="r", character="ironclad", hp=60, max_hp=80, deck=deck),
        choices=(Choice(id="0", label="Inflame", card=offered),),
        legal_actions=(
            Action(id="reward:pick:0", decision_id="d", kind=ActionKind.CHOOSE_CARD, card_id="c9"),
            Action(id="reward:skip", decision_id="d", kind=ActionKind.SKIP),
        ),
        revision=1,
        decision_id="d",
        game_version=VERSION,
    )


async def test_owned_card_effects_reach_the_reward_prompt_only_with_a_catalog(tmp_path: Path) -> None:
    state = _reward_state(deck=(Card(id="pommel_strike", name="Pommel Strike"), Card(id="strike_ironclad")))
    memory = MemoryContext(run={}, working={})
    db = CardDB(tmp_path / "cards.sqlite")
    db.put_many([_fact(), _fact("strike_ironclad", "Deal 6 damage.")])

    with_catalog = await ContextCompiler(StrategyLibrary(), db, ContextBudget()).build(
        state, "run", memory, "t"
    )
    without = await ContextCompiler(StrategyLibrary(), None, ContextBudget()).build(state, "run", memory, "t")

    owned = json.loads(with_catalog.user)["L4_deck_facts"]
    assert [row["id"] for row in owned] == ["pommel_strike"]  # starter cards are skipped
    assert owned[0]["text"] == "Deal 9 damage. Draw 1 card."
    assert "L4_deck_facts" not in json.loads(without.user)
    db.close()


async def test_static_card_facts_cover_missing_offer_text_and_deck_roles(tmp_path: Path) -> None:
    state = _reward_state(deck=(Card(id="side_step"),), offer_text="")
    library = StrategyLibrary()
    with closing(CardDB(tmp_path / "cards.sqlite")) as db:
        db.put_many([_fact("inflame", "Gain 2 Strength."), _fact("side_step", "Gain 6 Block.")])
        compiler = ContextCompiler(library, db)
        context = await compiler.build(state, "run", MemoryContext(run={}, working={}), "t")

        assert json.loads(context.user)["L4_card_facts"][0]["text"] == "Gain 2 Strength."
        assert "block" in DeckAnalyzer(library, db).analyze(state)["strengths"]
        assert "block" not in DeckAnalyzer(library).analyze(state)["strengths"]

        picker = state.model_copy(update={"scene": Scene.CARD_SELECTION, "combat": CombatState()})
        context = await compiler.build(picker, "combat", MemoryContext(run={}, working={}), "t")
        assert json.loads(context.user)["L4_card_facts"][0]["card_id"] == "inflame"


def _combat_state_with_block_card() -> GameState:
    defend = Card(
        id="defend_ironclad",
        ref="card:defend",
        type="skill",
        cost=1,
        text="Gain 5 Block.",
        values=PublicFacts.of({"Block": 5}),
        playable=True,
    )
    enemy = Enemy(
        id="slime", ref="enemy:0", hp=30, max_hp=30, intents=(Intent(type="Attack", damage=10, hits=1),)
    )
    return GameState(
        scene=Scene.COMBAT,
        run=RunState(id="r", character="ironclad", hp=40, max_hp=80, max_energy=3),
        combat=CombatState(energy=3, turn=1, hand=(defend,), enemies=(enemy,)),
        legal_actions=(
            Action(
                id="combat:play:defend", decision_id="d", kind=ActionKind.PLAY_CARD, card_id="card:defend"
            ),
            Action(id="combat:end_turn", decision_id="d", kind=ActionKind.END_TURN),
        ),
        revision=1,
        decision_id="d",
        game_version=VERSION,
    )


async def test_prompt_only_offers_evaluations_for_actions_that_are_still_legal() -> None:
    state = _combat_state_with_block_card()
    assessment = assess(state)
    all_ids = {row["action_id"] for row in assessment["action_evaluations"]}
    assert len(all_ids) >= 1

    banned = sorted(all_ids)[0]
    narrowed = state.model_copy(
        update={"legal_actions": tuple(a for a in state.legal_actions if a.id != banned)}
    )
    context = await ContextCompiler(StrategyLibrary(), None, ContextBudget()).build(
        narrowed, "combat", MemoryContext(run={}, working={}, assessment=assessment), "t"
    )

    offered = {row["action_id"] for row in json.loads(context.user).get("action_evaluations", [])}
    assert banned not in offered
    assert offered == all_ids - {banned}
    assert {row["action_id"] for row in context.action_evaluations} == offered


def test_checked_in_sync_rejects_damaged_or_foreign_exports(tmp_path: Path) -> None:
    with closing(CardDB(tmp_path / "cards.sqlite")) as db:
        assert db.needs_sync(VERSION)
        db.put_many([_fact()])
        expected = f"loaded_game_model:{VERSION}:mod-1"
        assert not db.needs_sync(VERSION, expected_source_version=expected)
        assert db.needs_sync(VERSION, expected_source_version=f"loaded_game_model:{VERSION}:mod-2")

        with db.db:
            db.db.execute("UPDATE cards SET payload=?", (_fact(text="Changed text.").model_dump_json(),))
        assert db.needs_sync(VERSION, expected_source_version=expected)


@pytest.mark.parametrize("version", ["", "unknown"])
async def test_unknown_game_version_never_creates_a_database(tmp_path: Path, version: str) -> None:
    class Unversioned(CatalogEnvironment):
        async def health(self) -> dict:
            self.game_version = version
            return {}

    session = AgentSession(_config(tmp_path))
    await session._prepare_environment(Unversioned())
    assert session.cards is None
