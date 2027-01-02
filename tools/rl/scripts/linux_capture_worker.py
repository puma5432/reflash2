#!/usr/bin/env python3
"""Single-worker subprocess for headless SSF2 replay capture (used by Modal parallel capture)."""

from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import perf_counter

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[3] if len(_HERE.parents) > 3 else Path("/app")
if (REPO_ROOT / "python" / "ssf2_rl").is_dir():
    sys.path.insert(0, str(REPO_ROOT / "python"))
if (REPO_ROOT / "tools" / "rl" / "scripts").is_dir():
    sys.path.insert(0, str(REPO_ROOT / "tools" / "rl" / "scripts"))
if Path("/app").is_dir():
    sys.path.insert(0, "/app/python")
    sys.path.insert(0, "/app")

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("LP_NUM_THREADS", "1")

import torch

torch.set_num_threads(1)

from ssf2_rl import BridgeError, LaunchError, SSF2Env, SSFRec, launch_worker
from ssf2_rl.bc import LEDGES, PLATFORMS, valid_saved_stream
from ssf2_rl.game.launcher import port_open

import behavioral_clone as bc_cli


def run_worker(
    replay_paths: list[Path],
    *,
    cache_dir: Path,
    port: int,
    game_version: str,
    fighters: tuple[str, ...],
    recycle_every: int,
) -> dict[str, object]:
    specs_by_digest: dict[str, list[bc_cli._CaptureSpec]] = {}
    for path in replay_paths:
        if not path.is_file():
            continue
        digest = sha256(path.read_bytes()).hexdigest()
        if digest in specs_by_digest:
            continue
        try:
            replay = SSFRec.from_path(path)
            matches = bc_cli._match_replay(replay, path, fighters)
        except (OSError, ValueError):
            continue
        stage = replay.match_settings.stage
        if stage is None or stage not in LEDGES or stage not in PLATFORMS:
            continue
        if not all(valid_saved_stream(replay, slot, fixed_settings=True) for slot, _, _ in matches):
            continue
        group: list[bc_cli._CaptureSpec] = []
        for slot, fighter, opponent in matches:
            target, hit = bc_cli._cache_paths(
                cache_dir,
                digest,
                replay,
                slot,
                fighter,
                embed_states=True,
                embed_moves=True,
                unclipped=True,
            )
            if hit is None:
                group.append(
                    bc_cli._CaptureSpec(
                        path=path,
                        digest=digest,
                        replay=replay,
                        slot=slot,
                        fighter=fighter,
                        opponent=opponent,
                        target=target,
                        hit=None,
                        from_dir=True,
                    )
                )
        if group:
            specs_by_digest[digest] = group

    items = list(specs_by_digest.items())
    if not items:
        return {"captured_files": 0, "captured_perspectives": 0, "skipped_digests": []}

    worker_ctx = None
    env: SSF2Env | None = None
    runs_since_restart = 0
    is_linux = sys.platform.startswith("linux")
    wine_prefix = f"/tmp/wine_{port}"
    if is_linux:
        os.environ["SSF2_WINEPREFIX"] = wine_prefix

    def _start() -> None:
        nonlocal worker_ctx, env, runs_since_restart
        _stop()
        worker_ctx = launch_worker(port, game_version=game_version, visible=False, timeout=90.0)
        worker_ctx.__enter__()
        env = SSF2Env(port=port, auto_launch=False, step_timeout=30, game_version=game_version)
        runs_since_restart = 0

    def _stop() -> None:
        nonlocal worker_ctx, env
        if env is not None:
            try:
                env.close()
            except Exception:
                pass
            env = None
        if worker_ctx is not None:
            try:
                worker_ctx.__exit__(None, None, None)
            except Exception:
                pass
            worker_ctx = None
        if is_linux and shutil.which("wineserver"):
            subprocess.run(
                ["wineserver", "-k"],
                env={**os.environ, "WINEPREFIX": wine_prefix},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    captured_files = 0
    captured_perspectives = 0
    skipped_digests: list[str] = []
    t0 = perf_counter()

    try:
        _start()
        for idx, (digest, group) in enumerate(items, 1):
            if recycle_every > 0 and runs_since_restart >= recycle_every:
                _start()
            elif env is None or not port_open("127.0.0.1", port):
                _start()

            success = False
            for attempt in range(2):
                try:
                    assert env is not None
                    bc_cli._capture_file_group(
                        env,
                        group,
                        embed_states=True,
                        embed_moves=True,
                        unclipped=True,
                        fighters=fighters,
                    )
                    runs_since_restart += 1
                    captured_files += 1
                    captured_perspectives += len(group)
                    success = True
                    break
                except BridgeError as exc:
                    if attempt == 0:
                        _start()
                        continue
                    print(f"[port {port}] Skipping {group[0].path.name} after BridgeError: {exc}", flush=True)
                    skipped_digests.append(digest)
                    _start()
                except (ValueError, LaunchError) as exc:
                    print(f"[port {port}] Skipping {group[0].path.name}: {exc}", flush=True)
                    skipped_digests.append(digest)
                    runs_since_restart += 1
                    if isinstance(exc, LaunchError):
                        _start()
                    break

            if idx % 25 == 0 or idx == len(items):
                elapsed = perf_counter() - t0
                rate = idx / max(elapsed, 1e-6)
                rem = (len(items) - idx) / max(rate, 1e-6)
                print(
                    f"[port {port} | {game_version}] {idx}/{len(items)} files "
                    f"({captured_perspectives} npz, {len(skipped_digests)} skipped, "
                    f"{elapsed:.0f}s elapsed, ~{rem:.0f}s left)",
                    flush=True,
                )
    finally:
        _stop()

    return {
        "captured_files": captured_files,
        "captured_perspectives": captured_perspectives,
        "skipped_digests": skipped_digests,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-list", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--game-version", required=True)
    parser.add_argument("--fighter", default="all")
    parser.add_argument("--recycle-every", type=int, default=120)
    parser.add_argument("--result-json", type=Path, required=True)
    args = parser.parse_args(argv)

    paths = [
        Path(line.strip())
        for line in args.replay_list.read_text().splitlines()
        if line.strip()
    ]
    fighters = tuple(part.strip().lower() for part in args.fighter.split(",") if part.strip()) or ("all",)
    summary = run_worker(
        paths,
        cache_dir=args.cache_dir,
        port=args.port,
        game_version=args.game_version,
        fighters=fighters,
        recycle_every=args.recycle_every,
    )
    args.result_json.write_text(json.dumps(summary) + "\n")


if __name__ == "__main__":
    main()
