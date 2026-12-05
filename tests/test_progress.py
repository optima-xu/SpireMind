import json
from pathlib import Path

import pytest

from spiremind.bridge.normalize import normalize
from spiremind.domain.safety import NoProgress, ProgressGuard
from spiremind.domain.state import Action, ActionKind, GameState, PublicFacts, RunState, Scene


def selection(count, decision):
    return GameState(
        scene=Scene.CARD_SELECTION,
        run=RunState(id="real-regression", floor=12),
        revision=count + 1,
        decision_id=decision,
        game_version="v0.111.0",
        scene_facts=PublicFacts.of(
            {
                "kind": "simple_card_select",
                "prompt": "Choose two cards",
                "selected_count": count,
                "min_select": 2,
                "max_select": 2,
                "requires_confirmation": False,
            }
        ),
        legal_actions=tuple(
            Action(id=f"select:{i}", decision_id=decision, kind=ActionKind.SELECT_CARD, card_id=f"ref:{i}")
            for i in range(3)
        ),
    )


def test_multiselect_retains_choice_and_reaches_required_count():
    guard = ProgressGuard()
    state = selection(0, "none")
    # A model that always picks the first offered card used to toggle it forever.
    first = guard.policy_state(state).legal_actions[0]
    after = selection(1, "one")
    guard.confirmed(state, first, after)
    policy = guard.policy_state(after)
    assert first.id not in {a.id for a in policy.legal_actions}
    assert policy.scene_facts.unpack()["known_selected_card_refs"] == [first.card_id]
    second = policy.legal_actions[0]
    assert second.card_id != first.card_id
    guard.confirmed(after, second, selection(2, "two"))
    assert len(guard.selected) == 2
    # Original environment actions stay unchanged, so validation remains authoritative.
    assert len(after.legal_actions) == 3


def test_restart_with_unknown_selection_recovers_from_count_delta():
    guard = ProgressGuard()
    before = selection(1, "one")
    toggled = guard.policy_state(before).legal_actions[0]
    after = selection(0, "none")
    guard.confirmed(before, toggled, after)
    assert not guard.selected
    first = guard.policy_state(after).legal_actions[0]
    guard.confirmed(after, first, before)
    assert first.id not in {a.id for a in guard.policy_state(before).legal_actions}


def test_inconsistent_count_and_selection_exit_clear_inferred_state():
    guard = ProgressGuard()
    before, after = selection(0, "none"), selection(1, "one")
    guard.policy_state(before)
    guard.confirmed(before, before.legal_actions[0], after)
    guard.policy_state(before)
    assert not guard.selected
    guard.confirmed(before, before.legal_actions[0], after)
    guard.policy_state(after.model_copy(update={"scene": Scene.EVENT}))
    assert not guard.selected


def test_repeated_verified_cycles_are_bounded():
    guard = ProgressGuard()
    before = selection(0, "stuck")
    for action in before.legal_actions:
        for _ in range(3):
            guard.confirmed(before, action, before)
    with pytest.raises(NoProgress):
        guard.policy_state(before)


def test_captured_game_multiselect_does_not_toggle_first_card_forever():
    raw = json.loads(
        (Path(__file__).parent / "fixtures/v0.111.0-multiselect.json").read_text(encoding="utf-8")
    )
    guard = ProgressGuard()
    empty = normalize(raw, 1, "v0.111.0")
    first = guard.policy_state(empty).legal_actions[-1]
    raw["context"]["selection"]["selected_count"] = 1
    raw["decision_id"] = "acceptance:selection:one"
    one = normalize(raw, 2, "v0.111.0")
    guard.confirmed(empty, first, one)
    assert first.id not in {a.id for a in guard.policy_state(one).legal_actions}
    assert len(guard.policy_state(one).legal_actions) == 7


def test_cycle_is_detected_even_though_every_observation_gets_a_fresh_decision_id():
    guard = ProgressGuard()
    for observation in range(3):
        before = selection(0, f"public:{observation}")
        after = selection(0, f"public:{observation + 100}")
        for action in before.legal_actions:
            guard.confirmed(before, action, after)
    with pytest.raises(NoProgress):
        guard.policy_state(selection(0, "public:999"))
    # A genuinely different situation is unaffected.
    assert guard.policy_state(selection(1, "public:1000")).legal_actions


def test_reopening_the_shop_inventory_is_filtered_but_leaving_remains_legal():
    def shop(revision: int) -> GameState:
        decision_id = f"shop:{revision}"
        actions = (
            (("open_inventory", ActionKind.OPEN_SHOP), ("proceed", ActionKind.PROCEED))
            if revision % 2 == 0
            else (("close_inventory", ActionKind.CLOSE_SHOP),)
        )
        return GameState(
            scene=Scene.SHOP,
            run=RunState(id="shop-run", floor=5, gold=100),
            decision_id=decision_id,
            revision=revision,
            game_version="v0.111.0",
            legal_actions=tuple(
                Action(id=f"shop:{name}", decision_id=decision_id, kind=kind) for name, kind in actions
            ),
        )

    guard = ProgressGuard()
    for revision in range(6):
        before = shop(revision)
        guard.confirmed(before, guard.policy_state(before).legal_actions[0], shop(revision + 1))

    assert [action.id for action in guard.policy_state(shop(6)).legal_actions] == ["shop:proceed"]


def test_combat_progress_keeps_previously_repeated_actions_available(states):
    state = next(state for state in states if state.scene == Scene.COMBAT)
    assert state.combat is not None
    action = state.legal_actions[0]
    guard = ProgressGuard()
    for _ in range(3):
        guard.confirmed(state, action, state)
    assert action not in guard.policy_state(state).legal_actions

    updates = (
        {"combat": state.combat.model_copy(update={"turn": state.combat.turn + 1})},
        {"combat": state.combat.model_copy(update={"energy": state.combat.energy - 1})},
        {"run": state.run.model_copy(update={"hp": state.run.hp - 1})},
        {"run": state.run.model_copy(update={"gold": state.run.gold + 10})},
    )
    for update in updates:
        assert action in guard.policy_state(state.model_copy(update=update)).legal_actions
