#!/usr/bin/env python3
"""Capture SSF2 replays in disk-bounded chunks and upload .npz archives to a Modal Volume.

Designed for machines with limited local disk space:
  1. Optionally uploads any existing local `.npz` captures first (and clears them once confirmed).
  2. Scans the replay directories once for eligible 1v1 `.ssfrec` files whose captures have not
     yet been uploaded (tracked in a small local JSON state file).
  3. Runs `behavioral_clone.py train --capture-only --replay-list ...` in chunks of `--chunk-size`
     replay files, archives the newly captured `.npz` files into a `.tar`, uploads that `.tar`
     to `modal volume put <volume> <tar> /cache_chunks/<name>.tar`, records the uploaded keys in
     the state file, and deletes the local chunk `.npz` files before moving to the next chunk.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "python"))

from ssf2_rl import SSFRec, has_payload
from ssf2_rl.bc import CACHE_VERSION, LEDGES, PLATFORMS, fighter_matches, valid_saved_stream

DEFAULT_REPLAY_DIRS = [
    Path("/Users/cachemiss/Documents/SSF Recs"),
    Path("/Users/cachemiss/Documents/SSF2Replays"),
    REPO_ROOT / "notebooks" / "data" / "tournaments",
    Path(
        "/Users/cachemiss/Library/Containers/com.franke.Whisky/Bottles/"
        "ECB4262C-5B80-4362-AE0B-5B0642C2AFCE/drive_c/users/crossover/Desktop"
    ),
]
DEFAULT_HOLDOUT = Path(
    "/Users/cachemiss/Documents/SSF Recs/"
    "2026-01-22 9.46 PM - VersusOnline - donthousan (Lloyd) vs grimmjee (Marth).ssfrec"
)
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "ssf2-bc"
DEFAULT_STATE_FILE = DEFAULT_CACHE_DIR / "modal_uploaded.json"
CACHE_SUBDIR = f"v{CACHE_VERSION}-states-moves-unclipped"


def _modal_bin() -> str:
    venv_modal = REPO_ROOT / ".venv" / "bin" / "modal"
    if venv_modal.is_file():
        return str(venv_modal)
    found = shutil.which("modal")
    if found:
        return found
    raise FileNotFoundError("Could not find 'modal' CLI in .venv/bin or PATH")


def _python_bin() -> str:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.is_file() else sys.executable


def _load_state(path: Path) -> dict[str, object]:
    if path.is_file():
        data = json.loads(path.read_text())
        return {
            "uploaded_npz": set(data.get("uploaded_npz", [])),
            "next_chunk_id": int(data.get("next_chunk_id", 1)),
            "chunks": list(data.get("chunks", [])),
        }
    return {"uploaded_npz": set(), "next_chunk_id": 1, "chunks": []}


def _save_state(path: Path, state: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "uploaded_npz": sorted(state["uploaded_npz"]),
        "next_chunk_id": int(state["next_chunk_id"]),
        "chunks": list(state["chunks"]),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    tmp.replace(path)


def _cache_key(digest: str, replay: SSFRec, slot: int, fighter: str) -> str:
    marth_humans = sum(
        1
        for p in getattr(replay, "player_settings", ())
        if p.exist and p.human and p.character == "marth"
    )
    per_slot_key = fighter != "marth" or marth_humans > 1
    return f"{digest}-p{slot + 1}.npz" if per_slot_key else f"{digest}.npz"


def _upload_npz_batch(
    npz_files: list[Path],
    *,
    cache_dir: Path,
    volume: str,
    remote_dir: str,
    chunk_name: str,
    state: dict[str, object],
    state_file: Path,
    keep_local: bool,
) -> int:
    if not npz_files:
        return 0
    with TemporaryDirectory(prefix="ssf2-modal-chunk-") as tmp_dir:
        tar_path = Path(tmp_dir) / f"{chunk_name}.tar"
        # .npz files are already compressed, so store uncompressed for speed.
        with tarfile.open(tar_path, "w") as tf:
            for npz in npz_files:
                tf.add(npz, arcname=str(npz.relative_to(cache_dir)))
        size_mb = tar_path.stat().st_size / (1024 * 1024)
        remote_path = f"{remote_dir.rstrip('/')}/{tar_path.name}"
        print(
            f"Uploading {len(npz_files):,} .npz files ({size_mb:.1f} MB) -> {volume}:{remote_path}",
            flush=True,
        )
        subprocess.run(
            [_modal_bin(), "volume", "put", "--force", volume, str(tar_path), remote_path],
            check=True,
        )

    uploaded_set: set[str] = state["uploaded_npz"]  # type: ignore[assignment]
    uploaded_set.update(p.name for p in npz_files)
    chunks_list: list[dict[str, object]] = state["chunks"]  # type: ignore[assignment]
    chunks_list.append({"name": f"{chunk_name}.tar", "files": len(npz_files)})
    state["next_chunk_id"] = int(state["next_chunk_id"]) + 1
    _save_state(state_file, state)

    if not keep_local:
        for npz in npz_files:
            npz.unlink(missing_ok=True)
        print(f"Cleared {len(npz_files):,} local .npz files after upload.", flush=True)
    return len(npz_files)


def _scan_pending_replays(
    replay_dirs: list[Path],
    holdout: Path,
    *,
    fighters: tuple[str, ...],
    uploaded_npz: set[str],
    cache_subdir: Path,
) -> tuple[list[Path], int]:
    holdout_digest = sha256(holdout.read_bytes()).hexdigest()
    seen: set[str] = {holdout_digest}
    pending_files: list[Path] = []
    pending_perspectives = 0
    already_done = 0

    for root in replay_dirs:
        if not root.exists():
            print(f"Warning: replay directory not found, skipping: {root}", flush=True)
            continue
        candidates = [root] if root.is_file() else sorted(root.rglob("*.ssfrec"))
        for candidate in candidates:
            if not candidate.is_file() or candidate.name.startswith("._") or "__MACOSX" in candidate.parts:
                continue
            digest = sha256(candidate.read_bytes()).hexdigest()
            if digest in seen:
                continue
            try:
                replay = SSFRec.from_path(candidate)
                matches = fighter_matches(replay, candidate, fighters)
            except (OSError, ValueError):
                continue
            stage = replay.match_settings.stage
            if stage is None or stage not in LEDGES or stage not in PLATFORMS:
                continue
            if not all(valid_saved_stream(replay, slot, fixed_settings=True) for slot, _, _ in matches):
                continue
            ver = getattr(replay, "version", None)
            if isinstance(ver, str) and not has_payload(ver):
                continue
            seen.add(digest)
            keys = [_cache_key(digest, replay, slot, fighter) for slot, fighter, _ in matches]
            if all(k in uploaded_npz for k in keys):
                already_done += len(keys)
                continue
            pending_files.append(candidate)
            pending_perspectives += sum(1 for k in keys if k not in uploaded_npz and not (cache_subdir / k).is_file())

    print(
        f"Scan complete: {len(pending_files):,} replay files pending "
        f"(~{pending_perspectives:,} uncached perspectives; {already_done:,} already uploaded).",
        flush=True,
    )
    return pending_files, pending_perspectives


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--volume", default="ssf2-data", help="Modal volume name (default: ssf2-data)")
    parser.add_argument("--remote-dir", default="/cache_chunks", help="Remote directory on volume for chunk .tar files")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--holdout", type=Path, default=DEFAULT_HOLDOUT)
    parser.add_argument(
        "--replay-dir",
        type=Path,
        action="append",
        dest="replay_dirs",
        help="Replay directory to scan (repeatable; defaults to all 4 local replay folders)",
    )
    parser.add_argument("--fighter", default="all", help="Fighter filter (default: all)")
    parser.add_argument("--holdout-fighter", default="marth", help="Target fighter in the holdout replay")
    parser.add_argument("--chunk-size", type=int, default=2500, help="Replay files per capture/upload batch (default: 2500)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel AIR capture workers (1-4)")
    parser.add_argument("--recycle-every", type=int, default=150, help="Restart each AIR worker after N replays")
    parser.add_argument("--max-chunks", type=int, default=0, help="Stop after N chunks (0 = all remaining)")
    parser.add_argument(
        "--upload-existing-only",
        action="store_true",
        help="Only upload existing local .npz files in cache-dir and exit (great for a quick Modal smoke test)",
    )
    parser.add_argument(
        "--keep-local",
        action="store_true",
        help="Do not delete local .npz files after uploading (uses more local disk space)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and print chunk plan without capturing or uploading")
    args = parser.parse_args(argv)

    replay_dirs = args.replay_dirs or DEFAULT_REPLAY_DIRS
    cache_subdir = args.cache_dir / CACHE_SUBDIR
    cache_subdir.mkdir(parents=True, exist_ok=True)
    state = _load_state(args.state_file)
    uploaded_npz: set[str] = state["uploaded_npz"]  # type: ignore[assignment]

    # Step 1: Flush any already-captured local .npz files that haven't been uploaded yet.
    existing_npz = sorted(p for p in cache_subdir.glob("*.npz") if p.name not in uploaded_npz)
    if existing_npz:
        print(f"Found {len(existing_npz):,} local .npz files not yet uploaded.", flush=True)
        if not args.dry_run:
            chunk_name = f"chunk_{int(state['next_chunk_id']):03d}_existing"
            _upload_npz_batch(
                existing_npz,
                cache_dir=args.cache_dir,
                volume=args.volume,
                remote_dir=args.remote_dir,
                chunk_name=chunk_name,
                state=state,
                state_file=args.state_file,
                keep_local=args.keep_local,
            )
    elif args.upload_existing_only:
        print("No un-uploaded local .npz files found.", flush=True)

    if args.upload_existing_only:
        return

    # Step 2: Scan remaining eligible replays and capture+upload in chunks.
    fighters = tuple(part.strip().lower() for part in args.fighter.split(",") if part.strip()) or ("all",)
    pending_files, _ = _scan_pending_replays(
        replay_dirs,
        args.holdout,
        fighters=fighters,
        uploaded_npz=uploaded_npz,
        cache_subdir=cache_subdir,
    )
    if not pending_files:
        print("All eligible replays are already captured and uploaded!", flush=True)
        return

    total_chunks = (len(pending_files) + args.chunk_size - 1) // args.chunk_size
    if args.dry_run:
        print(
            f"Dry run: would process {len(pending_files):,} files in {total_chunks} chunks "
            f"of up to {args.chunk_size} files each.",
            flush=True,
        )
        return

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "python")
    env["PYTHONUNBUFFERED"] = "1"
    bc_script = str(REPO_ROOT / "tools" / "rl" / "scripts" / "behavioral_clone.py")

    chunks_done = 0
    for start in range(0, len(pending_files), args.chunk_size):
        if args.max_chunks > 0 and chunks_done >= args.max_chunks:
            print(f"Reached --max-chunks {args.max_chunks}; stopping cleanly.", flush=True)
            break
        batch = pending_files[start : start + args.chunk_size]
        chunk_idx = int(state["next_chunk_id"])
        print(
            f"\n=== Chunk {chunk_idx:03d} ({chunks_done + 1}/{total_chunks}): "
            f"{len(batch):,} replay files ===",
            flush=True,
        )
        with TemporaryDirectory(prefix="ssf2-replaylist-") as tmp_dir:
            list_path = Path(tmp_dir) / "replays.txt"
            list_path.write_text("\n".join(str(p) for p in batch) + "\n")
            cmd = [
                _python_bin(),
                bc_script,
                "train",
                str(args.holdout),
                str(Path(tmp_dir) / "unused.pt"),
                "--replay-list",
                str(list_path),
                "--capture-only",
                "--cache-dir",
                str(args.cache_dir),
                "--capture-workers",
                str(args.workers),
                "--recycle-every",
                str(args.recycle_every),
                "--fighter",
                args.fighter,
                "--holdout-fighter",
                args.holdout_fighter,
                "--embed-moves",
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
            subprocess.run(cmd, check=True, env=env)

        new_npz = sorted(p for p in cache_subdir.glob("*.npz") if p.name not in uploaded_npz)
        if new_npz:
            _upload_npz_batch(
                new_npz,
                cache_dir=args.cache_dir,
                volume=args.volume,
                remote_dir=args.remote_dir,
                chunk_name=f"chunk_{chunk_idx:03d}",
                state=state,
                state_file=args.state_file,
                keep_local=args.keep_local,
            )
        chunks_done += 1

    print("\nDone! Next step on Modal:", flush=True)
    print("  .venv/bin/modal run tools/rl/scripts/modal_bc.py::pack_shards", flush=True)


if __name__ == "__main__":
    main()
