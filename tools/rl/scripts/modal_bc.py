#!/usr/bin/env python3
"""Modal AI workflow for parallel SSF2 replay capture, shard packing, pretraining, and fine-tuning.

Typical end-to-end flow:
  1. Capture all remaining .ssfrec replays in parallel on Modal Linux CPUs (~30 mins):
       .venv/bin/modal run --detach tools/rl/scripts/modal_bc.py::capture_replays
  2. Pack memory-mapped shards once on CPU:
       .venv/bin/modal run tools/rl/scripts/modal_bc.py::pack_shards
  3. Pretrain the universal multi-character model on GPU:
       .venv/bin/modal run --detach tools/rl/scripts/modal_bc.py::pretrain
  4. Fine-tune on a single character (e.g. Marth):
       .venv/bin/modal run --detach tools/rl/scripts/modal_bc.py::finetune --fighter marth
  5. Download the finished checkpoint locally:
       .venv/bin/modal volume get ssf2-checkpoints /marth-ft-v1/marth-ft-v1.best.pt models/bc/
"""

from __future__ import annotations

from hashlib import sha256
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import modal

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[3] if len(_HERE.parents) > 3 else Path("/app")
APP_NAME = "ssf2-bc"

app = modal.App(APP_NAME)

data_vol = modal.Volume.from_name("ssf2-data", create_if_missing=True)
ckpt_vol = modal.Volume.from_name("ssf2-checkpoints", create_if_missing=True)

_base_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("torch>=2.3", "numpy>=1.26")
    .pip_install("gymnasium>=0.29")
)

_capture_base_image = (
    _base_image.apt_install(
        "xvfb",
        "xauth",
        "wine",
        "wine64",
        "libgl1",
        "libgl1-mesa-dri",
        "libfreetype6",
        "libfontconfig1",
        "ca-certificates",
    )
    .run_commands(
        "WINEDEBUG=-all WINEPREFIX=/opt/wineprefix xvfb-run -a wineboot --init && "
        "WINEPREFIX=/opt/wineprefix wineserver -w"
    )
)


def _with_app_sources(img: modal.Image) -> modal.Image:
    if not modal.is_local():
        return img
    return (
        img.add_local_dir(
            str(REPO_ROOT / "python" / "ssf2_rl"), remote_path="/app/python/ssf2_rl"
        )
        .add_local_file(
            str(REPO_ROOT / "tools" / "rl" / "scripts" / "behavioral_clone.py"),
            remote_path="/app/behavioral_clone.py",
        )
        .add_local_file(
            str(REPO_ROOT / "tools" / "rl" / "scripts" / "linux_capture_worker.py"),
            remote_path="/app/linux_capture_worker.py",
        )
    )


image = _with_app_sources(_base_image)
capture_image = _with_app_sources(_capture_base_image)

_XVFB_PROC: subprocess.Popen | None = None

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


