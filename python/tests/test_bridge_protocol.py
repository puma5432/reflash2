from __future__ import annotations

import json
import struct
import zlib

import numpy as np
import pytest

from ssf2_rl.protocol.binary import (
    BINARY_CHAR,
    BINARY_CHAR_V2_EXTRA,
    BINARY_PREFIX,
    BINARY_PROJ,
    decode_binary_state,
    decode_episode,
)
from ssf2_rl.protocol.bridge import BridgeError, SSF2Bridge


def test_motion_records_match_across_transports() -> None:
    char = BINARY_CHAR.pack(1, 0, 0, 0, 0, 1, 0, 4, 1, 2, 75, 32, 0, 0)
    record = char + b"\x00\x04jump\x00\x00" + struct.pack(">i", 7)
    payload = BINARY_PREFIX.pack(7, 3, 42, 1, 0, 1, 1) + record
    live, _ = decode_binary_state(1, payload, {})
    raw = struct.pack(">iBBB", 42, 1, 0, 129) + record
    replay = decode_episode(3, 1, zlib.compress(raw), {})
    assert live["chars"] == replay["frames"][0]["chars"]
    fighter = live["chars"][0]
    assert (fighter["animation"], fighter["move"], fighter["frameNum"]) == ("jump", None, 7)
    with pytest.raises(ValueError, match="truncated"):
        decode_binary_state(1, payload[:-1], {})


def test_layout2_combat_and_projectile_records_match_across_transports() -> None:
    char = BINARY_CHAR.pack(1, 0, 0, 0, 0, 1, 0, 4, 1, 1, 75, 32, 0, 0)
    motion = b"\x00\x04idle\x00\x04fair" + struct.pack(">i", 5)
    extra = BINARY_CHAR_V2_EXTRA.pack(6.0, 6, 1 | 4 | 8)
    projs = struct.pack(">B", 2) + BINARY_PROJ.pack(2, 120.0, -40.0, -12.5, 2.0) + BINARY_PROJ.pack(-1, 0.0, 10.0, 0.0, 5.0)
    record = char + motion + extra + projs
    payload = BINARY_PREFIX.pack(9, 4, 15, 0, 0, 1, 2) + record
    live, gen = decode_binary_state(1, payload, {1: "Kirby"})
    assert gen == 4
    ep_raw = struct.pack(">iBBB", 15, 0, 0, 64 | 1) + record
    replay = decode_episode(4, 1, zlib.compress(ep_raw), {1: "Kirby"})
    assert live["chars"] == replay["frames"][0]["chars"]
    assert live["projs"] == replay["frames"][0]["projs"]
    fighter = live["chars"][0]
    assert (fighter["hitLag"], fighter["maxJump"]) == (6.0, 6)
    assert (fighter["invincible"], fighter["intangible"], fighter["atkIASA"], fighter["holdingItem"]) == (1, 0, 1, 1)
    assert live["projs"] == [
        {"owner": 2, "x": 120.0, "y": -40.0, "xs": -12.5, "ys": 2.0},
        {"owner": -1, "x": 0.0, "y": 10.0, "xs": 0.0, "ys": 5.0},
    ]
    with pytest.raises(ValueError, match="truncated"):
        decode_binary_state(1, payload[:-2], {})


def test_binary_step_complete_decodes_minimal_state() -> None:
    flags = 1 | 2 | 4 | 8 | 16
    payload = BINARY_PREFIX.pack(7, 3, 42, 1, 0, 1, 0) + BINARY_CHAR.pack(
        1, 10.5, -20.25, 1.5, -2.5, 1, 37.0, 4, 1, 2, 75.0, flags, 6.0, 0
    )

    event, generation = decode_binary_state(2, payload, {1: "Marth"})
    assert generation == 3
    assert event["type"] == "step_complete"
    assert event["request"] == 7
    state = event["state"]
    assert state["frame"] == 42
    assert state["paused"] == 1
    assert state["ended"] == 0
    char = state["chars"][0]
    assert char["name"] == "Marth"
    assert char["x"] == 10.5
    assert char["shielding"] == 1
    assert char["hitstun"] == 1
    assert char["atkFrame"] == 1
    assert char["hanging"] == 1
    assert char["dead"] == 1
    assert "state" not in char


@pytest.mark.parametrize("state_id", [0, 9, 58])
def test_binary_state_preserves_status_flags_and_action_state(state_id):
    flags = ((state_id + 1) << 5) | 5
    payload = BINARY_PREFIX.pack(7, 3, 42, 1, 0, 1, 0) + BINARY_CHAR.pack(
        1, 0, 0, 0, 0, 1, 0, 4, 1, 2, 75, flags, 0, 0
    )
    event, _ = decode_binary_state(1, payload, {})
    char = event["chars"][0]
    assert char["state"] == state_id
    assert (char["shielding"], char["hitstun"], char["atkFrame"]) == (1, 0, 1)


