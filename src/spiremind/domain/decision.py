"""Decision contracts, run memory, token budgets, provider & environment ports."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from spiremind.domain.state import Action, ActionResult, CardFact, GameState

# --- Model output and decisions ---

RoutePreference = Annotated[str, Field(max_length=120)]


class StrategyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    boss_plan: str | None = Field(default=None, max_length=500)
    potion_policy: str | None = Field(default=None, max_length=300)
    gold_policy: str | None = Field(default=None, max_length=300)
    route_preferences: list[RoutePreference] | None = Field(default=None, max_length=5)
    current_goal: str | None = Field(default=None, max_length=300)


class ModelChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action_id: str = Field(min_length=1, max_length=300)
    reason: str = Field(max_length=800)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    strategy_update: StrategyUpdate | None = None


class Decision(BaseModel):
    action: Action
    reason: str
    confidence: float = 0
    strategy_update: StrategyUpdate | None = None
    model_name: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    calculations: list[dict[str, str]] = Field(default_factory=list)
    fallback: bool = False
    provider_error: str | None = None
    policy_rule: str | None = None
    action_evaluation: dict | None = None


# --- Run and working memory ---


class RunIntent(BaseModel):
    """A revisable objective derived from public state, not a stored action queue."""

    act: int | None = None
    observed_revision: int
    boss: str = ""
    priorities: list[str] = Field(default_factory=list)
    hp_reserve: int = 0
    evidence: list[str] = Field(default_factory=list)


class CombatFeedback(BaseModel):
    act: int | None
    floor: int
    hp_lost: int = 0
    hp_restored: int = 0
    unspent_energy: int = 0
    potions_used: int = 0
    observed_actions: int = 0
    ended: bool = False


class RunMemory(BaseModel):
    run_id: str
    game_version: str
    archetype_scores: dict[str, float] = Field(default_factory=dict)
    needs: dict[str, float] = Field(default_factory=dict)
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    boss_plan: str = ""
    potion_policy: str = "Use potions when they prevent substantial HP loss; do not die hoarding them."
    gold_policy: str = "Reserve gold for a meaningful deck improvement."
    route_preferences: list[str] = Field(default_factory=list)
    route_horizon: dict = Field(default_factory=dict)
    elite_readiness: float = 0
    derived_metrics: dict[str, float] = Field(default_factory=dict)
    intent: RunIntent | None = None
    combat_feedback: list[CombatFeedback] = Field(default_factory=list)
    key_decisions: list[str] = Field(default_factory=list)
    outcome: str | None = None


class WorkingMemory(BaseModel):
    current_goal: str = ""
    combat_floor: int | None = None
    combat_turn: int | None = None
    lost_hp_this_turn: bool = False
    shop_inventory_seen: bool = False


@dataclass(frozen=True)
class MemoryContext:
    run: dict
    working: dict
    assessment: dict | None = None


@dataclass(frozen=True)
class AgentContext:
    id: str
    system: str
    user: str
    estimated_tokens: int
    packages: tuple[str, ...]
    dropped_layers: tuple[str, ...]
    action_evaluations: tuple[dict, ...] = ()


# --- Token estimation and budgets ---


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def estimate_tokens(value) -> int:
    # Model-independent conservative estimate, not a tokenizer/cost measurement.
    text = value if isinstance(value, str) else encode(value)
    return (len(text.encode("utf-8")) + 2) // 3


@dataclass(frozen=True)
class ContextBudget:
    target: int = 4000
    maximum: int = 16000


class ContextOverflow(ValueError):
    pass


# --- Ports and errors ---


class DecisionProvider(Protocol):
    async def choose(self, context, legal_ids: set[str]): ...


class ProviderError(RuntimeError):
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class ModelResponse:
    choice: ModelChoice
    model: str
    input_tokens: int
    output_tokens: int
    reasoning_present: bool
    calculations: tuple[dict[str, str], ...] = ()


class EnvironmentError(RuntimeError):
    pass


class StaleDecision(EnvironmentError):
    pass


class TransitionPending(EnvironmentError):
    pass


class GameEnvironment(Protocol):
    async def observe(self) -> GameState: ...
    async def execute(self, action: Action) -> ActionResult: ...
    async def verify(self, before: GameState, action: Action, after: GameState) -> bool: ...


@runtime_checkable
class CardFactSource(Protocol):
    """Optional environment capability: version handshake plus the static card export."""

    game_version: str

    async def health(self) -> dict: ...
    async def card_facts(self) -> list[CardFact]: ...


class CardCatalog(Protocol):
    generation: int

    def lookup(self, ids: set, version: str) -> list[CardFact]: ...
