from spiremind.agent.deck import DeckAnalyzer
from spiremind.agent.policies import RunStrategy
from spiremind.domain.decision import MemoryContext
from spiremind.domain.state import Action, ActionKind, Card, GameState, PublicFacts, RunState, Scene
from spiremind.knowledge.loader import StrategyLibrary

MEMORY = MemoryContext(run={}, working={})


def test_shop_task_makes_no_purchase_a_first_class_option() -> None:
    current = GameState(
        scene=Scene.SHOP,
        run=RunState(id="run", hp=80, max_hp=80, gold=300),
        revision=1,
        decision_id="decision",
        game_version="test",
    )
    strategy = RunStrategy(None, None, None)

    task = strategy.task_for(current, MEMORY)

    assert "Shopping is optional" in task
    assert "leave with no purchase" in task
    assert "affordability or synergy alone does not justify spending" in task


async def test_unopened_card_reward_is_inspected_before_skip() -> None:
    current = GameState(
        scene=Scene.CARD_REWARD,
        run=RunState(id="run", hp=70, max_hp=80),
        legal_actions=(
            Action(
                id="reward:claim:0",
                decision_id="decision",
                kind=ActionKind.OPEN_CARD_REWARD,
                label="View card reward choices",
            ),
            Action(
                id="reward:proceed",
                decision_id="decision",
                kind=ActionKind.PROCEED,
                label="Skip remaining rewards and proceed",
            ),
        ),
        revision=1,
        decision_id="decision",
        game_version="test",
    )

    decision = await RunStrategy(None, None, None).decide(current, MEMORY)

    assert decision.action.id == "reward:claim:0"
    assert decision.policy_rule == "inspect_card_reward_before_skip"
    assert decision.confidence == 1


def test_card_reward_task_distinguishes_inspection_from_selection() -> None:
    current = GameState(
        scene=Scene.CARD_REWARD,
        run=RunState(id="run"),
        revision=1,
        decision_id="decision",
        game_version="test",
    )

    task = RunStrategy(None, None, None).task_for(current, MEMORY)

    assert "only reveals the offered cards" in task
    assert "compare every card with skipping" in task


def test_deck_analyzer_recognizes_power_and_explicit_energy_roles() -> None:
    power = Card(
        id="cruelty",
        type="power",
        text="Vulnerable enemies take 50% additional damage.",
        values=PublicFacts.of({"CrueltyPower": 50}),
    )
    energy = Card(
        id="bloodletting",
        type="skill",
        text="Lose 3 HP. Gain 2 Energy.",
        values=PublicFacts.of({"HpLoss": 3, "Energy": 2}),
    )
    filler = Card(id="strike_ironclad", type="attack", count=8)
    state = GameState(
        scene=Scene.CARD_REWARD,
        run=RunState(character="ironclad", hp=80, max_hp=80, deck=(power, energy, filler)),
        revision=1,
        decision_id="d",
        game_version="v0.111.0",
    )

    analysis = DeckAnalyzer(StrategyLibrary()).analyze(state)

    assert analysis["needs"]["scaling"] == 0
    assert analysis["needs"]["energy"] == 0
    assert {"scaling", "energy"} <= set(analysis["strengths"])


def test_bash_and_void_do_not_fill_scaling_or_energy_needs() -> None:
    deck = (
        Card(id="bash", type="attack", values=PublicFacts.of({"Damage": 8, "VulnerablePower": 2})),
        Card(id="void", type="status", values=PublicFacts.of({"Energy": 1})),
    )
    state = GameState(
        scene=Scene.CARD_REWARD,
        run=RunState(character="ironclad", hp=80, max_hp=80, deck=deck),
        revision=1,
        decision_id="d",
        game_version="v0.111.0",
    )

    analysis = DeckAnalyzer(StrategyLibrary()).analyze(state)
    assert analysis["needs"]["scaling"] == 1
    assert analysis["needs"]["energy"] == 1
    assert analysis["elite_readiness"] == 0.25
