"""Width of the Gym action vector in native control-bit order."""

from ..game.controls import ALL_BITS


ACTION_DIM = ALL_BITS.bit_length()
