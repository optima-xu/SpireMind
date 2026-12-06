"""Configuration, API key masking, RunTracker validation, and AgentSession walkthrough tests."""

from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from pathlib import Path

import httpx
import pytest

from spiremind.agent import policies
from spiremind.agent import session as session_module
from spiremind.agent.deck import DeckAnalyzer
from spiremind.agent.session import AgentSession, validate_entry
from spiremind.agent.tracker import RunTracker
from spiremind.config import (
    Config,
    api_key_status,
    canonical_bridge_url,
    load_config,
    safe_extra_body,
    save_settings,
)
from spiremind.domain.decision import ProviderError, StrategyUpdate
from spiremind.domain.state import Action, ActionKind, Card, GameState, PublicFacts, RunState, Scene
from spiremind.knowledge.loader import CardDB
from tests.helpers import MockEnvironment, demo_states


def test_config_ignores_removed_legacy_sections_and_loads_literal_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SPIREMIND_MODEL", raising=False)
    monkeypatch.setenv("PROCESS_VAR", "from-process")
    monkeypatch.delenv("FILE_VAR", raising=False)

    (tmp_path / ".env").write_text(
        '\ufeffPROCESS_VAR="overridden"\nFILE_VAR=literal$(expr) # comment\n',
        encoding="utf-8",
    )
    (tmp_path / "config.local.toml").write_text(
        '[model]\nmodel = "deepseek-chat"\n\n[memory]\nenabled = true\n',
        encoding="utf-8",
    )

    cfg = load_config(None)
    assert cfg.model.model == "deepseek-chat"
    assert os.environ["PROCESS_VAR"] == "from-process"
    assert os.environ["FILE_VAR"] == "literal$(expr)"

    (tmp_path / ".env").write_text("bad line with secret-value\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 1") as exc:
        load_config(None)
    assert "secret-value" not in str(exc.value)


def test_save_settings_masks_api_key_and_redacts_extra_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUSTOM_KEY_ENV", "")
    cfg_path = tmp_path / "config.local.toml"
    env_path = tmp_path / ".env"
    env_path.write_text("# comment\nOTHER=1\n", encoding="utf-8")

    cfg = Config.model_validate(
        {
            "model": {"model": "deepseek-chat", "api_key_env": "CUSTOM_KEY_ENV"},
            "game": {"character": "silent", "ascension": 3},
        }
    )
    save_settings(cfg, cfg_path, env_path, new_api_key="sk-1234567890abcd")

    reloaded = load_config(cfg_path, env_path=env_path)
    assert reloaded.model.model == "deepseek-chat"
    assert reloaded.game.character == "silent"
    assert reloaded.game.ascension == 3

    status = api_key_status("CUSTOM_KEY_ENV")
    assert status == {"env_var": "CUSTOM_KEY_ENV", "configured": True, "masked": "sk-1****abcd"}
    assert "OTHER=1" in env_path.read_text(encoding="utf-8")

    assert safe_extra_body({"enable_thinking": False, "nested": {"api_key": "x", "mode": "safe"}}) == {
        "enable_thinking": False,
        "nested": {"mode": "safe"},
    }
    assert canonical_bridge_url("HTTP://LOCALHOST:80/mcp/") == "http://localhost"


def test_settings_round_trip_literal_values_without_persisting_nested_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_name = "SPIREMIND_TEST_LITERAL"
    monkeypatch.delenv(key_name, raising=False)
    paths = (tmp_path / "config.local.toml", tmp_path / ".env")
    extra = {"vendor.options": {"labels": ["中文 ✨", "preserved"], "bearer": "example-secret"}}
    cfg = Config.model_validate(
        {"model": {"api_key_env": key_name, "extra_body": extra, "max_tokens": None, "temperature": None}}
    )
    literal_key = 'test$(expression) # literal\\"'
    save_settings(cfg, *paths, new_api_key=literal_key)
    monkeypatch.delenv(key_name)

    loaded = load_config(paths[0], env_path=paths[1])
    assert loaded.model.extra_body == {"vendor.options": {"labels": ["中文 ✨", "preserved"]}}
    assert loaded.model.max_tokens is None and loaded.model.temperature is None
    assert os.environ[key_name] == literal_key
    assert "example-secret" not in paths[0].read_text(encoding="utf-8")


