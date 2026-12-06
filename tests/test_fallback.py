from spiremind.agent.policies import conservative_choice
from spiremind.domain.decision import MemoryContext
from spiremind.domain.state import (
    Action,
    ActionKind,
    Card,
    CombatState,
    Enemy,
    GameState,
    Intent,
    PublicFacts,
    RunState,
    Scene,
)

MEMORY = MemoryContext(run={}, working={})


def state(scene: Scene, actions: list[Action]) -> GameState:
    return GameState(
        scene=scene,
        run=RunState(id="run", hp=80, max_hp=80),
        legal_actions=tuple(actions),
        revision=1,
        decision_id="decision",
        game_version="test",
    )


def action(action_id: str, kind: ActionKind, label: str = "", description: str = "") -> Action:
    return Action(
        id=action_id,
        decision_id="decision",
        kind=kind,
        label=label,
        description=description,
    )


def test_outage_claims_reward_before_proceeding() -> None:
    current = state(
        Scene.CARD_REWARD,
        [
            action("reward:claim:0", ActionKind.OTHER, "Claim Gold"),
            action("reward:claim:1", ActionKind.OTHER, "Claim Card"),
            action("reward:proceed", ActionKind.PROCEED, "Skip remaining rewards"),
        ],
    )

    assert conservative_choice(current, MEMORY).action.id == "reward:claim:0"


def test_outage_stops_escalating_max_hp_event_cost() -> None:
    current = state(
        Scene.EVENT,
        [
            action(
                "event:option:0",
                ActionKind.CHOOSE_EVENT_OPTION,
                "继续解读",
                "失去12点最大生命。随机升级一张牌。",
            ),
            action(
                "event:option:1",
                ActionKind.CHOOSE_EVENT_OPTION,
                "离开",
                "停止阅读并离开。",
            ),
        ],
    )

    assert conservative_choice(current, MEMORY).action.id == "event:option:1"


def test_outage_leaves_shop_instead_of_forcing_a_purchase() -> None:
    current = state(
        Scene.SHOP,
        [
            action("shop:buy_card:0", ActionKind.BUY_ITEM, "Buy card"),
            action("shop:remove_card", ActionKind.REMOVE_CARD, "Remove a card"),
            action("shop:close_inventory", ActionKind.OTHER, "Close shop inventory"),
        ],
    )

    assert conservative_choice(current, MEMORY).action.id == "shop:close_inventory"


def test_outage_combat_uses_visible_survival_action_before_generic_scoring() -> None:
    block = Card(
        id="defend",
        ref="card:defend:0",
        cost=1,
        text="Gain 8 Block.",
        values=PublicFacts.of({"Block": 8}),
    )
    current = GameState(
        scene=Scene.COMBAT,
        run=RunState(id="run", hp=5, max_hp=80),
        combat=CombatState(
            energy=1,
            hand=(block,),
            enemies=(
                Enemy(
                    id="enemy",
                    ref="enemy:0",
                    hp=20,
                    intents=(Intent(type="Attack", damage=7, hits=1),),
                ),
            ),
        ),
        legal_actions=(
            Action(
                id="combat:play:defend",
                decision_id="decision",
                kind=ActionKind.PLAY_CARD,
                card_id=block.ref,
            ),
            Action(
                id="combat:end_turn",
                decision_id="decision",
                kind=ActionKind.END_TURN,
                risk_tags=("incoming_damage", "lethal"),
            ),
        ),
        revision=1,
        decision_id="decision",
        game_version="v0.111.0",
    )

    decision = conservative_choice(current, MEMORY)

    assert decision.action.id == "combat:play:defend"
    assert decision.policy_rule == "fallback_avoid_visible_lethal_with_block"


def test_low_hp_fallback_ignores_a_dead_enemy_intent() -> None:
    end = action("combat:end_turn", ActionKind.END_TURN)
    potion = action("combat:use_potion:0", ActionKind.USE_POTION)
    current = state(Scene.COMBAT, [end, potion])
    enemy = Enemy(id="enemy", ref="enemy:0", hp=0, alive=False, intents=(Intent(type="Attack", damage=60),))
    current = current.model_copy(
        update={"run": current.run.model_copy(update={"hp": 10}), "combat": CombatState(enemies=(enemy,))}
    )

    assert conservative_choice(current, MEMORY).action == end


def test_fallback_avoids_pointless_bloodletting_and_prefers_multihit_damage() -> None:
    from spiremind.agent.mechanics.planner import assess

    bloodletting = Card(
        id="bloodletting",
        ref="c:blood",
        type="skill",
        cost=0,
        text="Lose 3 HP. Gain 2 Energy.",
        values=PublicFacts.of({"HpLoss": 3, "Energy": 2}),
    )
    enemy = Enemy(id="slime", ref="e0", hp=20, max_hp=20, intents=(Intent(type="Buff"),))
    blood_state = GameState(
        scene=Scene.COMBAT,
        run=RunState(id="run", hp=50, max_hp=80),
        combat=CombatState(energy=1, hand=(bloodletting,), enemies=(enemy,)),
        legal_actions=(
            Action(id="play:blood", decision_id="d", kind=ActionKind.PLAY_CARD, card_id="c:blood"),
            Action(id="end", decision_id="d", kind=ActionKind.END_TURN),
        ),
        revision=1,
        decision_id="d",
        game_version="v0.111.0",
    )
    mem = MemoryContext(run={}, working={}, assessment=assess(blood_state))
    assert conservative_choice(blood_state, mem).action.id == "end"

    twin = Card(
        id="twin_strike",
        ref="c:twin",
        type="attack",
        cost=1,
        text="Deal 5 damage twice.",
        values=PublicFacts.of({"Damage": 5, "Repeat": 2}),
    )
    strike = Card(
        id="strike_ironclad",
        ref="c:strike",
        type="attack",
        cost=1,
        text="Deal 6 damage.",
        values=PublicFacts.of({"Damage": 6}),
    )
    hit_state = blood_state.model_copy(
        update={
            "combat": CombatState(energy=1, hand=(twin, strike), enemies=(enemy,)),
            "legal_actions": (
                Action(
                    id="play:strike",
                    decision_id="d",
                    kind=ActionKind.PLAY_CARD,
                    card_id="c:strike",
                    target_id="e0",
                ),
                Action(
                    id="play:twin",
                    decision_id="d",
                    kind=ActionKind.PLAY_CARD,
                    card_id="c:twin",
                    target_id="e0",
                ),
                Action(id="end", decision_id="d", kind=ActionKind.END_TURN),
            ),
        }
    )
    hit_mem = MemoryContext(run={}, working={}, assessment=assess(hit_state))
    assert conservative_choice(hit_state, hit_mem).action.id == "play:twin"
    assert conservative_choice(hit_state, None, combat_guards=False).action.id in {"play:strike", "play:twin"}
