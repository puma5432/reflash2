"""Train one fighter-conditioned policy from two-player Hayven v2 recordings."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import struct
import zlib

import numpy as np
import torch

import behavioral_clone as bc


# VERI uses raw speeds rather than the live bridge's net speeds. Keep only
# properties with the same meaning in both engines.
MASK = [i for i, name in enumerate(bc.FEATURE_NAMES)
        if name.startswith(("me_", "opp_")) and name.split("_", 1)[1]
        not in {"x", "y", "damage", "stocks", "facing"}]
EXTRA_ACTIONS = (1 << 23) | (15 << 25)  # S_ATTACK and four alternate C directions


def decode(path: Path):
    raw = zlib.decompress(path.read_bytes())
    start = 2 + struct.unpack_from(">H", raw)[0]
    meta = json.loads(raw[2:start])
    tag, slots, frames = struct.unpack_from(">4sII", raw, start)
    if (meta["formatVersion"] != 2 or meta["gameplayHz"] != 30 or tag != b"INPT"
            or slots != meta["playerCount"] or slots < len(meta["playerSettings"])
            or frames != meta["frameCount"] or frames < 3):
        raise ValueError(f"{path}: expected 30 Hz Hayven v2 inputs")
    players = [p for p in meta["playerSettings"] if p["exist"] and p["character"]]
    if len(players) != 2 or players != meta["playerSettings"][:2]:
        raise ValueError(f"{path}: expected active slots P1 and P2")
    offset = start + 12
    inputs = np.frombuffer(raw, ">u4", frames * slots, offset).reshape(frames, slots)
    if inputs[:, 2:].any():
        raise ValueError(f"{path}: unexpected inputs outside P1 and P2")
    offset += inputs.nbytes
    checkpoint, count, verification, rows = struct.unpack_from(">4sI4sI", raw, offset)
    if (checkpoint, count, verification) != (b"CHKP", 0, b"VERI"):
        raise ValueError(f"{path}: expected empty checkpoint block followed by VERI")
    offset += 16
    if len(raw) - offset != rows * 76:
        raise ValueError(f"{path}: invalid two-fighter verification block length")
    records = np.frombuffer(raw, dtype=[("tick", ">u4"), ("size", ">u4"),
                                        ("count", ">f4"), ("fighters", ">f4", (2, 8))],
                            offset=offset)
    # Rollback can write the same tick repeatedly. Hayven's index keeps the last.
    ticks, reverse = np.unique(records["tick"][::-1], return_index=True)
    if (not np.all(records["size"] == 17) or not np.all(records["count"] == 2)
            or len(ticks) != frames or not np.array_equal(ticks, np.arange(1, frames + 1))):
        raise ValueError(f"{path}: missing or malformed fighter samples")
    states = records["fighters"][::-1][reverse].astype(np.float32)
    ids = states[..., 5]
    if (not np.isfinite(states).all() or not np.isin(states[..., 6], [0, 1]).all()
            or not ((ids >= 0) & (ids < bc.STATE_COUNT) & (ids == np.floor(ids))).all()
            or (inputs >> 29).any()):
        raise ValueError(f"{path}: invalid state or unsupported input bits")
    return players, meta["matchSettings"]["stage"], inputs[:, :2], states


def observations(states: np.ndarray, slot: int) -> torch.Tensor:
    x = np.zeros((len(states), len(bc.STATE_FEATURES)), dtype=np.float32)
    me, opp = states[:, slot], states[:, 1 - slot]
    for prefix, fighter in (("me", me), ("opp", opp)):
        for field, col, scale in (("x", 0, 400), ("y", 1, 400), ("damage", 4, 300), ("stocks", 7, 5)):
            x[:, bc.FEATURE_NAMES.index(f"{prefix}_{field}")] = np.clip(fighter[:, col] / scale, -1, 1)
        x[:, bc.FEATURE_NAMES.index(prefix + "_facing")] = fighter[:, 6] * 2 - 1
        x[:, bc.STATE_FEATURES.index(prefix + "_state")] = fighter[:, 5]
    dx, dy = (opp[:, :2] - me[:, :2]).T
    for field, values in (("rel_dx", dx), ("rel_dy", dy), ("rel_dist", np.hypot(dx, dy))):
        x[:, bc.FEATURE_NAMES.index(field)] = np.clip(values / 400, -1, 1)
    x[:, bc.FEATURE_NAMES.index("facing_align")] = np.where((dx >= 0) == me[:, 6], 1, -1)
    return torch.from_numpy(x)


def examples(players, stage, inputs, states):
    for slot, player in enumerate(players):
        if not player["human"] or player["character"] in ("peach", "random"):
            continue
        masks = inputs[:, slot].astype(np.int64)
        valid = (masks & EXTRA_ACTIONS) == 0
        labels = bc.encode_inputs(masks)
        # Countdown and rollback gaps can zero out the player's setting bits.
        profile = np.unique(masks & int(bc.SETTING_BITS.sum()))
        if np.count_nonzero(profile) > 1:
            raise ValueError("Controller settings changed during the match")
        labels[:, ~bc.GAMEPLAY_COLUMNS] = (profile.max() & bc.SETTING_BITS) != 0
        # VERI tick f is sampled before character update f. INPT row 0 is
        # padding; the terminal VERI row has no corresponding next action.
        usable = valid[1:] & valid[:-1]
        edges = np.flatnonzero(np.diff(np.r_[False, usable, False]))
        x = observations(states[:-1], slot)
        for start, end in edges.reshape(-1, 2):
            y = torch.from_numpy(labels[start + 1:end + 1]).float()
            yield slot, (x[start:end], y, labels[start:end], stage)


def train(directory: Path, holdout: Path, output: Path, epochs: int, device: str) -> None:
    best = output.with_name(f"{output.stem}.best{output.suffix}")
    if output.exists() or best.exists() or epochs < 1:
        raise ValueError("Supply new output paths and a positive epoch count")
    paths = sorted(directory.rglob("*.ssfrec"))
    if holdout.resolve() not in {p.resolve() for p in paths}:
        raise ValueError("Choose a holdout replay inside the Hayven directory")
    data, names, fighters, opponents = [], [], [], []
    seen = set()
    validation = None
    counts: Counter[str] = Counter()
    for path in paths:
        players, stage, inputs, states = decode(path)
        digest = sha256(inputs.tobytes()).digest()
        if digest in seen:
            raise ValueError(f"Duplicate input stream: {path}")
        seen.add(digest)
        samples = list(examples(players, stage, inputs, states))
        if path.resolve() == holdout.resolve():
            if len(samples) != 1:
                raise ValueError("Use a Peach matchup with one uninterrupted demonstration for validation")
            slot, pairs = samples[0]
            validation = (pairs, (players[slot]["character"], players[1 - slot]["character"]))
            continue
        for slot, pairs in samples:
            fighter = players[slot]["character"]
            fighters.append(fighter)
            opponents.append(players[1 - slot]["character"])
            data.append(pairs)
            names.append(f"{path.name}#P{slot + 1}")
            counts[fighter] += len(pairs[0])
    if not data or validation is None or validation[1][0] not in counts:
        raise ValueError("Need training examples including the validation fighter")
    print(f"{len(paths)-1} training matches, {len(set(names))} sides, {len(counts)} fighters; "
          f"{sum(counts.values())} training pairs, {len(validation[0][0])} validation pairs", flush=True)
    torch.manual_seed(0)
    torch.set_num_threads(1)
    bc.train_gru(data, validation[0], names, holdout.name, output, epochs,
                 fighters=fighters, opponents=opponents, validation_match=validation[1],
                 observation_mask=MASK, fixed_settings=True, stateful=True, tx_like=True,
                 hidden_size=256, layers=3, lstm_head=True, save_best=True,
                 device=bc.training_device(device))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("holdout", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--device", choices=["auto", "cpu", "mps", "cuda"], default="cpu")
    args = parser.parse_args()
    train(args.directory, args.holdout, args.output, args.epochs, args.device)