def test_validate_entry_rules(states: list[GameState]) -> None:
    validate_entry(states[0], "start")
    with pytest.raises(ValueError, match="main menu"):
        validate_entry(states[4], "start")

    saved = states[0].model_copy(
        update={
            "legal_actions": states[0].legal_actions
            + (Action(id="continue", decision_id=states[0].decision_id, kind=ActionKind.CONTINUE_RUN),)
        }
    )
    with pytest.raises(ValueError, match="attach"):
        validate_entry(saved, "start")
    validate_entry(saved, "attach")
    with pytest.raises(ValueError, match="No active"):
        validate_entry(states[0], "attach")


async def test_run_tracker_rejects_unsupported_strength_claim_in_boss_plan(tmp_path: Path) -> None:
    db = CardDB(tmp_path / "cards.sqlite")
    from spiremind.domain.state import CardFact

    db.put_many(
        [
            CardFact(
                card_id="pommel_strike",
                game_version="v0.111.0",
                source_version="test",
                text="Deal 9 damage. Draw 1 card.",
                cost=1,
                type="attack",
                values=PublicFacts.of({"Damage": 9, "Cards": 1}),
            )
        ]
    )
    tracker = RunTracker(cards=db)
    card = Card(id="pommel_strike", ref="c0", type="attack", cost=1, name="Pommel Strike")
    shop = GameState(
        scene=Scene.SHOP,
        decision_id="s-1",
        revision=1,
        game_version="v0.111.0",
        run=RunState(id="run-1", floor=5, hp=60, max_hp=80, deck=(card,), boss="Guardian"),
        legal_actions=(Action(id="shop:proceed", decision_id="s-1", kind=ActionKind.PROCEED),),
    )
    next_state = shop.model_copy(update={"decision_id": "s-2", "revision": 2})
    audit = tracker.update(
        shop,
        shop.legal_actions[0],
        next_state,
        StrategyUpdate(boss_plan="Stack Strength using Pommel Strike"),
    )
    assert audit is not None
    assert audit["rejected"]["boss_plan"] == "unsupported_strength_source"
    db.close()


