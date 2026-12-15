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
