from __future__ import annotations

import numpy as np
import pytest

from ssf2_rl.env.gym_env import SSF2Env
from ssf2_rl.game.controls import ATTACK, LEFT
from ssf2_rl.game.players import Human
from ssf2_rl.policy.bots.base import Agent


def test_multibinary_action_sets_the_matching_control_bits() -> None:
    action = np.zeros(22, dtype=np.int8)
    action[5] = 1
    action[9] = 1

    assert SSF2Env._action_mask(action) == ATTACK | LEFT


def test_resolve_masks_uses_multibinary_agent_action() -> None:
    env = SSF2Env(auto_launch=False)
    action = np.zeros(22, dtype=np.int8)
    action[5] = 1

    assert env._resolve_masks({}, action) == {1: ATTACK}


def test_resolve_masks_rejects_overriding_a_human_slot() -> None:
    env = SSF2Env(players={1: Agent(), 2: Human()}, auto_launch=False)

    with pytest.raises(ValueError, match="game-controlled"):
        env._resolve_masks({}, {2: np.zeros(22, dtype=np.int8)})


@pytest.mark.parametrize("action", [
    np.ones(21, dtype=np.int8),
    np.zeros(22, dtype=np.float32),
    np.array([2] + [0] * 21, dtype=np.int8),
])
def test_multibinary_action_rejects_invalid_vectors(action: np.ndarray) -> None:
    with pytest.raises(ValueError, match="action"):
        SSF2Env._action_mask(action)