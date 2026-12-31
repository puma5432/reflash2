"""Memory-mapped sharded dataset writer and reader for 50k+ perspective BC training."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
from numpy.lib.format import open_memmap
import torch

from .features import (
    LEGACY_MOVE_FEATURES,
    MOVE_FEATURES,
    ReplayPairs,
    controller_profile,
    fit_motion_vocab,
    motion_ids,
    save_capture,
)

SHARD_SCHEMA_VERSION = 1


def pack_bool_bits(bits: np.ndarray) -> np.ndarray:
    """Bit-pack a ``(T, W)`` boolean array (``W <= 32``) into a ``(T,)`` ``uint32`` vector."""
    arr = np.asarray(bits, dtype=bool)
    if arr.ndim != 2 or not 1 <= arr.shape[1] <= 32:
        raise ValueError(f"Expected 2D bool array with 1..32 columns, got {arr.shape}")
    shifts = np.arange(arr.shape[1], dtype=np.uint32)
    return np.bitwise_or.reduce(arr.astype(np.uint32) << shifts, axis=1)


def unpack_bool_bits(packed: np.ndarray, width: int) -> np.ndarray:
    """Unpack a ``(T,)`` ``uint32`` vector into a ``(T, width)`` boolean array."""
    if not 1 <= width <= 32:
        raise ValueError(f"Expected width in 1..32, got {width}")
    shifts = np.arange(width, dtype=np.uint32)
    return ((np.asarray(packed, dtype=np.uint32)[:, None] >> shifts) & np.uint32(1)).astype(bool)


class ShardReader:
    """Read-only memory-mapped sequence store backed by contiguous ``.npy`` files on disk."""

    def __init__(self, shard_dir: str | Path) -> None:
        self.root = Path(shard_dir)
        meta_path = self.root / "meta.json"
        if not meta_path.is_file():
            raise FileNotFoundError(f"Missing shard metadata: {meta_path}")
        meta = json.loads(meta_path.read_text())
        if meta.get("schema_version") != SHARD_SCHEMA_VERSION:
            raise ValueError(f"Unsupported shard schema version: {meta.get('schema_version')}")

        self.meta = meta
        self.raw_x_dim = int(meta["raw_x_dim"])
        self.has_moves = bool(meta["has_moves"])
        self.bits_width = int(meta["bits_width"])
        self.prev_width = int(meta["prev_width"])
        self.stages: list[str] = list(meta["stages"])
        self.fighters: list[str] = list(meta["fighters"])
        self.opponents: list[str] = list(meta["opponents"])
        self.versions: list[str | None] = list(meta.get("versions") or [None] * len(self.stages))
        self.names: list[str] = list(meta["names"])
        self.replay_hashes: tuple[str, ...] = tuple(meta["replay_hashes"])
        self.holdout_name: str = str(meta["holdout_name"])
        self.holdout_fighter: str = str(meta["holdout_fighter"])
        self.holdout_opponent: str = str(meta["holdout_opponent"])
        self.holdout_version: str | None = meta.get("holdout_version")
        self.motion_vocab: dict[str, int] | None = meta.get("motion_vocab")
        self.fixed_settings_profile: int | None = meta.get("fixed_settings_profile")

        self.offsets = np.load(self.root / "offsets.npy")
        if len(self.offsets) != len(self.stages) + 1:
            raise ValueError("Shard offsets length disagrees with sequence count")
        self.spans = np.column_stack((self.offsets[:-1], self.offsets[1:]))
        self.xs = np.load(self.root / "xs.npy", mmap_mode="r")
        self.ys_packed = np.load(self.root / "ys_packed.npy", mmap_mode="r")
        self.prevs_packed = np.load(self.root / "prevs_packed.npy", mmap_mode="r")
        self.move_ids = (
            np.load(self.root / "move_ids.npy", mmap_mode="r") if self.has_moves else None
        )
        self.move_times = (
            np.load(self.root / "move_times.npy", mmap_mode="r") if self.has_moves else None
        )

    def subset_fighters(self, fighters: tuple[str, ...]) -> "ShardReader":
        if "all" in fighters:
            return self
        allowed = {f.lower() for f in fighters}
        if set(self.fighters) <= allowed:
            return self
        keep = [i for i, f in enumerate(self.fighters) if f in allowed]
        if not keep:
            raise ValueError(f"Shard contains no sequences for fighter(s) {sorted(allowed)}")
        view = object.__new__(ShardReader)
        view.__dict__.update(self.__dict__)
        view.spans = self.spans[keep]
        view.stages = [self.stages[i] for i in keep]
        view.fighters = [self.fighters[i] for i in keep]
        view.opponents = [self.opponents[i] for i in keep]
        view.versions = [self.versions[i] for i in keep]
        view.names = [self.names[i] for i in keep if i < len(self.names)] or list(self.names[: len(keep)])
        return view

    def __len__(self) -> int:
        return len(self.stages)

    def seq_len(self, index: int) -> int:
        return int(self.spans[index, 1] - self.spans[index, 0])

    def slice_window(
        self,
        index: int,
        start: int,
        end: int,
    ) -> tuple[torch.Tensor, torch.Tensor, np.ndarray]:
        base = int(self.spans[index, 0])
        lo = base + int(start)
        hi = base + int(end)
        cx_np = np.asarray(self.xs[lo:hi], dtype=np.float32)
        cx = torch.from_numpy(cx_np)
        if self.has_moves:
            assert self.move_ids is not None and self.move_times is not None
            m_ids = torch.from_numpy(np.asarray(self.move_ids[lo:hi], dtype=np.float32))
            m_times = torch.from_numpy(np.asarray(self.move_times[lo:hi], dtype=np.float32))
            cx = torch.cat((cx, m_ids, m_times), dim=-1)
        cy_bool = torch.from_numpy(unpack_bool_bits(self.ys_packed[lo:hi], self.bits_width))
        cprev = unpack_bool_bits(self.prevs_packed[lo:hi], self.prev_width)
        return cx, cy_bool, cprev

    def load_holdout(self) -> ReplayPairs:
        with np.load(self.root / "holdout.npz", allow_pickle=False) as data:
            hx = torch.from_numpy(data["x"].astype(np.float32, copy=False))
            hy = torch.from_numpy(data["y"].astype(np.float32, copy=False))
            hprev = data["previous"].astype(bool, copy=False)
            hstage = str(data["stage"].item())
        return hx, hy, hprev, hstage


def write_shards(
    shard_dir: str | Path,
    *,
    seq_count: int,
    expected_lengths: list[int],
    loader: Callable[[int], tuple[ReplayPairs, list[str] | None]],
    holdout_loader: Callable[[], tuple[ReplayPairs, list[str] | None]],
    stages: list[str],
    fighters: list[str],
    opponents: list[str],
    versions: list[str | None],
    names: list[str],
    replay_hashes: Iterable[str],
    holdout_name: str,
    holdout_fighter: str,
    holdout_opponent: str,
    holdout_version: str | None,
    embed_moves: bool = False,
    max_motion_vocab: int | None = None,
    fixed_settings: bool = False,
) -> ShardReader:
    """Stream ``seq_count`` sequences into memory-mapped ``.npy`` shards with bounded RAM."""
    out_dir = Path(shard_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"Shard directory already exists and is non-empty: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    if seq_count < 1 or len(expected_lengths) != seq_count:
        raise ValueError("Expected at least one training sequence with matching lengths")

    motion_vocab: dict[str, int] | None = None
    if embed_moves:
        if max_motion_vocab is not None:
            counts: Counter[str] = Counter()
            for idx in range(seq_count):
                pairs, local_motion = loader(idx)
                assert local_motion is not None
                raw_ids = pairs[0][:, -6:-2].to(torch.int64).numpy()
                id_vals, id_cnts = np.unique(raw_ids, return_counts=True)
                for local_id, cnt in zip(id_vals.tolist(), id_cnts.tolist()):
                    if 1 <= local_id <= len(local_motion):
                        label = local_motion[local_id - 1]
                        if label:
                            counts[label] += int(cnt)
            motion_vocab = fit_motion_vocab(counts, max_motion_vocab)
        else:
            motion_vocab = {"": 1}

    offsets = np.cumsum([0, *expected_lengths], dtype=np.int64)
    total_frames = int(offsets[-1])

    first_pairs, first_motion = loader(0)
    raw_x_dim = int(first_pairs[0].shape[1])
    has_moves = raw_x_dim in (len(MOVE_FEATURES), len(LEGACY_MOVE_FEATURES))
    if has_moves != embed_moves:
        raise ValueError("Sequence width and embed_moves disagree when packing shards")
    xs_cols = raw_x_dim - 6 if has_moves else raw_x_dim
    bits_width = int(first_pairs[1].shape[1])
    prev_width = int(first_pairs[2].shape[1])

    np.save(out_dir / "offsets.npy", offsets)
    xs_mm = open_memmap(out_dir / "xs.npy", mode="w+", dtype=np.float16, shape=(total_frames, xs_cols))
    ys_mm = open_memmap(out_dir / "ys_packed.npy", mode="w+", dtype=np.uint32, shape=(total_frames,))
    prev_mm = open_memmap(out_dir / "prevs_packed.npy", mode="w+", dtype=np.uint32, shape=(total_frames,))
    m_ids_mm = (
        open_memmap(out_dir / "move_ids.npy", mode="w+", dtype=np.int32, shape=(total_frames, 4))
        if has_moves
        else None
    )
    m_times_mm = (
        open_memmap(out_dir / "move_times.npy", mode="w+", dtype=np.float16, shape=(total_frames, 2))
        if has_moves
        else None
    )

    profile_counts: Counter[int] = Counter()
    learn_incremental = embed_moves and max_motion_vocab is None

    for idx in range(seq_count):
        pairs, local_motion = (first_pairs, first_motion) if idx == 0 else loader(idx)
        x, y, previous, stage = pairs
        lo, hi = int(offsets[idx]), int(offsets[idx + 1])
        if len(x) != hi - lo:
            raise ValueError(f"Sequence {idx} length {len(x)} != expected {hi - lo}")
        if stage != stages[idx]:
            raise ValueError(f"Sequence {idx} stage {stage} != expected {stages[idx]}")
        if fixed_settings:
            y_f32 = y.float() if y.dtype == torch.bool else y
            profile_counts[controller_profile((x, y_f32, previous, stage))] += len(x)

        if has_moves:
            assert motion_vocab is not None and local_motion is not None
            assert m_ids_mm is not None and m_times_mm is not None
            lookup = np.asarray([0, *motion_ids(local_motion, motion_vocab, learn_incremental)], dtype=np.int32)
            local_ids = x[:, -6:-2].to(torch.int64).numpy()
            xs_mm[lo:hi] = x[:, :-6].numpy().astype(np.float16, copy=False)
            m_ids_mm[lo:hi] = lookup[local_ids]
            m_times_mm[lo:hi] = x[:, -2:].numpy().astype(np.float16, copy=False)
        else:
            xs_mm[lo:hi] = x.numpy().astype(np.float16, copy=False)

        y_np = y.numpy()
        y_bool = y_np if y_np.dtype == np.bool_ else (y_np > 0.5)
        ys_mm[lo:hi] = pack_bool_bits(y_bool)
        prev_mm[lo:hi] = pack_bool_bits(previous)

    xs_mm.flush()
    ys_mm.flush()
    prev_mm.flush()
    if m_ids_mm is not None and m_times_mm is not None:
        m_ids_mm.flush()
        m_times_mm.flush()

    holdout_pairs, holdout_motion = holdout_loader()
    hx, hy, hprev, hstage = holdout_pairs
    if fixed_settings:
        hy_f32 = hy.float() if hy.dtype == torch.bool else hy
        controller_profile((hx, hy_f32, hprev, hstage))
    if has_moves:
        assert motion_vocab is not None and holdout_motion is not None
        hx = hx.clone()
        lookup_t = torch.tensor([0, *motion_ids(holdout_motion, motion_vocab, False)], dtype=hx.dtype)
        hx[:, -6:-2] = lookup_t[hx[:, -6:-2].long()]
    save_capture(out_dir / "holdout.npz", (hx, hy, hprev, hstage))

    fixed_profile = profile_counts.most_common(1)[0][0] if fixed_settings else None
    meta = dict(
        schema_version=SHARD_SCHEMA_VERSION,
        raw_x_dim=raw_x_dim,
        has_moves=has_moves,
        bits_width=bits_width,
        prev_width=prev_width,
        total_frames=total_frames,
        stages=stages,
        fighters=fighters,
        opponents=opponents,
        versions=versions,
        names=names,
        replay_hashes=list(replay_hashes),
        holdout_name=holdout_name,
        holdout_fighter=holdout_fighter,
        holdout_opponent=holdout_opponent,
        holdout_version=holdout_version,
        motion_vocab=motion_vocab,
        fixed_settings_profile=fixed_profile,
    )
    (out_dir / "meta.json").write_text(json.dumps(meta))
    return ShardReader(out_dir)
