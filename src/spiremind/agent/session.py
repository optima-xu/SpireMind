"""Async AgentSession state machine orchestrating observe -> plan/decide -> validate -> execute -> trace."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from spiremind.agent.deck import DeckAnalyzer
from spiremind.agent.mechanics.planner import assess
from spiremind.agent.policies import (
    CombatStrategy,
    DecisionFrame,
    EventStrategy,
    MapStrategy,
    RunStrategy,
    SceneRouter,
    lifecycle_decision,
)
from spiremind.agent.prompt import ContextCompiler
from spiremind.agent.tracker import RunTracker
from spiremind.agent.views import state_view
from spiremind.bridge.client import MCPEnvironment
from spiremind.config import Config, GameConfig, redact_config
from spiremind.domain.decision import (
    CardFactSource,
    ContextBudget,
    DecisionProvider,
    EnvironmentError,
    GameEnvironment,
    ProviderError,
)
from spiremind.domain.safety import ActionValidator, NoProgress, ProgressGuard
from spiremind.domain.state import ActionKind, GameState, Scene, owner_for
from spiremind.domain.util import resolve
from spiremind.knowledge.loader import CardDB, EnemyKnowledge, StrategyLibrary
from spiremind.llm.client import OpenAIProvider
from spiremind.storage.trace_store import TraceWriter

SessionStatus = Literal["idle", "running", "paused", "stopping", "error"]
PolicyMode = Literal["model", "rules"]
RunMode = Literal["start", "attach"]

CARD_DB_FILENAME = "cards.sqlite"
# Scenes with no run in progress: nothing to analyse or draw a state view for.
_NO_RUN_SCENES = {Scene.MAIN_MENU, Scene.CHARACTER_SELECT, Scene.UNKNOWN}
logger = logging.getLogger(__name__)


class _UnverifiedAction(EnvironmentError):
    """An action was sent, but the bridge never returned a stable follow-up."""


def validate_entry(state: GameState, mode: RunMode) -> None:
    """Validate that the observed game scene is legal for starting a new run or attaching."""
    has_saved = any(action.kind == ActionKind.CONTINUE_RUN for action in state.legal_actions)
    if mode == "start":
        if state.scene not in {Scene.MAIN_MENU, Scene.CHARACTER_SELECT}:
            raise ValueError("Start requires the game to be on the main menu")
        if state.scene == Scene.MAIN_MENU and has_saved:
            raise ValueError("Cannot start a new run over an existing saved run; attach instead")
        return
    if state.scene == Scene.MAIN_MENU and not has_saved:
        raise ValueError("No active or saved run to attach to")


class AgentSession:
    """Async session controller backing both the Web UI and headless CLI."""

    def __init__(
        self,
        config: Config,
        *,
        env_factory: Callable[[Config], GameEnvironment] | None = None,
        provider_factory: Callable[[Config], DecisionProvider] | None = None,
    ) -> None:
        self.config = config
        self._env_factory = env_factory or self._default_env_factory
        self._provider_factory = provider_factory or self._default_provider_factory

        self.library = StrategyLibrary()
        self.enemies = EnemyKnowledge()
        self.cards: CardDB | None = None  # opened lazily once a live bridge can fill it
        self.analyzer = DeckAnalyzer(self.library)
        self.compiler = self._make_compiler()
        self.tracker = RunTracker()
        self.validator = ActionValidator()
        self.progress = ProgressGuard()

        self.status: SessionStatus = "idle"
        self.run_mode: RunMode = "attach"
        self.policy: PolicyMode = "model"
        self.attempt_id: str | None = None
        self.latest_state: GameState | None = None
        self.latest_decision: dict[str, Any] | None = None
        self.latest_assessment: dict[str, Any] | None = None
        self.recent_steps: deque[dict[str, Any]] = deque(maxlen=200)
        self.stats: dict[str, Any] = self._empty_stats()
        self.last_error: str | None = None
        self.catalog_warning: str | None = None

        self._op_lock = asyncio.Lock()
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        self._stop_requested = False
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._active_trace: TraceWriter | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._run_started_mono: float = 0.0
        self._assessment_key: tuple | None = None
        self._assessment: dict[str, Any] = {}
        self._router_provider: DecisionProvider | None = None
        self._router: SceneRouter | None = None
        self._catalog_key: tuple[str, str] | None = None

    # ------------------------------------------------------------------ construction helpers

    @staticmethod
    def _empty_stats() -> dict[str, Any]:
        return {
            "steps": 0,
            "verified_actions": 0,
            "fallbacks": 0,
            "policy_rules": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }

    @staticmethod
    def _default_env_factory(cfg: Config) -> GameEnvironment:
        return MCPEnvironment(cfg.game, Path(cfg.runtime.runs_dir) / ".pending.json")

    @staticmethod
    def _default_provider_factory(cfg: Config) -> DecisionProvider:
        return OpenAIProvider(cfg.model)

    def _make_compiler(self) -> ContextCompiler:
        runtime = self.config.runtime
        return ContextCompiler(
            self.library,
            cards=self.cards,
            budget=ContextBudget(runtime.context_tokens, runtime.max_context_tokens),
            enemies=self.enemies,
        )

    def _loop_active(self) -> bool:
        return self._task is not None and not self._task.done()

    def check_config_change(self) -> None:
        if self.status in {"running", "paused", "stopping"} or self._loop_active():
            raise RuntimeError("Cannot modify runtime settings while a run is active")
        if self._op_lock.locked():
            raise RuntimeError("Cannot modify runtime settings during a session operation")

    def update_config(self, config: Config) -> None:
        self.check_config_change()
        if config != self.config and self._active_trace is not None:
            self._finish_trace(self._active_trace, "stopped")
        if Path(config.runtime.runs_dir) != Path(self.config.runtime.runs_dir):
            self._detach_cards()
        self.config = config
        self.compiler = self._make_compiler()
        self._router = None
        self._router_provider = None

    def close(self) -> None:
        """Release the card database. The session can be reused; the database reopens on demand."""
        self._detach_cards()

    # ------------------------------------------------------------------ card catalog

    def _attach_cards(self, cards: CardDB | None) -> None:
        if cards is not self.cards:
            self.analyzer.cache.clear()
        self.cards = cards
        self.analyzer.cards = cards
        self.tracker.cards = cards
        self.compiler.cards = cards

    def _detach_cards(self) -> None:
        if self.cards is not None:
            self.cards.close()
        self._attach_cards(None)
        self._catalog_key = None
        self.catalog_warning = None

    async def _prepare_environment(self, env: GameEnvironment) -> None:
        """Handshake with a live bridge: learn the game version, then sync the static card catalog.

        The version handshake matters beyond cards: every version-gated component (combat planner,
        strategy packages, enemy facts) stays disabled while the state reports an unknown version.
        """
        if not isinstance(env, CardFactSource):
            return
        health = await env.health()
        version = env.game_version
        if not version or version == "unknown":
            self._detach_cards()
            self._warn_about_catalog("The bridge did not report a game version.")
            return
        expected = f"loaded_game_model:{version}:mod-{health.get('mod_version')}"
        key = (version, expected)
        if self._catalog_key == key:
            return
        try:
            if self.cards is None:
                self._attach_cards(CardDB(Path(self.config.runtime.runs_dir) / CARD_DB_FILENAME))
            assert self.cards is not None
            if self.cards.needs_sync(version, expected_source_version=expected):
                facts = await env.card_facts()
                if not facts or any((fact.game_version, fact.source_version) != key for fact in facts):
                    raise EnvironmentError("Card export does not match the active game and mod version")
                self.cards.put_many(facts)
            self._catalog_key = key
            self.catalog_warning = None
        except Exception as exc:
            self._detach_cards()
            self._warn_about_catalog(f"Card catalog unavailable. {exc}")

    def _warn_about_catalog(self, message: str) -> None:
        self.catalog_warning = message
        self._emit("warning", {"message": message, "stage": "card_catalog"})

    # ------------------------------------------------------------------ events and snapshots

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        packet = {"type": event_type, "data": data}
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(packet)
            except Exception:
                stale.append(queue)
        for queue in stale:
            self._subscribers.discard(queue)

    def _set_status(self, status: SessionStatus, error: str | None = None) -> None:
        self.status = status
        if error is not None:
            self.last_error = error
        elif status in {"running", "idle"}:
            self.last_error = None
        self._emit(
            "session_status",
            {
                "status": self.status,
                "run_mode": self.run_mode,
                "policy": self.policy,
                "attempt_id": self.attempt_id,
                "last_error": self.last_error,
            },
        )

    def _safe_state_view(self, state: GameState | None) -> dict[str, Any] | None:
        if state is None or state.scene in {*_NO_RUN_SCENES, Scene.GAME_OVER}:
            return None
        try:
            return state_view(state, owner_for(state))
        except Exception:
            return None

    def _cached_assess(self, state: GameState, *, lost_hp_this_turn: bool = False) -> dict[str, Any]:
        """One assessment per (decision, legal actions, HP-loss flag); the bounded search is costly."""
        key = (
            state.decision_id,
            state.revision,
            state.game_version,
            tuple(action.id for action in state.legal_actions),
            lost_hp_this_turn,
        )
        if self._assessment_key != key:
            self._assessment = assess(state, lost_hp_this_turn=lost_hp_this_turn)
            self._assessment_key = key
        return self._assessment

    def _assessment_for(self, state: GameState | None) -> dict[str, Any] | None:
        if state is None or state.scene != Scene.COMBAT or state.combat is None:
            return None
        try:
            policy_state = self.progress.policy_state(state)
            return self._cached_assess(policy_state, lost_hp_this_turn=self.tracker.working.lost_hp_this_turn)
        except Exception:
            return None

    def _state_event(self, state: GameState) -> dict[str, Any]:
        return {
            "state": state.model_dump(mode="json"),
            "state_view": self._safe_state_view(state),
            "combat_assessment": self.latest_assessment,
            "run_context": self.tracker.summary(),
            "catalog_warning": self.catalog_warning,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "run_mode": self.run_mode,
            "policy": self.policy,
            "attempt_id": self.attempt_id,
            "state": self.latest_state.model_dump(mode="json") if self.latest_state else None,
            "state_view": self._safe_state_view(self.latest_state),
            "latest_decision": self.latest_decision,
            "combat_assessment": self.latest_assessment,
            "run_context": self.tracker.summary(),
            "catalog_warning": self.catalog_warning,
            "recent_steps": list(self.recent_steps),
            "stats": dict(self.stats),
            "last_error": self.last_error,
        }

    def _router_for(self, provider: DecisionProvider | None) -> SceneRouter:
        if self._router is None or self._router_provider is not provider:
            self._router = SceneRouter(
                CombatStrategy(self.compiler, provider, settings=self.config.strategy),
                RunStrategy(self.compiler, provider),
                MapStrategy(self.compiler, provider),
                EventStrategy(self.compiler, provider),
            )
            self._router_provider = provider
        return self._router

    # ------------------------------------------------------------------ one-shot operations

    async def observe_once(self) -> GameState:
        async with self._op_lock:
            env = self._env_factory(self.config)
            try:
                await self._prepare_environment(env)
                state = await env.observe()
            finally:
                await _close_quietly(env)
            self.latest_state = state
            if not state.terminal and state.scene not in _NO_RUN_SCENES:
                self.tracker.ensure_analysis(state, self.analyzer)
            self.latest_assessment = self._assessment_for(state)
            self._emit("state_updated", self._state_event(state))
            return state

    async def step_once(
        self,
        policy: PolicyMode | None = None,
        *,
        env: GameEnvironment | None = None,
        provider: DecisionProvider | None = None,
    ) -> dict[str, Any]:
        async with self._op_lock:
            if self.status in {"running", "stopping"} or (self.status != "paused" and self._loop_active()):
                raise RuntimeError("Pause or stop the continuous loop before stepping manually")
            chosen_policy = policy or self.policy
            if self.status != "paused":
                self.policy = chosen_policy
            owned_env = env is None
            owned_provider = provider is None and chosen_policy == "model"
            active_env = env or self._env_factory(self.config)
            active_provider = (
                provider
                if provider is not None
                else (self._provider_factory(self.config) if chosen_policy == "model" else None)
            )
            if self._active_trace is None:
                self._reset_run_buffers()
                self._active_trace = TraceWriter(
                    self.config.runtime.runs_dir,
                    f"interactive_{chosen_policy}",
                    redact_config(self.config),
                )
                self.attempt_id = self._active_trace.attempt_id
                self._emit("session_snapshot", self.snapshot())
            try:
                await self._prepare_environment(active_env)
                res = await self._perform_step(active_env, active_provider, self._active_trace, self.run_mode)
                if res.get("terminal"):
                    if self.status == "paused" and self._loop_active():
                        self._pause_event.set()
                    else:
                        self._finish_trace(self._active_trace, res.get("outcome", "complete"))
                return res
            finally:
                if owned_provider:
                    await _close_quietly(active_provider)
                if owned_env:
                    await _close_quietly(active_env)

    # ------------------------------------------------------------------ continuous run lifecycle

    async def start_run(
        self,
        *,
        character: str | None = None,
        ascension: int | None = None,
        policy: PolicyMode = "model",
        game_override: GameConfig | None = None,
    ) -> dict[str, Any]:
        return await self._launch(
            run_mode="start",
            policy=policy,
            character=character,
            ascension=ascension,
            game_override=game_override,
        )

    async def attach_run(self, *, policy: PolicyMode = "model") -> dict[str, Any]:
        return await self._launch(run_mode="attach", policy=policy)

    def _begin_run(
        self, prefix: str, run_mode: RunMode, policy: PolicyMode, initial_state: GameState
    ) -> TraceWriter:
        """Reset per-run buffers, open the trace and flip the session to running."""
        if self._active_trace is not None:
            self._finish_trace(self._active_trace, "stopped")
        self._reset_run_buffers()
        self.run_mode = run_mode
        self.policy = policy
        self.latest_state = initial_state
        self.latest_assessment = self._assessment_for(initial_state)
        self._stop_requested = False
        self._pause_event.set()
        self._run_started_mono = time.monotonic()
        trace = TraceWriter(self.config.runtime.runs_dir, f"{prefix}_{policy}", redact_config(self.config))
        self._active_trace = trace
        self.attempt_id = trace.attempt_id
        self._set_status("running")
        self._emit("session_snapshot", self.snapshot())
        return trace

    async def _launch(
        self,
        *,
        run_mode: RunMode,
        policy: PolicyMode,
        character: str | None = None,
        ascension: int | None = None,
        game_override: GameConfig | None = None,
    ) -> dict[str, Any]:
        async with self._op_lock:
            if self.status in {"running", "paused", "stopping"} or self._loop_active():
                raise RuntimeError("A session is already active; stop it first")

            original_config = launch_config = self.config
            if character is not None or ascension is not None or game_override is not None:
                overrides = {
                    k: v for k, v in {"character": character, "ascension": ascension}.items() if v is not None
                }
                game_cfg = game_override or GameConfig.model_validate(
                    self.config.game.model_dump() | overrides
                )
                launch_config = self.config.model_copy(update={"game": game_cfg})

            env = self._env_factory(launch_config)
            try:
                await self._prepare_environment(env)
                initial_state = await env.observe()
                validate_entry(initial_state, run_mode)
            finally:
                await _close_quietly(env)

            self.config = launch_config
            try:
                trace = self._begin_run("ui", run_mode, policy, initial_state)
            except BaseException:
                self.config = original_config
                raise
            self._task = asyncio.create_task(
                self._run_loop(trace, run_mode, policy, restore_config=original_config),
                name=f"session-{trace.attempt_id}",
            )
            return {
                "attempt_id": self.attempt_id,
                "status": self.status,
                "policy": self.policy,
                "run_mode": run_mode,
            }

    def pause(self) -> dict[str, Any]:
        if self.status != "running":
            return {"status": self.status, "attempt_id": self.attempt_id}
        self._pause_event.clear()
        self._set_status("paused")
        return {"status": self.status, "attempt_id": self.attempt_id}

    def resume(self) -> dict[str, Any]:
        if self.status != "paused":
            return {"status": self.status, "attempt_id": self.attempt_id}
        self._pause_event.set()
        self._set_status("running")
        return {"status": self.status, "attempt_id": self.attempt_id}

    async def stop(self) -> dict[str, Any]:
        task = self._task
        if task is None or task.done():
            async with self._op_lock:
                task = self._task
                if task is None or task.done():
                    self._stop_requested = False
                    self._pause_event.set()
                    if self._active_trace is not None:
                        self._finish_trace(self._active_trace, "stopped")
                    if self.status != "idle":
                        self._set_status("idle")
                    return {"status": self.status, "attempt_id": self.attempt_id}

        self._stop_requested = True
        self._pause_event.set()
        self._set_status("stopping")
        try:
            await asyncio.wait_for(task, timeout=15.0)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return {"status": self.status, "attempt_id": self.attempt_id}

    async def run_until_done(
        self,
        *,
        run_mode: RunMode = "attach",
        policy: PolicyMode = "rules",
        env: GameEnvironment | None = None,
        provider: DecisionProvider | None = None,
        validate_initial: bool = False,
    ) -> dict[str, Any]:
        """Run a full session in-process cleanly (used by `spiremind play` CLI and offline tests)."""
        if env is not None:
            async with self._op_lock:
                if self.status in {"running", "paused", "stopping"} or self._loop_active():
                    raise RuntimeError("A session is already active; stop it first")
                await self._prepare_environment(env)
                initial = await env.observe()
                if validate_initial:
                    validate_entry(initial, run_mode)
                trace = self._begin_run("play", run_mode, policy, initial)
                self._task = task = asyncio.create_task(
                    self._run_loop(trace, run_mode, policy, env_override=env, provider_override=provider)
                )
            return await task

        await self._launch(run_mode=run_mode, policy=policy)
        assert self._task is not None
        return await self._task

    def _reset_run_buffers(self) -> None:
        self.tracker.reset()
        self.progress = ProgressGuard()
        self.latest_state = None
        self.latest_decision = None
        self.latest_assessment = None
        self._assessment_key = None
        self._assessment = {}
        self.recent_steps.clear()
        self.stats = self._empty_stats()
        self.last_error = None

    def _budget_outcome(self) -> str | None:
        runtime = self.config.runtime
        if self.stats["steps"] >= runtime.max_steps:
            return "max_steps"
        if (
            runtime.max_total_tokens is not None
            and self.stats["input_tokens"] + self.stats["output_tokens"] >= runtime.max_total_tokens
        ):
            return "token_budget"
        if (
            runtime.max_seconds is not None
            and time.monotonic() - self._run_started_mono >= runtime.max_seconds
        ):
            return "time_budget"
        return None

    def _finish_trace(self, trace: TraceWriter, outcome: str) -> dict[str, Any]:
        last_run = self.latest_state.run if self.latest_state else None
        summary = {
            "outcome": outcome,
            "complete": outcome in {"victory", "death"},
            "steps": self.stats["steps"],
            "verified_actions": self.stats["verified_actions"],
            "fallbacks": self.stats["fallbacks"],
            "policy_rules": self.stats["policy_rules"],
            "input_tokens": self.stats["input_tokens"],
            "output_tokens": self.stats["output_tokens"],
            "character": last_run.character if last_run else self.config.game.character,
            "ascension": last_run.ascension if last_run else self.config.game.ascension,
            "game_version": self.latest_state.game_version if self.latest_state else None,
            "floor": last_run.floor if last_run else 0,
            "hp": last_run.hp if last_run else 0,
            "max_hp": last_run.max_hp if last_run else 0,
            "error": self.last_error,
        }
        try:
            trace.finish(summary)
        except OSError:
            message = "Could not save the run summary"
            summary.update(outcome="error", complete=False, error=message)
            self._set_status("error", message)
            self._emit("error", {"message": message, "stage": "trace"})
        if self._active_trace is trace:
            self._active_trace = None
        self._emit("run_finished", {"attempt_id": trace.attempt_id, "summary": summary})
        return summary

    async def _run_loop(
        self,
        trace: TraceWriter,
        run_mode: RunMode,
        policy: PolicyMode,
        *,
        env_override: GameEnvironment | None = None,
        provider_override: DecisionProvider | None = None,
        restore_config: Config | None = None,
    ) -> dict[str, Any]:
        env = env_override
        provider = provider_override
        outcome = "stopped"
        bridge_fail_started: float | None = None
        prepared = env_override is not None  # a caller-supplied environment was prepared by the caller

        try:
            if env is None:
                env = self._env_factory(self.config)
            if provider is None and policy == "model":
                provider = self._provider_factory(self.config)
            while not self._stop_requested:
                await self._pause_event.wait()
                try:
                    async with self._op_lock:
                        if self.latest_state is not None and self.latest_state.terminal:
                            outcome = "victory" if self.latest_state.victory else "death"
                            break
                        if self._stop_requested:
                            break
                        if not self._pause_event.is_set():
                            continue
                        budget_outcome = self._budget_outcome()
                        if budget_outcome:
                            outcome = budget_outcome
                            break
                        if not prepared:
                            await self._prepare_environment(env)
                            prepared = True
                        result = await self._perform_step(env, provider, trace, run_mode)
                    bridge_fail_started = None
                    if result.get("terminal"):
                        outcome = result.get("outcome", "complete")
                        break
                except (ProviderError, NoProgress, ValueError) as exc:
                    outcome = "error"
                    self._set_status("error", str(exc))
                    self._emit("error", {"message": str(exc), "stage": "decision"})
                    break
                except (EnvironmentError, httpx.TransportError) as exc:
                    now = time.monotonic()
                    if bridge_fail_started is None:
                        bridge_fail_started = now
                    remaining = self.config.runtime.error_retry_seconds - (now - bridge_fail_started)
                    if isinstance(exc, _UnverifiedAction) or remaining <= 0:
                        outcome = "error"
                        self._set_status("error", str(exc))
                        self._emit("error", {"message": str(exc), "stage": "bridge"})
                        break
                    await asyncio.sleep(min(self._bridge_retry_delay(), remaining))
                    continue

                if self.config.runtime.step_delay_seconds > 0 and not self._stop_requested:
                    await asyncio.sleep(self.config.runtime.step_delay_seconds)

        except asyncio.CancelledError:
            outcome = "cancelled"
        except Exception as exc:
            outcome = "error"
            self._set_status("error", str(exc))
            self._emit("error", {"message": str(exc), "stage": "session"})
        finally:
            if provider_override is None:
                await _close_quietly(provider)
            if env_override is None:
                await _close_quietly(env)
            summary = self._finish_trace(trace, outcome)
            if restore_config is not None:
                self.config = restore_config
            if self.status != "error":
                self._set_status("idle")
        return summary

    # ------------------------------------------------------------------ one decision step

    def _bridge_retry_delay(self) -> float:
        return min(1.0, max(0.2, self.config.runtime.step_delay_seconds))

    async def _observe_after_action(self, env: GameEnvironment) -> GameState:
        deadline = time.monotonic() + self.config.runtime.error_retry_seconds
        while True:
            try:
                return await env.observe()
            except (EnvironmentError, httpx.TransportError) as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _UnverifiedAction(f"Could not verify the action outcome. {exc}") from exc
                await asyncio.sleep(min(self._bridge_retry_delay(), remaining))

    async def _perform_step(
        self,
        env: GameEnvironment,
        provider: DecisionProvider | None,
        trace: TraceWriter,
        run_mode: RunMode,
    ) -> dict[str, Any]:
        before = await env.observe()
        self.latest_state = before
        if before.terminal:
            self.latest_assessment = None
            self._emit("state_updated", self._state_event(before))
            return {"terminal": True, "outcome": "victory" if before.victory else "death"}

        t0 = time.perf_counter()
        policy_state = self.progress.policy_state(before)
        assessment: dict[str, Any] | None = None
        excluded: dict[str, str] = {}
        frame: DecisionFrame | None = None
        strategy_name = "lifecycle"

        if policy_state.scene in {Scene.MAIN_MENU, Scene.CHARACTER_SELECT}:
            decision = lifecycle_decision(policy_state, self.config.game, new_run=(run_mode == "start"))
            if decision is None:
                raise ValueError(f"No lifecycle action available in scene {policy_state.scene.value}")
        else:
            strategy_name = owner_for(policy_state)
            self.tracker.ensure_analysis(policy_state, self.analyzer)
            memory = await self.tracker.context_for(policy_state, strategy_name)
            frame = DecisionFrame.prepare(policy_state, memory, assessor=self._cached_assess)
            excluded = dict(frame.excluded)
            assessment = frame.memory.assessment if frame.memory else None
            self.latest_assessment = assessment
            decision = (
                await self._router_for(provider)
                .route(frame.policy_state)
                .decide(frame.policy_state, frame.memory)
            )
        self.stats["input_tokens"] += decision.input_tokens
        self.stats["output_tokens"] += decision.output_tokens
        if decision.provider_error and not self.config.runtime.allow_fallback:
            raise ProviderError(decision.provider_error)
        if frame is not None:
            frame.validate(decision)

        self.validator.validate(before, decision.action)
        receipt = await env.execute(decision.action)
        after = await self._observe_after_action(env)
        verify_ok = bool(await resolve(env.verify(before, decision.action, after)))

        if verify_ok:
            self.progress.confirmed(before, decision.action, after)
        audit = self.tracker.update(
            before,
            decision.action,
            after,
            decision.strategy_update,
            semantic_success=verify_ok,
            producer=strategy_name if strategy_name != "lifecycle" else "event",
            analyzer=self.analyzer,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)

        self.stats["steps"] += 1
        self.stats["verified_actions"] += int(verify_ok)
        self.stats["fallbacks"] += int(decision.fallback)
        self.stats["policy_rules"] += int(bool(decision.policy_rule))

        decision_payload = {
            "action": decision.action.model_dump(mode="json"),
            "reason": decision.reason,
            "confidence": decision.confidence,
            "strategy_name": strategy_name,
            "policy_rule": decision.policy_rule,
            "model_name": decision.model_name,
            "calculations": decision.calculations,
            "fallback": decision.fallback,
            "provider_error": decision.provider_error,
            "strategy_update": decision.strategy_update.model_dump(mode="json")
            if decision.strategy_update
            else None,
            "strategy_update_audit": audit,
            "excluded": excluded,
            "action_evaluation": decision.action_evaluation,
        }
        self.latest_decision = decision_payload

        run_summary = self.tracker.summary()
        step_record = {
            "step": self.stats["steps"],
            "timestamp": datetime.now(UTC).isoformat(),
            "decision_id": before.decision_id,
            "revision": before.revision,
            "scene": before.scene.value,
            "state": before.model_dump(mode="json"),
            "decision": decision_payload,
            "combat_assessment": assessment,
            "run_context": run_summary,
            "receipt": receipt.model_dump(mode="json"),
            "verify_ok": verify_ok,
            "latency_ms": latency_ms,
            "input_tokens": decision.input_tokens,
            "output_tokens": decision.output_tokens,
            "error": decision.provider_error,
        }
        trace.record_step(step_record)
        self.recent_steps.append(step_record)

        self.latest_state = after
        self.latest_assessment = self._assessment_for(after)

        self._emit(
            "decision_made",
            {
                "step": self.stats["steps"],
                "scene": before.scene.value,
                "decision": decision_payload,
                "receipt": receipt.model_dump(mode="json"),
                "verify_ok": verify_ok,
                "latency_ms": latency_ms,
                "stats": dict(self.stats),
                "step_record": step_record,
            },
        )
        self._emit("state_updated", self._state_event(after))
        if after.terminal:
            return {"terminal": True, "outcome": "victory" if after.victory else "death"}
        return {"terminal": False, "step": self.stats["steps"], "verify_ok": verify_ok}


async def _close_quietly(resource: Any) -> None:
    if resource is None:
        return
    close = getattr(resource, "close", None)
    if callable(close):
        try:
            await resolve(close())
        except Exception as exc:
            logger.warning("Could not close %s (%s)", type(resource).__name__, type(exc).__name__)
