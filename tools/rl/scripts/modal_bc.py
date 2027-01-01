#!/usr/bin/env python3
"""Modal AI workflow for packing SSF2 BC shards, universal pretraining, and fine-tuning.

Typical end-to-end flow:
  1. Upload local .ssfrec archive + holdout + captured .npz chunks to `ssf2-data`
     (see `tools/rl/scripts/capture_to_modal.py`).
  2. Pack memory-mapped shards once on CPU:
       .venv/bin/modal run tools/rl/scripts/modal_bc.py::pack_shards
  3. Pretrain the universal multi-character model on GPU:
       .venv/bin/modal run --detach tools/rl/scripts/modal_bc.py::pretrain
  4. Fine-tune on a single character (e.g. Marth):
       .venv/bin/modal run --detach tools/rl/scripts/modal_bc.py::finetune --fighter marth
  5. Download the finished checkpoint locally:
       .venv/bin/modal volume get ssf2-checkpoints /marth-ft-v1/marth-ft.best.pt models/bc/
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import modal

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[3] if len(_HERE.parents) > 3 else Path("/app")
APP_NAME = "ssf2-bc"

app = modal.App(APP_NAME)

data_vol = modal.Volume.from_name("ssf2-data", create_if_missing=True)
ckpt_vol = modal.Volume.from_name("ssf2-checkpoints", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("torch>=2.3", "numpy>=1.26")
    .pip_install("gymnasium>=0.29")
)
if modal.is_local():
    image = image.add_local_dir(
        str(REPO_ROOT / "python" / "ssf2_rl"), remote_path="/app/python/ssf2_rl"
    ).add_local_file(
        str(REPO_ROOT / "tools" / "rl" / "scripts" / "behavioral_clone.py"),
        remote_path="/app/behavioral_clone.py",
    )

COMMON_MODEL_FLAGS = [
    "--embed-moves",
    "--max-motion-vocab",
    "1024",
    "--embed-dim",
    "32",
    "--geometry",
    "--platforms",
    "--mirror",
    "--mixed-opponents",
    "--match-context",
    "--version-context",
    "--fixed-settings",
    "--stateful",
    "--tx-like",
    "--autoregressive",
    "--lstm-head",
]


def _run_bc(args: list[str]) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = "/app/python"
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [sys.executable, "/app/behavioral_clone.py", *args]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, env=env)


def _extract_tar(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:*") as tf:
        tf.extractall(dest)


@app.function(
    image=image,
    cpu=4,
    memory=16384,
    ephemeral_disk=524288,
    timeout=3600,
    volumes={"/data": data_vol},
)
def pack_shards(
    fighter: str = "all",
    holdout_fighter: str = "marth",
    shard_subdir: str = "shards",
    max_motion_vocab: int = 1024,
    replays_archive: str = "/data/replays.tar.gz",
    holdout_file: str = "/data/holdout.ssfrec",
    cache_chunks_dir: str = "/data/cache_chunks",
    loose_cache_dir: str = "/data/cache",
) -> None:
    """Extract .ssfrec + .npz chunk archives to local /tmp and pack mmap shards onto /data."""
    data_vol.reload()

    replays_dir = Path("/tmp/replays")
    cache_dir = Path("/tmp/cache")
    replays_path = Path(replays_archive)
    if replays_path.is_file():
        print(f"Extracting {replays_path} -> {replays_dir}...", flush=True)
        _extract_tar(replays_path, replays_dir)
    elif Path("/data/replays").is_dir():
        replays_dir = Path("/data/replays")
    else:
        raise FileNotFoundError(f"Neither {replays_path} nor /data/replays exists on ssf2-data")

    chunk_root = Path(cache_chunks_dir)
    chunk_files = sorted(p for p in chunk_root.glob("*.tar*") if p.is_file()) if chunk_root.is_dir() else []
    if chunk_files:
        for idx, chunk in enumerate(chunk_files, 1):
            print(f"[{idx}/{len(chunk_files)}] Extracting {chunk.name} -> {cache_dir}...", flush=True)
            _extract_tar(chunk, cache_dir)
    elif Path(loose_cache_dir).is_dir():
        cache_dir = Path(loose_cache_dir)
    else:
        raise FileNotFoundError(
            f"No chunk archives in {chunk_root} and no loose cache in {loose_cache_dir}"
        )

    out_shards = Path("/data") / shard_subdir
    out_shards.mkdir(parents=True, exist_ok=True)
    holdout_path = Path(holdout_file)
    if not holdout_path.is_file():
        raise FileNotFoundError(f"Holdout replay missing: {holdout_path}")

    cmd = [
        "train",
        str(replays_dir),
        str(holdout_path),
        "/tmp/unused.pt",
        "--capture-only",
        "--cache-only",
        "--cache-dir",
        str(cache_dir),
        "--shard-dir",
        str(out_shards),
        "--fighter",
        fighter,
        "--holdout-fighter",
        holdout_fighter,
        *COMMON_MODEL_FLAGS,
    ]
    if max_motion_vocab != 1024:
        idx = cmd.index("--max-motion-vocab")
        cmd[idx + 1] = str(max_motion_vocab)

    _run_bc(cmd)
    data_vol.commit()
    print(f"Committed shards to ssf2-data:/{shard_subdir}", flush=True)


def _log_gpu() -> None:
    import torch

    if torch.cuda.is_available():
        props = torch.cuda.get_device_properties(0)
        print(
            f"Allocated GPU: {props.name} ({props.total_memory / (1024 ** 3):.1f} GiB VRAM)",
            flush=True,
        )


@app.function(
    image=image,
    gpu=["L4", "A10", "T4"],
    cpu=4,
    memory=16384,
    timeout=43200,
    volumes={"/data": data_vol, "/checkpoints": ckpt_vol},
)
def pretrain(
    run_name: str = "universal-v1",
    shard_subdir: str = "shards",
    fighter: str = "all",
    epochs: int = 20,
    batch_size: int = 256,
    lr: float = 4.5e-4,
    hidden_size: int = 384,
    layers: int = 3,
    eval_every: int = 1,
    threads: int = 2,
    resume: bool = False,
) -> None:
    """Train a universal (or specified) recurrent policy from mmap shards."""
    _log_gpu()
    data_vol.reload()
    ckpt_vol.reload()

    shard_dir = Path("/data") / shard_subdir
    if not (shard_dir / "meta.json").is_file():
        raise FileNotFoundError(f"Shards not found at {shard_dir}/meta.json; run pack_shards first")

    run_dir = Path("/checkpoints") / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    out_pt = run_dir / f"{run_name}.pt"
    latest_pt = run_dir / f"{run_name}.latest.pt"

    cmd = [
        "train",
        str(out_pt),
        "--shard-dir",
        str(shard_dir),
        "--fighter",
        fighter,
        "--gru-epochs",
        str(epochs),
        "--batch-size",
        str(batch_size),
        "--lr",
        str(lr),
        "--hidden-size",
        str(hidden_size),
        "--layers",
        str(layers),
        "--amp",
        "--device",
        "cuda",
        "--threads",
        str(threads),
        "--eval-every",
        str(eval_every),
        "--save-best",
        "--save-latest",
        *COMMON_MODEL_FLAGS,
    ]
    if resume and latest_pt.is_file():
        cmd.extend(["--resume", str(latest_pt)])

    try:
        _run_bc(cmd)
    finally:
        ckpt_vol.commit()
    print(f"Saved checkpoints under ssf2-checkpoints:/{run_name}/", flush=True)


@app.function(
    image=image,
    gpu=["L4", "A10", "T4"],
    cpu=4,
    memory=16384,
    timeout=21600,
    volumes={"/data": data_vol, "/checkpoints": ckpt_vol},
)
def finetune(
    fighter: str = "marth",
    init_from: str = "/checkpoints/universal-v1/universal-v1.best.pt",
    run_name: str = "",
    shard_subdir: str = "shards",
    epochs: int = 12,
    batch_size: int = 128,
    lr: float = 1.5e-4,
    hidden_size: int = 384,
    layers: int = 3,
    eval_every: int = 1,
    threads: int = 2,
    resume: bool = False,
) -> None:
    """Fine-tune a pretrained universal checkpoint on a single character."""
    _log_gpu()
    data_vol.reload()
    ckpt_vol.reload()

    shard_dir = Path("/data") / shard_subdir
    if not (shard_dir / "meta.json").is_file():
        raise FileNotFoundError(f"Shards not found at {shard_dir}/meta.json; run pack_shards first")

    init_path = Path(init_from)
    if not resume and not init_path.is_file():
        raise FileNotFoundError(f"Pretrained checkpoint not found: {init_path}")

    resolved_run = run_name or f"{fighter}-ft-v1"
    run_dir = Path("/checkpoints") / resolved_run
    run_dir.mkdir(parents=True, exist_ok=True)
    out_pt = run_dir / f"{resolved_run}.pt"
    latest_pt = run_dir / f"{resolved_run}.latest.pt"

    cmd = [
        "train",
        str(out_pt),
        "--shard-dir",
        str(shard_dir),
        "--fighter",
        fighter,
        "--gru-epochs",
        str(epochs),
        "--batch-size",
        str(batch_size),
        "--lr",
        str(lr),
        "--hidden-size",
        str(hidden_size),
        "--layers",
        str(layers),
        "--amp",
        "--device",
        "cuda",
        "--threads",
        str(threads),
        "--eval-every",
        str(eval_every),
        "--save-best",
        "--save-latest",
        *COMMON_MODEL_FLAGS,
    ]
    if resume and latest_pt.is_file():
        cmd.extend(["--resume", str(latest_pt)])
    else:
        cmd.extend(["--init-from", str(init_path)])

    try:
        _run_bc(cmd)
    finally:
        ckpt_vol.commit()
    print(f"Saved fine-tuned checkpoints under ssf2-checkpoints:/{resolved_run}/", flush=True)