@pytest.mark.parametrize("from_menu", [True, False])
async def test_agent_session_complete_walkthrough_writes_unified_trace(
    tmp_path: Path, from_menu: bool
) -> None:
    cfg = Config.model_validate({"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0}})
    sequence = demo_states() if from_menu else demo_states()[2:]
    env = MockEnvironment(sequence)
    session = AgentSession(cfg)

    summary = await session.run_until_done(
        run_mode="start" if from_menu else "attach",
        policy="rules",
        env=env,
        validate_initial=True,
    )
    assert summary["complete"] is True
    assert summary["outcome"] == "death"
    assert summary["steps"] == len(env.executed) == len(sequence) - 1
    assert session.status == "idle"

    trace_dir = tmp_path / session.attempt_id
    steps = [
        json.loads(line) for line in (trace_dir / "steps.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(steps) == len(sequence) - 1
    assert all(s["verify_ok"] for s in steps)
    assert json.loads((trace_dir / "summary.json").read_text(encoding="utf-8"))["outcome"] == "death"


async def test_exhausted_policy_actions_stop_the_run_as_a_decision_error(tmp_path: Path) -> None:
    cfg = Config.model_validate(
        {"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0, "error_retry_seconds": 0}}
    )
    session = AgentSession(cfg)
    events = session.subscribe()
    event = next(state for state in demo_states() if state.scene == Scene.EVENT)
    sequence = []
    for revision in range(1, 5):
        decision_id = f"event:{revision}"
        action = event.legal_actions[0].model_copy(update={"decision_id": decision_id})
        sequence.append(
            event.model_copy(
                update={"decision_id": decision_id, "revision": revision, "legal_actions": (action,)}
            )
        )

    summary = await session.run_until_done(env=MockEnvironment(sequence))

    assert summary["outcome"] == "error"
    assert summary["verified_actions"] == 3
    assert session.status == "error"
    errors = []
    while not events.empty():
        packet = events.get_nowait()
        if packet["type"] == "error":
            errors.append(packet["data"]["stage"])
    assert errors == ["decision"]


async def test_post_action_disconnect_preserves_the_verified_step(tmp_path: Path) -> None:
    class MissingFirstObservation(MockEnvironment):
        missed = False

        async def observe(self):
            if self.executed and not self.missed:
                self.missed = True
                raise httpx.ReadError("transient disconnect after action")
            return await super().observe()

    cfg = Config.model_validate({"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0}})
    session = AgentSession(cfg)
    env = MissingFirstObservation(demo_states()[-2:])

    summary = await session.run_until_done(env=env)

    assert env.missed and len(env.executed) == 1
    assert summary["outcome"] == "death"
    assert summary["steps"] == summary["verified_actions"] == 1
    recorded = json.loads((tmp_path / session.attempt_id / "steps.jsonl").read_text(encoding="utf-8"))
    assert recorded["decision"]["action"]["id"] == env.executed[0].id


async def test_terminal_manual_step_finalizes_a_paused_run_once(tmp_path: Path) -> None:
    cfg = Config.model_validate({"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0}})
    env = MockEnvironment(demo_states()[-2:])
    session = AgentSession(cfg, env_factory=lambda _: env)
    events = session.subscribe()
    await session.attach_run(policy="rules")
    session.pause()

    assert (await session.step_once(policy="rules"))["terminal"]
    assert session._task is not None
    summary = await asyncio.wait_for(session._task, timeout=1)

    assert len(env.executed) == 1
    assert summary["outcome"] == "death"
    assert session.status == "idle"
    event_types = []
    while not events.empty():
        event_types.append(events.get_nowait()["type"])
    assert event_types.count("run_finished") == 1


async def test_failed_model_requests_count_toward_the_run_budget(tmp_path: Path) -> None:
    class FailedChoice:
        async def choose(self, _context, _legal_ids):
            error = ProviderError("invalid decision reply")
            error.input_tokens = 25
            error.output_tokens = 5
            raise error

    cfg = Config.model_validate(
        {"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0, "max_total_tokens": 30}}
    )
    sequence = demo_states()[2:]
    env = MockEnvironment(sequence)

    summary = await AgentSession(cfg).run_until_done(policy="model", env=env, provider=FailedChoice())

    assert summary["outcome"] == "token_budget"
    assert len(env.executed) == summary["fallbacks"] == 1
    assert (summary["input_tokens"], summary["output_tokens"]) == (25, 5)


async def test_a_decision_reuses_assessment_and_deck_analysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assessments: Counter[str] = Counter()
    deck_analyses: Counter[str] = Counter()
    assess = session_module.assess
    analyze = DeckAnalyzer.analyze

    def count_assessment(state, **kw):
        assessments[state.decision_id] += 1
        return assess(state, **kw)

    def count_deck_analysis(analyzer, state):
        deck_analyses[state.decision_id] += 1
        return analyze(analyzer, state)

    monkeypatch.setattr(session_module, "assess", count_assessment)
    monkeypatch.setattr(policies, "assess", count_assessment)
    monkeypatch.setattr(DeckAnalyzer, "analyze", count_deck_analysis)
    sequence = demo_states()[2:]
    combat = next(state for state in sequence if state.scene == Scene.COMBAT)
    cfg = Config.model_validate({"runtime": {"runs_dir": str(tmp_path), "step_delay_seconds": 0}})

    await AgentSession(cfg).run_until_done(env=MockEnvironment(sequence), policy="rules")

    assert assessments == {combat.decision_id: 1}
    assert deck_analyses == {state.decision_id: 1 for state in sequence[:-1]}


async def test_start_overrides_apply_only_to_the_current_run(tmp_path: Path):
    env = MockEnvironment()
    cfg = Config.model_validate({"runtime": {"runs_dir": str(tmp_path)}})
    session = AgentSession(cfg, env_factory=lambda _: env)
    await session.start_run(character="silent", ascension=5, policy="rules")
    assert session.config.game.character == "silent"

    await session.stop()

    assert session.config is cfg
    assert session.status == "idle"


def test_example_config_and_deepseek_preset_use_configured_model_and_auto_calculator() -> None:
    from spiremind.config import PROVIDER_PRESETS

    cfg = load_config(Path("config.example.toml"), env_path=Path("nonexistent.env"))
    assert cfg.model.model == "deepseek-v4-flash-1017"
    assert cfg.model.calculator_mode == "auto"
    assert PROVIDER_PRESETS["deepseek"]["model"] == "deepseek-v4-flash-1017"
    assert PROVIDER_PRESETS["deepseek"]["calculator_mode"] == "auto"