def test_match_ready_caches_names_metadata_and_generation() -> None:
    bridge = SSF2Bridge(state_transport="json")
    bridge._dispatch({
        "type": "match_ready",
        "request": 2,
        "generation": 9,
        "metadata": {"platforms": [{"x": 0}]},
        "state": {
            "type": "state",
            "schema": 3,
            "frame": 1,
            "paused": 0,
            "ended": 0,
            "chars": [{"id": 2, "name": "Zero Suit Samus"}],
        },
    })

    assert bridge.match_generation == 9
    assert bridge.match_metadata["platforms"] == [{"x": 0}]
    assert bridge._char_names[2] == "Zero Suit Samus"


def test_replay_override_validates_and_correlates(monkeypatch):
    from ssf2_rl.game.controls import START
    bridge = SSF2Bridge()
    messages = []
    monkeypatch.setattr(bridge, "_send", messages.append)
    for player, bits in [(0, 0), (3, 0), (True, 0), (1, START), (2, -1), (2, 1 << 22)]:
        with pytest.raises(BridgeError):
            bridge.replay_branch_step(player, bits)
    request = bridge.replay_branch_step(2, 0)
    assert messages == [dict(type="replay_branch_step", request=request, player=2, bits=0)]


def test_fast_replay_batch_serializes_a_correlated_bounded_request() -> None:
    bridge = SSF2Bridge()
    messages: list[dict] = []
    bridge._send = lambda message: messages.append(message)  # type: ignore[method-assign]

    request = bridge.fast_replay_batch(256)

    assert request == 1
    assert json.loads(json.dumps(messages)) == [
        {"type": "fast_replay_batch", "request": request, "max_frames": 256}
    ]


def test_fast_replay_complete_waits_for_its_matching_request() -> None:
    bridge = SSF2Bridge()
    bridge._events.put({"type": "fast_replay_complete", "request": 2, "advanced": 256, "done": 0})
    bridge._events.put({"type": "fast_replay_complete", "request": 3, "advanced": 12, "done": 1})

    reply = bridge.wait_reply(3, "fast_replay_complete", timeout=0.1)

    assert reply["advanced"] == 12
    assert reply["done"] == 1
    assert bridge.drain_events() == [{"type": "fast_replay_complete", "request": 2, "advanced": 256, "done": 0}]


def test_coalesced_step_preserves_order_and_validates_before_send():
    from unittest.mock import Mock
    bridge = SSF2Bridge()
    sock = Mock()
    bridge._sock = sock
    with pytest.raises(BridgeError):
        bridge.step_with_inputs({1: 32, 2: -1})
    sock.sendall.assert_not_called()
    request = bridge.step_with_inputs({1: np.int64(32), 2: 0})
    sock.sendall.assert_called_once()
    payload = sock.sendall.call_args.args[0]
    assert payload.endswith(b"\n")
    assert list(map(json.loads, payload.splitlines())) == [
        {"type": "input", "player": 1, "bits": 32},
        {"type": "input", "player": 2, "bits": 0},
        {"type": "step_sync", "request": request},
    ]


def test_send_input_accepts_a_numpy_integer_mask() -> None:
    bridge = SSF2Bridge()
    messages: list[dict] = []
    bridge._send = lambda message: messages.append(message)  # type: ignore[method-assign]

    bridge.send_input(1, np.int64(32))

    assert messages == [{"type": "input", "player": 1, "bits": 32}]


@pytest.mark.parametrize("max_frames", [0, -1, 4097, True, 1.5])
def test_fast_replay_batch_rejects_invalid_bounds(max_frames: object) -> None:
    bridge = SSF2Bridge()

    with pytest.raises(BridgeError, match="max_frames"):
        bridge.fast_replay_batch(max_frames)  # type: ignore[arg-type]


@pytest.mark.parametrize("speed,batch_frames", [("invalid", 256), ("fast", 0), ("fast", 4097)])
def test_replay_ssfrec_validates_before_connecting(speed: str, batch_frames: int) -> None:
    from ssf2_rl.env.replay import replay_ssfrec

    with pytest.raises(ValueError):
        replay_ssfrec(None, "not-read.ssfrec", speed=speed, batch_frames=batch_frames)


def test_fast_replay_requires_collection_before_connecting() -> None:
    from ssf2_rl.env.replay import replay_ssfrec

    with pytest.raises(ValueError, match="requires collect=True"):
        replay_ssfrec(None, "not-read.ssfrec", collect=False, speed="fast")
