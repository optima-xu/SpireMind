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


async def test_campfire_smith_goal_and_boss_plan_persist_across_card_selection() -> None:
    from spiremind.agent.tracker import RunTracker
    from spiremind.domain.decision import StrategyUpdate
    from spiremind.domain.state import CombatState

    tracker = RunTracker()
    rest = GameState(
        scene=Scene.REST,
        run=RunState(id="r1", act=1, floor=6, hp=60, max_hp=80, boss="Guardian"),
        legal_actions=(Action(id="rest:smith", decision_id="d1", kind=ActionKind.UPGRADE_CARD),),
        revision=1,
        decision_id="d1",
        game_version="v0.111.0",
    )
    select = GameState(
        scene=Scene.CARD_SELECTION,
        run=RunState(id="r1", act=1, floor=6, hp=60, max_hp=80, boss="Guardian"),
        legal_actions=(
            Action(id="sel:0", decision_id="d2", kind=ActionKind.SELECT_CARD, card_id="CARD.INFLAME"),
        ),
        revision=2,
        decision_id="d2",
        game_version="v0.111.0",
    )
    tracker.update(rest, rest.legal_actions[0], select, StrategyUpdate(current_goal="Upgrade Inflame"))
    ctx = await tracker.context_for(select, "run")
    assert ctx.working["current_goal"] == "Upgrade Inflame"

    after = select.model_copy(update={"scene": Scene.MAP, "decision_id": "d3", "revision": 3})
    audit = tracker.update(
        select, select.legal_actions[0], after, StrategyUpdate(boss_plan="Scale with upgraded Inflame")
    )
    assert audit is not None and audit["applied"] == {"boss_plan": "Scale with upgraded Inflame"}

    combat_select = select.model_copy(update={"combat": CombatState()})
    rejected = tracker.update(
        combat_select,
        combat_select.legal_actions[0],
        after,
        StrategyUpdate(boss_plan="Mutate from mid-combat picker"),
        producer="run",
    )
    assert rejected is not None and "boss_plan" in rejected["rejected"]


def test_scene_relevance_matches_unnormalized_action_card_ids_and_combat_picker_choices() -> None:
    from spiremind.domain.state import Choice, CombatState

    library = StrategyLibrary()
    pkg = next(p for p in library.packages if p.id == "silent_discard")
    picker = GameState(
        scene=Scene.CARD_SELECTION,
        run=RunState(id="r", character="silent"),
        combat=CombatState(hand=()),
        choices=(Choice(id="0", label="Tools", card=Card(id="tools_of_the_trade", ref="c0")),),
        revision=1,
        decision_id="d",
        game_version="v0.111.0",
    )
    assert library._scene_relevance(picker, pkg) == 1.0

    upgrade = GameState(
        scene=Scene.CARD_SELECTION,
        run=RunState(id="r", character="ironclad"),
        legal_actions=(
            Action(id="sel:0", decision_id="d", kind=ActionKind.SELECT_CARD, card_id="CARD.DEMON_FORM"),
        ),
        revision=1,
        decision_id="d",
        game_version="v0.111.0",
    )
    strength_pkg = next(p for p in library.packages if p.id == "ironclad_strength")
    assert library._scene_relevance(upgrade, strength_pkg) == 1.0