def _ensure_xvfb() -> None:
    global _XVFB_PROC
    os.environ["DISPLAY"] = ":99"
    os.environ["GDK_BACKEND"] = "x11"
    os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"
    os.environ["LP_NUM_THREADS"] = "1"
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["NO_AT_BRIDGE"] = "1"
    sock = Path("/tmp/.X11-unix/X99")
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None and sock.exists():
        return
    Path("/tmp/.X99-lock").unlink(missing_ok=True)
    _XVFB_PROC = subprocess.Popen(
        ["Xvfb", ":99", "-screen", "0", "1024x768x24", "-ac", "+extension", "GLX", "+render", "-noreset"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if sock.exists():
            return
        if _XVFB_PROC.poll() is not None:
            raise RuntimeError(f"Xvfb exited early with code {_XVFB_PROC.returncode}")
        time.sleep(0.05)
    raise RuntimeError("Timed out waiting for Xvfb :99 socket")


def _ensure_linux_air_env(game_version: str) -> None:
    _ensure_xvfb()

    sdk_dir = Path("/tmp/airsdk")
    adl_bin = sdk_dir / "bin" / "adl"
    if not adl_bin.exists():
        sdk_tar = Path("/data/runtime/airsdk-win64.tar.gz")
        if not sdk_tar.is_file():
            raise FileNotFoundError(f"Missing Win64 AIR SDK archive at {sdk_tar}")
        _extract_tar(sdk_tar, sdk_dir)
        wrapper = (
            "#!/usr/bin/env bash\n"
            "set -e\n"
            "export WINEDEBUG=-all\n"
            'export DISPLAY="${DISPLAY:-:99}"\n'
            'export WINEPREFIX="${SSF2_WINEPREFIX:-/tmp/wine_default}"\n'
            'if [[ ! -d "$WINEPREFIX" ]]; then\n'
            '  cp -a /opt/wineprefix "$WINEPREFIX"\n'
            "fi\n"
            'WINE_BIN="$(command -v wine64 || command -v wine)"\n'
            'APP_WIN="Z:${2//\\//\\\\}"\n'
            'ROOT_WIN="Z:${3//\\//\\\\}"\n'
            'exec "$WINE_BIN" "Z:\\\\tmp\\\\airsdk\\\\bin\\\\adl64.exe" "$1" "$APP_WIN" "$ROOT_WIN"\n'
        )
        adl_bin.write_text(wrapper)
        adl_bin.chmod(0o755)
    os.environ["AIR_SDK_HOME"] = str(sdk_dir)

    payload_dir = Path("/tmp/payloads") / game_version
    if not (payload_dir / "SSF2.swf").is_file():
        payload_tar = Path(f"/data/runtime/payload-{game_version}.tar")
        if not payload_tar.is_file():
            raise FileNotFoundError(f"Missing SSF2 payload archive at {payload_tar}")
        print(f"Staging SSF2 {game_version} payload -> {payload_dir}...", flush=True)
        _extract_tar(payload_tar, payload_dir)
        if game_version in ("1.4.0.1", "hayven-1.6"):
            anes_tar = Path("/data/runtime/win64-anes.tar.gz")
            if not anes_tar.is_file():
                raise FileNotFoundError(f"Missing Windows ANE overlay at {anes_tar}")
            shutil.rmtree(payload_dir / "META-INF" / "AIR" / "extensions", ignore_errors=True)
            _extract_tar(anes_tar, payload_dir)

    build_dir = Path("/app/build")
    build_dir.mkdir(parents=True, exist_ok=True)
    build_data_link = build_dir / "data"
    if not build_data_link.exists() and (payload_dir / "data").is_dir():
        build_data_link.symlink_to(payload_dir / "data")

    macos_root = Path("/app/.macos")
    payloads_links = macos_root / "payloads"
    payloads_links.mkdir(parents=True, exist_ok=True)
    ver_link = payloads_links / game_version
    if not ver_link.exists():
        ver_link.symlink_to(payload_dir)
    if game_version == "1.4.0.1":
        default_link = macos_root / "payload"
        if not default_link.exists():
            default_link.symlink_to(payload_dir)


@app.function(
    image=capture_image,
    cpu=2,
    memory=4096,
    timeout=600,
    volumes={"/data": data_vol},
)
def smoke_test_capture(game_version: str = "1.4.0.1") -> dict[str, object]:
    """Verify Wine64 adl64.exe + Xvfb + SSF2 payload can replay and capture 1 match on Modal."""
    sys.path.insert(0, "/app/python")
    sys.path.insert(0, "/app")
    from ssf2_rl import SSFRec
    from ssf2_rl.bc import LEDGES, PLATFORMS, fighter_matches, load_capture, valid_saved_stream

    data_vol.reload()
    _ensure_linux_air_env(game_version)

    replays_dir = Path("/tmp/smoke_replays")
    if not replays_dir.is_dir():
        _extract_tar(Path("/data/replays.tar.gz"), replays_dir)

    chosen: Path | None = None
    for candidate in sorted(replays_dir.rglob("*.ssfrec")):
        if candidate.name.startswith("._") or "__MACOSX" in candidate.parts:
            continue
        try:
            rec = SSFRec.from_path(candidate)
            if getattr(rec, "version", None) != game_version:
                continue
            matches = fighter_matches(rec, candidate, ("all",))
            st = rec.match_settings.stage
            if st is None or st not in LEDGES or st not in PLATFORMS:
                continue
            if not all(valid_saved_stream(rec, slot, fixed_settings=True) for slot, _, _ in matches):
                continue
            chosen = candidate
            break
        except Exception:
            continue

    if chosen is None:
        raise RuntimeError(f"No eligible {game_version} replay found in /data/replays.tar.gz")

    work = Path(f"/tmp/smoke_work_{game_version}")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    list_file = work / "replays.txt"
    res_file = work / "result.json"
    cache_dir = work / "cache"
    list_file.write_text(f"{chosen}\n")

    env = dict(os.environ)
    env["PYTHONPATH"] = "/app/python:/app"
    env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.run(
            [
                sys.executable,
                "/app/linux_capture_worker.py",
                "--replay-list",
                str(list_file),
                "--cache-dir",
                str(cache_dir),
                "--port",
                "4660",
                "--game-version",
                game_version,
                "--fighter",
                "all",
                "--result-json",
                str(res_file),
            ],
            check=True,
            env=env,
        )
    except subprocess.CalledProcessError:
        log_file = Path("/app/.macos/adl-worker-4660.log")
        if log_file.is_file():
            print("=== adl-worker-4660.log ===", flush=True)
            print(log_file.read_text(errors="replace")[-4000:], flush=True)
        raise
    summary = json.loads(res_file.read_text())
    npz_files = sorted(cache_dir.rglob("*.npz"))
    if not npz_files:
        raise RuntimeError(f"Smoke test produced no .npz files (summary={summary})")
    rec = SSFRec.from_path(chosen)
    motion: list[str] = []
    pairs = load_capture(npz_files[0], rec, embed_states=True, motion=motion, unclipped=True)
    result = {
        "game_version": game_version,
        "replay": chosen.name,
        "npz_count": len(npz_files),
        "frames": int(pairs[0].shape[0]),
        "obs_width": int(pairs[0].shape[1]),
        "motion_labels": len(motion),
    }
    print("Smoke test passed:", result, flush=True)
    return result


@app.function(
    image=capture_image,
    cpu=2,
    memory=4096,
    timeout=14400,
    max_containers=80,
    retries=modal.Retries(max_retries=2, initial_delay=5.0),
    volumes={"/data": data_vol},
)
def capture_shard(job: dict[str, object]) -> dict[str, object]:
    """Capture one shard of same-version replays using isolated Linux AIR worker subprocesses."""
    shard_id = str(job["shard_id"])
    game_version = str(job["game_version"])
    job_tar = Path(str(job["job_tar"]))
    out_tar = Path(str(job["out_tar"]))
    partial_tar = out_tar.with_name(f"partial_{shard_id}.tar")
    fighter = str(job.get("fighter", "all"))
    workers = max(1, min(4, int(job.get("workers", 1))))
    recycle_every = int(job.get("recycle_every", 120))

    data_vol.reload()
    if out_tar.is_file():
        print(f"[{shard_id}] Already exists at {out_tar}; skipping.", flush=True)
        return {
            "shard_id": shard_id,
            "captured_files": 0,
            "captured_perspectives": 0,
            "skipped_digests": [],
            "already_existed": True,
        }

    _ensure_linux_air_env(game_version)

    work_dir = Path(f"/tmp/work_{shard_id}")
    shutil.rmtree(work_dir, ignore_errors=True)
    replays_dir = work_dir / "replays"
    cache_dir = work_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    try:
        _extract_tar(job_tar, replays_dir)
        all_replays = sorted(p for p in replays_dir.rglob("*.ssfrec") if p.is_file())
        if not all_replays:
            return {
                "shard_id": shard_id,
                "captured_files": 0,
                "captured_perspectives": 0,
                "skipped_digests": [],
            }

        ports = (4660, 4661, 4662, 4567)[:workers]
        procs: list[tuple[int, subprocess.Popen, Path]] = []
        env = dict(os.environ)
        env["PYTHONPATH"] = "/app/python:/app"
        env["PYTHONUNBUFFERED"] = "1"

        for wid, port in enumerate(ports):
            subset = all_replays[wid::workers]
            if not subset:
                continue
            list_path = work_dir / f"list_{port}.txt"
            res_path = work_dir / f"res_{port}.json"
            list_path.write_text("\n".join(str(p) for p in subset) + "\n")
            cmd = [
                sys.executable,
                "/app/linux_capture_worker.py",
                "--replay-list",
                str(list_path),
                "--cache-dir",
                str(cache_dir),
                "--port",
                str(port),
                "--game-version",
                game_version,
                "--fighter",
                fighter,
                "--recycle-every",
                str(recycle_every),
                "--result-json",
                str(res_path),
            ]
            proc = subprocess.Popen(cmd, env=env)
            procs.append((port, proc, res_path))

        def _write_archive(dest_tar: Path) -> int:
            npz_files = sorted(cache_dir.rglob("*.npz"))
            if not npz_files:
                return 0
            dest_tar.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = work_dir / dest_tar.name
            with tarfile.open(tmp_out, "w") as tf:
                for npz in npz_files:
                    tf.add(npz, arcname=str(npz.relative_to(cache_dir)))
            shutil.copyfile(tmp_out, dest_tar)
            tmp_out.unlink(missing_ok=True)
            data_vol.commit()
            return len(npz_files)

        last_ckpt = time.monotonic()
        last_ckpt_count = 0
        while any(proc.poll() is None for _, proc, _ in procs):
            time.sleep(5.0)
            if time.monotonic() - last_ckpt >= 300.0:
                cur_count = len(list(cache_dir.rglob("*.npz")))
                if cur_count > last_ckpt_count:
                    _write_archive(partial_tar)
                    last_ckpt_count = cur_count
                last_ckpt = time.monotonic()

        captured_files = 0
        captured_perspectives = 0
        skipped_digests: list[str] = []
        failed_ports: list[int] = []
        for port, proc, res_path in procs:
            rc = proc.wait()
            if rc != 0:
                failed_ports.append(port)
            elif res_path.is_file():
                data = json.loads(res_path.read_text())
                captured_files += int(data.get("captured_files", 0))
                captured_perspectives += int(data.get("captured_perspectives", 0))
                skipped_digests.extend(str(d) for d in data.get("skipped_digests", []))

        if failed_ports:
            _write_archive(partial_tar)
            raise RuntimeError(f"[{shard_id}] Worker subprocess(es) failed on port(s): {failed_ports}")

        saved_count = _write_archive(out_tar)
        if partial_tar.is_file():
            partial_tar.unlink(missing_ok=True)
            data_vol.commit()
        if saved_count:
            print(
                f"[{shard_id}] Committed {saved_count:,} .npz files -> ssf2-data:{out_tar}",
                flush=True,
            )

        return {
            "shard_id": shard_id,
            "captured_files": captured_files,
            "captured_perspectives": saved_count,
            "skipped_digests": skipped_digests,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.function(
    image=image,
    cpu=4,
    memory=8192,
    timeout=43200,
    volumes={"/data": data_vol},
)
def capture_replays(
    fighter: str = "all",
    version_filter: str = "",
    shard_size: int = 60,
    workers_per_shard: int = 1,
    recycle_every: int = 120,
    max_shards: int = 0,
    replays_archive: str = "/data/replays.tar.gz",
    holdout_file: str = "/data/holdout.ssfrec",
    cache_chunks_dir: str = "/data/cache_chunks",
) -> None:
    """Coordinator: scan uncaptured replays on Modal and fan out parallel Linux AIR capture shards."""
    sys.path.insert(0, "/app/python")
    sys.path.insert(0, "/app")
    from ssf2_rl import SSFRec
    from ssf2_rl.bc import LEDGES, PLATFORMS, fighter_matches, valid_saved_stream

    data_vol.reload()
    chunk_root = Path(cache_chunks_dir)
    chunk_root.mkdir(parents=True, exist_ok=True)
    skipped_path = chunk_root / "skipped_digests.json"

    existing_npz: set[str] = set()
    chunk_tars = sorted(p for p in chunk_root.glob("*.tar*") if p.is_file())
    for idx, ctar in enumerate(chunk_tars, 1):
        with tarfile.open(ctar, "r:*") as tf:
            for member_name in tf.getnames():
                if member_name.endswith(".npz"):
                    existing_npz.add(Path(member_name).name)
    print(
        f"Indexed {len(existing_npz):,} already-uploaded .npz files across {len(chunk_tars)} chunk archives.",
        flush=True,
    )

    skipped_digests: set[str] = set()
    if skipped_path.is_file():
        skipped_digests.update(json.loads(skipped_path.read_text()))

    allowed_versions = (
        {v.strip() for v in version_filter.split(",") if v.strip()}
        if version_filter
        else {"1.4.0.1", "1.3.1.2", "hayven-1.6"}
    )
    available_versions = {
        ver for ver in allowed_versions if Path(f"/data/runtime/payload-{ver}.tar").is_file()
    }
    if not available_versions:
        raise FileNotFoundError(
            f"No payload-<version>.tar archives found in /data/runtime for {sorted(allowed_versions)}"
        )
    missing_payloads = sorted(allowed_versions - available_versions)
    if missing_payloads:
        print(
            f"Note: skipping versions without uploaded payload archives for now: {missing_payloads}",
            flush=True,
        )

    replays_dir = Path("/tmp/replays_scan")
    shutil.rmtree(replays_dir, ignore_errors=True)
    _extract_tar(Path(replays_archive), replays_dir)

    candidates: list[Path] = []
    holdout_path = Path(holdout_file)
    if holdout_path.is_file():
        candidates.append(holdout_path)
    candidates.extend(sorted(replays_dir.rglob("*.ssfrec")))

    fighters = tuple(part.strip().lower() for part in fighter.split(",") if part.strip()) or ("all",)

    def _cache_key(digest: str, replay: SSFRec, slot: int, f_name: str) -> str:
        marth_humans = sum(
            1
            for p in getattr(replay, "player_settings", ())
            if p.exist and p.human and p.character == "marth"
        )
        per_slot = f_name != "marth" or marth_humans > 1
        return f"{digest}-p{slot + 1}.npz" if per_slot else f"{digest}.npz"

    seen_digests: set[str] = set()
    by_version: dict[str, list[Path]] = {ver: [] for ver in sorted(available_versions)}
    pending_perspectives = 0

    for path in candidates:
        if not path.is_file() or path.name.startswith("._") or "__MACOSX" in path.parts:
            continue
        digest = sha256(path.read_bytes()).hexdigest()
        if digest in seen_digests or digest in skipped_digests:
            continue
        try:
            replay = SSFRec.from_path(path)
            ver = getattr(replay, "version", None)
            if ver not in available_versions:
                continue
            matches = fighter_matches(replay, path, fighters)
        except (OSError, ValueError):
            continue
        stage = replay.match_settings.stage
        if stage is None or stage not in LEDGES or stage not in PLATFORMS:
            continue
        if not all(valid_saved_stream(replay, slot, fixed_settings=True) for slot, _, _ in matches):
            continue
        seen_digests.add(digest)
        keys = [_cache_key(digest, replay, slot, f_name) for slot, f_name, _ in matches]
        missing_keys = [k for k in keys if k not in existing_npz]
        if not missing_keys:
            continue
        by_version[ver].append(path)
        pending_perspectives += len(missing_keys)

    total_files = sum(len(v) for v in by_version.values())
    print(
        f"Pending capture: {total_files:,} replay files (~{pending_perspectives:,} perspectives) "
        + ", ".join(f"{ver}={len(paths):,}" for ver, paths in by_version.items()),
        flush=True,
    )
    if total_files == 0:
        print("All eligible replays are already captured on ssf2-data!", flush=True)
        return

    jobs_dir = Path("/data/capture_jobs")
    jobs_dir.mkdir(parents=True, exist_ok=True)
    jobs: list[dict[str, object]] = []
    for ver, paths in by_version.items():
        safe_ver = ver.replace(".", "_")
        for chunk_idx, start in enumerate(range(0, len(paths), shard_size), 1):
            if max_shards > 0 and len(jobs) >= max_shards:
                break
            batch = paths[start : start + shard_size]
            batch_sig = sha256(
                "\n".join(sha256(p.read_bytes()).hexdigest() for p in batch).encode()
            ).hexdigest()[:8]
            shard_id = f"modal_{safe_ver}_{chunk_idx:03d}_{batch_sig}"
            job_tar = jobs_dir / f"{shard_id}.tar"
            out_tar = chunk_root / f"{shard_id}.tar"
            if not job_tar.is_file():
                tmp_job_tar = Path(f"/tmp/{shard_id}.tar")
                with tarfile.open(tmp_job_tar, "w") as tf:
                    for idx_p, p in enumerate(batch):
                        tf.add(p, arcname=f"{idx_p:04d}/{p.name}")
                shutil.copyfile(tmp_job_tar, job_tar)
                tmp_job_tar.unlink(missing_ok=True)
            jobs.append(
                {
                    "shard_id": shard_id,
                    "game_version": ver,
                    "job_tar": str(job_tar),
                    "out_tar": str(out_tar),
                    "fighter": fighter,
                    "workers": workers_per_shard,
                    "recycle_every": recycle_every,
                }
            )
        if max_shards > 0 and len(jobs) >= max_shards:
            break

    data_vol.commit()
    print(
        f"Dispatching {len(jobs)} parallel capture shards "
        f"({workers_per_shard} AIR workers/shard)...",
        flush=True,
    )

    t0 = time.monotonic()
    total_npz = 0
    failed_shards = 0
    new_skipped: set[str] = set()
    for done_count, res in enumerate(capture_shard.map(jobs, return_exceptions=True), 1):
        elapsed_m = (time.monotonic() - t0) / 60.0
        if isinstance(res, BaseException):
            failed_shards += 1
            print(
                f"[progress {done_count}/{len(jobs)}] SHARD ERROR: {res!r} | {elapsed_m:.1f}m elapsed",
                flush=True,
            )
            continue
        n_npz = int(res.get("captured_perspectives", 0))
        sk = list(res.get("skipped_digests", []))
        total_npz += n_npz
        new_skipped.update(sk)
        print(
            f"[progress {done_count}/{len(jobs)}] {res['shard_id']}: "
            f"+{n_npz} npz ({len(sk)} skipped) | total new npz={total_npz:,} | {elapsed_m:.1f}m elapsed",
            flush=True,
        )

    if new_skipped:
        data_vol.reload()
        merged_skipped = sorted(skipped_digests | new_skipped)
        skipped_path.write_text(json.dumps(merged_skipped, indent=2) + "\n")
        data_vol.commit()

    print(
        f"Parallel capture finished in {(time.monotonic() - t0) / 60.0:.1f}m! "
        f"Captured {total_npz:,} new perspectives ({len(new_skipped)} desynced files skipped, "
        f"{failed_shards} failed shards).",
        flush=True,
    )
    if failed_shards:
        raise RuntimeError(f"{failed_shards} shard(s) failed; re-run capture_replays to retry only missing shards.")


@app.function(
    image=image,
    cpu=4,
    memory=16384,
    ephemeral_disk=524288,
    timeout=14400,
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
            if idx == 1 or idx % 25 == 0 or idx == len(chunk_files):
                print(f"[{idx}/{len(chunk_files)}] Extracting {chunk.name} -> {cache_dir}...", flush=True)
            _extract_tar(chunk, cache_dir)
    elif Path(loose_cache_dir).is_dir():
        cache_dir = Path(loose_cache_dir)
    else:
        raise FileNotFoundError(
            f"No chunk archives in {chunk_root} and no loose cache in {loose_cache_dir}"
        )

    local_shards = Path("/tmp/packed_shards")
    shutil.rmtree(local_shards, ignore_errors=True)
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
        str(local_shards),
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

    out_shards = Path("/data") / shard_subdir
    shutil.rmtree(out_shards, ignore_errors=True)
    out_shards.mkdir(parents=True, exist_ok=True)
    for item in sorted(local_shards.iterdir()):
        print(f"Copying {item.name} ({item.stat().st_size / (1024 ** 2):.1f} MB) -> {out_shards}/", flush=True)
        shutil.copyfile(item, out_shards / item.name)
    data_vol.commit()
    print(f"Committed shards to ssf2-data:/{shard_subdir}", flush=True)


def _stage_shards_locally(shard_subdir: str) -> Path:
    remote_dir = Path("/data") / shard_subdir
    if not (remote_dir / "meta.json").is_file():
        raise FileNotFoundError(f"Shards not found at {remote_dir}/meta.json; run pack_shards first")
    local_dir = Path("/tmp") / f"local_{shard_subdir}"
    if (local_dir / "meta.json").is_file():
        return local_dir
    local_dir.mkdir(parents=True, exist_ok=True)
    print(f"Staging {remote_dir} -> fast local NVMe {local_dir}...", flush=True)
    for item in sorted(remote_dir.iterdir()):
        if item.is_file():
            shutil.copyfile(item, local_dir / item.name)
    return local_dir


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

    shard_dir = _stage_shards_locally(shard_subdir)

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

    shard_dir = _stage_shards_locally(shard_subdir)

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
