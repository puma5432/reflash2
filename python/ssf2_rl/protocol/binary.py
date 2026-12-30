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
BINARY_CHAR_V2_EXTRA = struct.Struct(">fBB")
BINARY_PROJ = struct.Struct(">bffff")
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


def _read_character(raw: bytes, offset: int, names: dict[int, str], layout: int) -> tuple[dict, int]:
    if offset + BINARY_CHAR.size > len(raw):
        raise ValueError("truncated character record")
    char = _character(BINARY_CHAR.unpack_from(raw, offset), names)
    offset += BINARY_CHAR.size
    if layout >= 1:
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
    if layout >= 2:
        if offset + BINARY_CHAR_V2_EXTRA.size > len(raw):
            raise ValueError("truncated v2 character combat fields")
        hit_lag, max_jump, extra_flags = BINARY_CHAR_V2_EXTRA.unpack_from(raw, offset)
        offset += BINARY_CHAR_V2_EXTRA.size
        char["hitLag"] = hit_lag
        char["maxJump"] = max_jump
        char["invincible"] = 1 if extra_flags & 1 else 0
        char["intangible"] = 1 if extra_flags & 2 else 0
        char["atkIASA"] = 1 if extra_flags & 4 else 0
        char["holdingItem"] = 1 if extra_flags & 8 else 0
    return char, offset


def _read_projectiles(raw: bytes, offset: int) -> tuple[list[dict], int]:
    if offset + 1 > len(raw):
        raise ValueError("truncated projectile count")
    count = raw[offset]
    offset += 1
    need = count * BINARY_PROJ.size
    if offset + need > len(raw):
        raise ValueError("truncated projectile records")
    projs = []
    for _ in range(count):
        owner, x, y, xs, ys = BINARY_PROJ.unpack_from(raw, offset)
        offset += BINARY_PROJ.size
        projs.append({"owner": owner, "x": x, "y": y, "xs": xs, "ys": ys})
    return projs, offset


def decode_binary_state(kind: int, payload: bytes, char_names: dict[int, str]) -> tuple[dict, int]:
    if len(payload) < BINARY_PREFIX.size:
        raise ValueError("truncated binary state prefix")
    request, generation, frame, paused, ended, char_count, layout = BINARY_PREFIX.unpack_from(payload)
    if layout not in (0, 1, 2):
        raise ValueError(f"unsupported character layout {layout}")
    characters, offset = [], BINARY_PREFIX.size
    for _ in range(char_count):
        char, offset = _read_character(payload, offset, char_names, layout)
        characters.append(char)
    projs = None
    if layout >= 2:
        projs, offset = _read_projectiles(payload, offset)
    if offset != len(payload):
        raise ValueError("unexpected trailing binary state data")
    state = {"type": "state", "schema": 3, "frame": frame, "paused": paused, "ended": ended, "chars": characters}
    if projs is not None:
        state["projs"] = projs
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
        frame, paused, ended, char_header = struct.unpack_from(">iBBB", raw, offset)
        offset += 7
        mode = char_header >> 6
        if mode == 0:
            layout = 0
        elif mode == 2:
            layout = 1
        elif mode == 1:
            layout = 2
        else:
            raise ValueError(f"unsupported episode frame layout {mode}")
        characters = []
        for _ in range(char_header & 0x3F):
            char, offset = _read_character(raw, offset, char_names, layout)
            characters.append(char)
        entry: dict = {"frame": frame, "paused": paused, "ended": ended, "chars": characters}
        if layout >= 2:
            entry["projs"], offset = _read_projectiles(raw, offset)
        frames.append(entry)
    if offset != len(raw):
        raise ValueError("unexpected trailing episode data")
    return {"type": "episode", "generation": generation, "frames": frames}
