"""Binary RLB3 state and EPI0 episode decoding for the SSF2 bridge."""

from __future__ import annotations
import struct
import zlib

BINARY_MAGIC = b"RLB3"
EPISODE_MAGIC = b"EPI0"
BINARY_HEADER = struct.Struct(">4sBBHI")
EPISODE_HEADER = struct.Struct(">4siiI")
BINARY_PREFIX = struct.Struct(">iiiBBBB")
BINARY_CHAR = struct.Struct(">iffffBfhBhfHfi")
MAX_BINARY_PAYLOAD = 1024 * 1024
MAX_EPISODE_PAYLOAD = 64 * 1024 * 1024


def _character(record: tuple, names: dict[int, str]) -> dict:
    player_id, x, y, nxs, nys, facing, damage, stocks, ground, jump_count, shield_power, flags, atk_exec, controls = record
    return {"id": player_id,
            **({"state": (flags >> 5) - 1} if flags >> 5 else {}),
            "name": names.get(player_id, f"P{player_id}"),
            "x": x, "y": y, "nxs": nxs, "nys": nys,
            "facing": facing, "damage": damage,
            "stocks": stocks, "ground": ground,
            "jumpCount": jump_count, "shieldPower": shield_power,
            "shielding": 1 if flags & 1 else 0,
            "hitstun": 1 if flags & 2 else 0,
            "atkFrame": 1 if flags & 4 else 0,
            "atkExec": atk_exec,
            "hanging": 1 if flags & 8 else 0,
            "dead": 1 if flags & 16 else 0,
            "controls": controls}


def _read_character(raw: bytes, offset: int, names: dict[int, str], extended: bool) -> tuple[dict, int]:
    if offset + BINARY_CHAR.size > len(raw):
        raise ValueError("truncated character record")
    char = _character(BINARY_CHAR.unpack_from(raw, offset), names)
    offset += BINARY_CHAR.size
    if extended:
        for key in ("animation", "move"):
            if offset + 2 > len(raw):
                raise ValueError("truncated motion label length")
            size, = struct.unpack_from(">H", raw, offset)
            offset += 2
            if offset + size > len(raw):
                raise ValueError("truncated motion label")
            char[key] = raw[offset:offset + size].decode("utf-8") or None
            offset += size
        if offset + 4 > len(raw):
            raise ValueError("truncated animation frame")
        char["frameNum"], = struct.unpack_from(">i", raw, offset)
        offset += 4
    return char, offset


def decode_binary_state(kind: int, payload: bytes, char_names: dict[int, str]) -> tuple[dict, int]:
    if len(payload) < BINARY_PREFIX.size:
        raise ValueError("truncated binary state prefix")
    request, generation, frame, paused, ended, char_count, layout = BINARY_PREFIX.unpack_from(payload)
    if layout not in (0, 1):
        raise ValueError(f"unsupported character layout {layout}")
    characters, offset = [], BINARY_PREFIX.size
    for _ in range(char_count):
        char, offset = _read_character(payload, offset, char_names, bool(layout))
        characters.append(char)
    if offset != len(payload):
        raise ValueError("unexpected trailing binary state data")
    state = {"type": "state", "schema": 3, "frame": frame, "paused": paused, "ended": ended, "chars": characters}
    if kind == 1:
        return state, generation
    if kind == 2:
        return {"type": "step_complete", "request": request, "state": state}, generation
    raise ValueError(f"unknown binary state kind {kind}")


def decode_episode(generation: int, frame_count: int, payload: bytes, char_names: dict[int, str]) -> dict:
    try:
        raw = zlib.decompress(payload)
    except zlib.error as exc:
        raise ValueError(f"episode decompression failed: {exc}") from exc
    frames, offset = [], 0
    for _ in range(frame_count):
        if offset + 7 > len(raw):
            raise ValueError("truncated episode frame header")
        frame, paused, ended, char_count = struct.unpack_from(">iBBB", raw, offset)
        offset += 7
        characters = []
        for _ in range(char_count & 127):
            char, offset = _read_character(raw, offset, char_names, bool(char_count & 128))
            characters.append(char)
        frames.append({"frame": frame, "paused": paused, "ended": ended, "chars": characters})
    if offset != len(raw):
        raise ValueError("unexpected trailing episode data")
    return {"type": "episode", "generation": generation, "frames": frames}
