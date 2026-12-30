"""Decoding support for native SSF2 ``.ssfrec`` replay files."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import numpy as np

HAYVEN_GAME_VERSION = "hayven-1.6"


def _rle_encode_stream(values: np.ndarray) -> list[int]:
    if len(values) == 0:
        return []
    changes = np.flatnonzero(values[1:] != values[:-1]) + 1
    starts = np.r_[0, changes]
    lengths = np.diff(np.r_[starts, len(values)])
    encoded: list[int] = []
    for mask, run_len in zip(values[starts].tolist(), lengths.tolist()):
        encoded.append(int(mask))
        encoded.append(int(run_len))
    return encoded


def _decode_hayven_v2(meta: dict, tail: memoryview, path: Path) -> dict:
    players = meta.get("playerSettings")
    frames = meta.get("frameCount")
    slots = meta.get("playerCount")
    if (
        not isinstance(players, list)
        or not isinstance(frames, int)
        or not isinstance(slots, int)
        or frames < 2
        or slots < len(players)
    ):
        raise ValueError(f"{path}: invalid Hayven v2 header")
    if len(tail) < 12:
        raise ValueError(f"{path}: missing Hayven INPT section")
    tag, sec_slots, sec_frames = struct.unpack_from(">4sII", tail, 0)
    if tag != b"INPT" or sec_slots != slots or sec_frames != frames:
        raise ValueError(f"{path}: malformed Hayven INPT header")
    expected_bytes = 12 + frames * slots * 4
    if len(tail) < expected_bytes:
        raise ValueError(f"{path}: truncated Hayven INPT section")
    raw_inputs = np.frombuffer(tail, dtype=">u4", count=frames * slots, offset=12).reshape(frames, slots)
    # INPT row 0 is pre-match padding; rows 1..frames-1 are simulation ticks 1..frames-1.
    aligned = raw_inputs[1:]
    controls_data = [_rle_encode_stream(aligned[:, idx].astype(np.int64)) for idx in range(len(players))]
    payload = dict(meta)
    payload["engineVersion"] = meta.get("version", "1.4.0.1")
    payload["version"] = HAYVEN_GAME_VERSION
    payload["frameCount"] = frames - 1
    payload["compatibleVersions"] = list(meta.get("compatibleVersions") or [])
    payload["optimized"] = True
    payload["controlsData"] = controls_data
    payload["ssfrecPath"] = str(path.resolve())
    return payload


def load_hayven_veri(path: str | Path) -> dict[int, np.ndarray]:
    """Load the per-tick ``VERI`` fighter verification table from a Hayven v2 ``.ssfrec``.

    Returns a mapping ``{veri_tick: float32_array_of_shape_(fighter_count, 8)}``
    keeping the last record written for each tick (matching ``ReplayFile.pushVeri``).
    Columns are ``(x, y, xs, ys, damage, state, facing, stocks)``.
    """
    file_path = Path(path)
    if not file_path.is_file():
        return {}
    decompressed = zlib.decompress(file_path.read_bytes())
    if len(decompressed) < 2:
        return {}
    string_length = struct.unpack(">H", decompressed[:2])[0]
    meta = json.loads(decompressed[2 : 2 + string_length].decode("utf-8"))
    if meta.get("formatVersion") != 2:
        return {}
    view = memoryview(decompressed)[2 + string_length :]
    pos = 0
    out: dict[int, np.ndarray] = {}
    while pos + 8 <= len(view):
        tag = bytes(view[pos : pos + 4])
        pos += 4
        if tag == b"INPT":
            if pos + 8 > len(view):
                break
            slots, frames = struct.unpack_from(">II", view, pos)
            pos += 8 + slots * frames * 4
        elif tag == b"CHKP":
            (count,) = struct.unpack_from(">I", view, pos)
            pos += 4
            for _ in range(count):
                if pos + 8 > len(view):
                    break
                _, length = struct.unpack_from(">II", view, pos)
                pos += 8 + length * 8
        elif tag == b"VERI":
            (rows,) = struct.unpack_from(">I", view, pos)
            pos += 4
            for _ in range(rows):
                if pos + 8 > len(view):
                    break
                v_frame, v_len = struct.unpack_from(">II", view, pos)
                pos += 8
                if pos + v_len * 4 > len(view):
                    break
                vals = np.frombuffer(view, dtype=">f4", count=v_len, offset=pos).astype(np.float32)
                pos += v_len * 4
                if v_len >= 1:
                    n_fighters = int(vals[0])
                    if 1 + n_fighters * 8 == v_len:
                        out[int(v_frame)] = vals[1:].reshape(n_fighters, 8)
            break
        else:
            break
    return out


def verify_hayven_episode(
    episode,
    path: str | Path,
    *,
    min_state_agreement: float = 0.98,
    min_stock_agreement: float = 0.995,
) -> None:
    """Verify a captured Hayven v2 episode against its embedded ``VERI`` table."""
    veri = load_hayven_veri(path)
    if not veri:
        return
    state_matches = 0
    stock_matches = 0
    checked = 0
    for row in episode.frames:
        expected = veri.get(int(row["frame"]) + 1)
        if expected is None:
            continue
        chars = sorted(row["chars"], key=lambda c: c["id"])
        if len(chars) != len(expected):
            raise ValueError(
                f"{Path(path).name}: captured {len(chars)} fighters at frame {row['frame']}, "
                f"VERI expected {len(expected)}"
            )
        for idx, ch in enumerate(chars):
            state_matches += int(int(ch["state"]) == int(expected[idx, 5]))
            stock_matches += int(int(ch["stocks"]) == int(expected[idx, 7]))
            checked += 1
    if checked == 0:
        raise ValueError(f"{Path(path).name}: no overlapping VERI ticks to verify")
    state_rate = state_matches / checked
    stock_rate = stock_matches / checked
    if stock_rate < min_stock_agreement or state_rate < min_state_agreement:
        raise ValueError(
            f"{Path(path).name}: Hayven VERI desync "
            f"(state={state_rate:.2%}, stocks={stock_rate:.2%})"
        )


def load_ssfrec(path: str | Path) -> dict:
    """Load an AS3 ``ByteArray.writeUTF()`` JSON or Hayven v2 replay payload."""
    path = Path(path)
    try:
        decompressed = zlib.decompress(path.read_bytes())
    except (OSError, zlib.error) as exc:
        raise ValueError(f"failed to decompress {path}: {exc}") from exc
    if len(decompressed) < 2:
        raise ValueError("invalid .ssfrec file: too short")
    string_length = struct.unpack(">H", decompressed[:2])[0]
    if len(decompressed) < 2 + string_length:
        raise ValueError("invalid .ssfrec file: truncated JSON")
    try:
        payload = json.loads(decompressed[2 : 2 + string_length].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid .ssfrec JSON: {exc}") from exc
    if isinstance(payload, dict) and payload.get("formatVersion") == 2 and "controlsData" not in payload:
        return _decode_hayven_v2(payload, memoryview(decompressed)[2 + string_length :], path)
    return payload
