"""Policy-backed bot declarations."""

from __future__ import annotations
from typing import Callable
import numpy as np
from ..observation import build_obs
from ...game.controls import ALL_BITS, START
from ...game.players import CharLike
from .base import Bot

Policy = Callable[[np.ndarray], int | np.integer]


class PolicyBot(Bot):
    """Run a policy that returns a native control mask without START."""

    def __init__(
        self,
        character: CharLike = None,
        policy: Policy | None = None,
        name: str = "policy",
        *,
        observation_builder: Callable[[dict, int], np.ndarray] = build_obs,
        costume: int | None = None,
        tag: str | None = None,
        auto_costume: bool = False,
    ) -> None:
        super().__init__(character, costume=costume, tag=tag, auto_costume=auto_costume)
        if policy is None:
            raise ValueError("PolicyBot requires a policy=")
        self._policy, self.name = policy, name
        self._observation_builder = observation_builder

    def reset(self) -> None:
        reset_fn = getattr(self._policy, "reset", None)
        if callable(reset_fn):
            reset_fn()

    def act(self, state: dict, me_id: int) -> int:
        action = self._policy(self._observation_builder(state, me_id))
        if isinstance(action, bool) or not isinstance(action, (int, np.integer)):
            raise TypeError(f"policy must return an integer native controls mask, got {action!r}")
        mask = int(action)
        if mask & ~ALL_BITS:
            raise ValueError(f"policy returned an invalid native controls mask: {mask:#x}")
        if mask & START:
            raise ValueError("policy controls mask must not include START (pause)")
        return mask
