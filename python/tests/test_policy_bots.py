import numpy as np
import pytest

from ssf2_rl import ALL_BITS, ATTACK, DASH, LEFT, NOOP, RIGHT, START, FollowBot, PolicyBot, SSF2Env


@pytest.mark.parametrize("mask", [NOOP, 1, np.int32(RIGHT | DASH | ATTACK)])
def test_policy_mask_passes_through_env(mask):
    env = SSF2Env(players={1: PolicyBot(policy=lambda obs: mask)}, auto_launch=False)
    assert env._resolve_masks({"chars": []}) == {1: int(mask)}


@pytest.mark.parametrize("value", ["right", 1.0, True])
def test_policy_rejects_non_integer_masks(value):
    with pytest.raises(TypeError, match="integer native controls mask"):
        PolicyBot(policy=lambda obs: value).act({"chars": []}, 1)


@pytest.mark.parametrize("mask", [START | RIGHT, -1, ALL_BITS + 1])
def test_policy_rejects_pause_and_out_of_range_bits(mask):
    with pytest.raises(ValueError, match="pause|invalid native controls mask"):
        PolicyBot(policy=lambda obs: mask).act({"chars": []}, 1)


@pytest.mark.parametrize(("opponent_x", "mask"), [(-40, LEFT), (0, NOOP), (40, RIGHT)])
def test_follow_bot_uses_native_direction_bits(opponent_x, mask):
    state = {"chars": [{"id": 1, "x": 0}, {"id": 2, "x": opponent_x}]}
    assert FollowBot().act(state, 1) == mask


def test_player_costumes_tags_and_ditto_collision_avoidance():
    from ssf2_rl import CPU, Human, build_match_config

    # Plain default config omits costumes/names keys for backward compatibility.
    plain = build_match_config({1: Human("marth"), 2: CPU("fox", 7)}, stage="battlefield", lives=4)
    assert "costumes" not in plain and "names" not in plain

    # Ditto with default costumes (-1 on both) auto-assigns alt costume 0 to P2.
    ditto = build_match_config({1: Human("marth", tag="YOU"), 2: PolicyBot("marth", policy=lambda _: 0, tag="BC003")})
    assert ditto["costumes"] == [-1, 0]
    assert ditto["names"] == ["YOU", "BC003"]

    # Two bots with colliding auto_costume=2 disambiguate cleanly; explicit costume is preserved.
    b1 = PolicyBot("marth", policy=lambda _: 0, costume=2, tag="BC003", auto_costume=True)
    b2 = PolicyBot("marth", policy=lambda _: 0, costume=2, tag="BC003B", auto_costume=True)
    b_mirror = build_match_config({1: b1, 2: b2}, stage="battlefield")
    assert b_mirror["costumes"][0] == 2
    assert b_mirror["costumes"][1] != 2

    e1 = Human("marth", costume=3)
    e2 = Human("marth", costume=3)
    explicit = build_match_config({1: e1, 2: e2}, stage="battlefield")
    assert explicit["costumes"] == [3, 3]

