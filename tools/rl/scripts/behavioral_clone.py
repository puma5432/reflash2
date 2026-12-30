#!/usr/bin/env python3
"""Train and play an SSF2 behavioral cloning baseline."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from queue import Queue
from time import perf_counter
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import numpy as np
import torch
from torch import nn

from ssf2_rl import (
    BridgeError,
    CPU,
    LaunchError,
    PolicyBot,
    SSF2Env,
    SSFRec,
    has_payload,
    launch_worker,
    stop_game,
    verify_hayven_episode,
)
from ssf2_rl.bc import (
    ALLOWED_SAVED_BITS,
    BITS,
    BIT_NAMES,
    ButtonDependencies,
    CACHE_VERSION,
    CLOCK_COLUMNS,
    COMBAT_PROJ_FEATURES,
    C_ALT_MASK,
    C_FIRM_BIT,
    ConditionedButtons,
    EMBED_DIM,
    FEATURE_NAMES,
    GAMEPLAY_COLUMNS,
    GAME_BITS,
    GRUPolicy,
    HAYVEN_EXTRA_BITS,
    LABEL_MASKS,
    LEDGES,
    LEGACY_19_BITS,
    LEGACY_BITS,
    LEGACY_FEATURE_NAMES,
    LEGACY_GAMEPLAY_COLUMNS,
    LEGACY_GAME_BITS,
    LEGACY_MOVE_FEATURES,
    LEGACY_OBS_DIM,
    LEGACY_STATE_FEATURES,
    LSTMButtons,
    MIRROR_STAGES,
    MOVE_FEATURES,
    OBS_DIM,
    ReplayPairs,
    ResidualButtons,
    SETTING_BITS,
    SETTING_NAMES,
    STATE_COUNT,
    STATE_FEATURES,
    S_ATTACK_BIT,
    TILT_STICK_BIT,
    TransformerLike,
    TransformerLikeBlock,
    _load_player,
    action_states,
    bc_observation,
    build_obs,
    button_order,
    canonicalize_hayven_controls,
    checkpoint_fighters,
    choose,
    collect,
    combat_projectile_features,
    compare,
    controller_profile,
    encode_inputs,
    extract_pairs,
    features,
    fighter_matches,
    fit,
    holdout_metrics,
    latch_controller_settings,
    ledge_features,
    legacy_state_observation,
    load_capture,
    load_policy,
    make_model,
    make_player,
    marth_match,
    match_features,
    match_vocab,
    mirror_replay,
    motion_ids,
    motion_row,
    ratio,
    recurrent_batches,
    restore_model,
    save_capture,
    saved_controls,
    sequence_inputs,
    sequence_windows,
    state_observation,
    tracking_run,
    train_gru,
    training_device,
    unclip_positions,
    unclip_relative_columns,
    valid_saved_stream,
)
from ssf2_rl.game.controls import ALL_BITS, describe_mask
from ssf2_rl.game.launcher import WORKER_PORTS, port_open


@dataclass(frozen=True)
class _CaptureSpec:
    path: Path
    digest: str
    replay: SSFRec
    slot: int
    fighter: str
    opponent: str
    target: Path | None
    hit: Path | None
    from_dir: bool = False


_DEFAULT_COLLECT = collect


def _match_replay(
    replay: SSFRec,
    path: Path,
    fighters: tuple[str, ...],
    player_names: tuple[str, ...] = (),
) -> list[tuple[int, str, str]]:
    if fighters == ("marth",) and not player_names:
        return [(slot, "marth", opponent) for slot, opponent in marth_match(replay, path)]
    return fighter_matches(replay, path, fighters, player_names=player_names)


def _cache_paths(
    cache_dir: Path | None,
    digest: str,
    replay: SSFRec,
    slot: int,
    fighter: str,
    *,
    embed_states: bool,
    embed_moves: bool,
    unclipped: bool,
) -> tuple[Path | None, Path | None]:
    if cache_dir is None:
        return None, None
    version = f"v{CACHE_VERSION}-states" if embed_states else f"v{CACHE_VERSION}"
    if embed_moves:
        version += "-moves"
    if unclipped:
        version += "-unclipped"
    marth_humans = sum(
        1
        for p in getattr(replay, "player_settings", ())
        if p.exist and p.human and p.character == "marth"
    )
    per_slot_key = fighter != "marth" or marth_humans > 1
    cache_key = f"{digest}-p{slot + 1}" if per_slot_key else digest
    target = cache_dir / version / f"{cache_key}.npz"
    legacy = cache_dir / target.name
    if target.is_file():
        return target, target
    if not per_slot_key and version == "v1" and legacy.is_file():
        # The pooled experiment stored v1 captures directly in the cache root.
        return target, legacy
    return target, None


def _capture_file_group(
    env: SSF2Env,
    group: list[_CaptureSpec],
    *,
    embed_states: bool,
    embed_moves: bool,
    unclipped: bool,
    fighters: tuple[str, ...],
    player_names: tuple[str, ...] = (),
) -> list[tuple[_CaptureSpec, ReplayPairs, list[str] | None]]:
    first = group[0]
    if len(group) > 1 and collect is _DEFAULT_COLLECT:
        for spec in group:
            saved_controls(spec.replay, spec.slot, spec.path)
        timeout = max(60.0, first.replay.frame_count / 150.0)
        episode = env.replay_ssfrec(str(first.path), speed="fast", timeout=timeout)
        verify_hayven_episode(episode, first.path)
        results = []
        for spec in group:
            motion: list[str] | None = [] if embed_moves else None
            pairs = extract_pairs(
                episode,
                spec.replay,
                spec.path,
                slot=spec.slot,
                embed_states=embed_states,
                unclipped=unclipped,
                motion=motion,
            )
            if spec.target is not None:
                save_capture(spec.target, pairs, motion=motion)
                results.append((spec, None, None))
            else:
                results.append((spec, pairs, motion))
        return results
    results = []
    for spec in group:
        motion = [] if embed_moves else None
        extra_kw: dict = {}
        if collect is _DEFAULT_COLLECT:
            if fighters != ("marth",):
                extra_kw["fighters"] = fighters
            if player_names:
                extra_kw["player_names"] = player_names
        pairs = collect(
            env,
            spec.path,
            slot=spec.slot,
            embed_states=embed_states,
            unclipped=unclipped,
            motion=motion,
            **extra_kw,
        )
        if spec.target is not None:
            save_capture(spec.target, pairs, motion=motion)
            results.append((spec, None, None))
        else:
            results.append((spec, pairs, motion))
    return results


def train(
    train_paths: list[Path],
    test_path: Path,
    checkpoint: Path,
    *,
    mixed_opponents: bool = False,
    cache_dir: Path | None = None,
    cache_only: bool = False,
    gru_epochs: int | None = None,
    embed_states: bool = False,
    autoregressive: bool = False,
    match_context: bool = False,
    fixed_settings: bool = False,
    stateful: bool = False,
    mirror: bool = False,
    geometry: bool = False,
    embed_moves: bool = False,
    wandb_project: str | None = None,
    hidden_size: int = 256,
    layers: int = 2,
    save_best: bool = False,
    residual_head: bool = False,
    tx_like: bool = False,
    lstm_head: bool = False,
    device: str = "auto",
    threads: int = 1,
    batch_size: int | None = None,
    amp: bool = False,
    eval_every: int = 1,
    resume: Path | None = None,
    init_from: Path | None = None,
    lr: float | None = None,
    save_latest: bool = False,
    capture_only: bool = False,
    colab_zip: bool = False,
    versions: tuple[str, ...] = (),
    capture_workers: int = 1,
    fighters: tuple[str, ...] = ("marth",),
    player_names: tuple[str, ...] = (),
) -> None:
    fighters = tuple(dict.fromkeys(f.lower() for f in (fighters or ("marth",))))
    player_names = tuple(
        dict.fromkeys(
            part.strip().lower()
            for raw in player_names
            for part in raw.split(",")
            if part.strip()
        )
    )
    multi_fighter = len(fighters) > 1 or "all" in fighters
    if lr is not None and (not np.isfinite(lr) or lr <= 0):
        raise ValueError("Learning rate must be finite and positive")
    if resume is not None and init_from is not None:
        raise ValueError("--resume and --init-from are mutually exclusive")
    if colab_zip:
        if checkpoint.suffix != ".zip" or checkpoint.exists():
            raise ValueError("Supply a new .zip output path for --colab-zip")
        capture_only = True
    if threads < 1 or eval_every < 1 or not 1 <= capture_workers <= len(WORKER_PORTS) or (batch_size is not None and batch_size < 1):
        raise ValueError(f"Threads, evaluation interval and batch size must be positive; capture_workers must be 1..{len(WORKER_PORTS)}")
    if capture_only:
        if cache_dir is None or (cache_only and not colab_zip) or resume is not None or init_from is not None:
            raise ValueError("--capture-only requires --cache-dir without --cache-only, --resume, or --init-from")
        gru_epochs = 1  # Allow recurrent feature flags during capture.
    if multi_fighter and (gru_epochs is None or not match_context):
        raise ValueError("Multi-fighter training requires --gru-epochs and --match-context")
    if gru_epochs is None and (amp or resume is not None or init_from is not None or save_latest or eval_every != 1):
        raise ValueError("AMP, resume, init-from, latest snapshots and evaluation intervals require --gru-epochs")
    backend = training_device("cpu" if capture_only else device)
    if amp and (backend.type != "cuda" or not hasattr(torch.amp, "GradScaler")):
        raise ValueError("--amp requires CUDA and PyTorch 2.3+")
    if lstm_head and gru_epochs is None:
        raise ValueError("--lstm-head requires --gru-epochs")
    if lstm_head and residual_head:
        raise ValueError("Residual and LSTM heads are mutually exclusive")
    if tx_like and gru_epochs is None:
        raise ValueError("--tx-like requires --gru-epochs")
    if residual_head and gru_epochs is None:
        raise ValueError("--residual-head requires --gru-epochs")
    if save_best and gru_epochs is None:
        raise ValueError("--save-best requires --gru-epochs")
    if hidden_size < 1 or layers < 1:
        raise ValueError("GRU hidden size and layer count must be positive")
    if gru_epochs is None and (wandb_project is not None or (hidden_size, layers) != (256, 2)):
        raise ValueError("Tracking and GRU dimensions require --gru-epochs")
    if embed_moves:
        embed_states = True
    if (mirror or geometry) and gru_epochs is None:
        raise ValueError("--mirror and --geometry require --gru-epochs")
    if (fixed_settings or stateful) and gru_epochs is None:
        raise ValueError("--fixed-settings and --stateful require --gru-epochs")
    if (autoregressive or match_context) and gru_epochs is None:
        raise ValueError("--autoregressive and --match-context require --gru-epochs")
    if embed_states and gru_epochs is None:
        raise ValueError("--embed-states requires --gru-epochs")
    if gru_epochs is not None and gru_epochs < 1:
        raise ValueError("GRU epochs must be positive")
    if cache_only and cache_dir is None:
        raise ValueError("Cache-only training requires a cache directory")
    if test_path.is_dir():
        raise ValueError(f"{test_path}: held-out evaluation requires a single .ssfrec file")
    unclipped = geometry or mirror
    allowed_versions = frozenset(versions)

    holdout_digest = sha256(test_path.read_bytes()).hexdigest()
    seen: dict[str, None] = {holdout_digest: None}
    holdout_replay = SSFRec.from_path(test_path)
    if geometry and holdout_replay.match_settings.stage not in LEDGES:
        raise ValueError(f"{test_path.name}: no measured ledges for {holdout_replay.match_settings.stage}")
    holdout_matches = _match_replay(holdout_replay, test_path, fighters, player_names)
    if fighters == ("marth",) and not mixed_opponents and not player_names:
        for _, _, opponent in holdout_matches:
            if opponent != "lloyd":
                raise ValueError("Held-out evaluation requires a Marth–Lloyd replay")
    if len(holdout_matches) != 1:
        raise ValueError(f"{test_path.name}: held-out evaluation requires a single target-fighter perspective")
    holdout_slot, holdout_fighter, holdout_opponent = holdout_matches[0]
    holdout_target, holdout_hit = _cache_paths(
        cache_dir,
        holdout_digest,
        holdout_replay,
        holdout_slot,
        holdout_fighter,
        embed_states=embed_states,
        embed_moves=embed_moves,
        unclipped=unclipped,
    )
    if cache_only and holdout_hit is None:
        raise ValueError(f"{test_path.name} P{holdout_slot + 1}: no cached capture in {cache_dir}")
    holdout_specs = [
        _CaptureSpec(
            test_path,
            holdout_digest,
            holdout_replay,
            holdout_slot,
            holdout_fighter,
            holdout_opponent,
            holdout_target,
            holdout_hit,
        )
    ]

    train_specs: list[_CaptureSpec] = []
    skipped: Counter[str] = Counter()
    scanned_dirs = False
    for entry in train_paths:
        if entry.is_dir():
            scanned_dirs = True
            for candidate in sorted(entry.rglob("*.ssfrec")):
                if not candidate.is_file() or candidate.name.startswith("._") or "__MACOSX" in candidate.parts:
                    continue
                digest = sha256(candidate.read_bytes()).hexdigest()
                if digest in seen:
                    skipped["duplicate_or_holdout"] += 1
                    continue
                try:
                    replay = SSFRec.from_path(candidate)
                except (OSError, ValueError):
                    skipped["unsupported_format"] += 1
                    continue
                replay_version = getattr(replay, "version", None)
                if allowed_versions and replay_version not in allowed_versions:
                    skipped["version_filter"] += 1
                    continue
                try:
                    matches = _match_replay(replay, candidate, fighters, player_names)
                except ValueError:
                    skipped["non_target_or_multiplayer"] += 1
                    continue
                stage = replay.match_settings.stage
                if stage is None or (geometry and stage not in LEDGES):
                    skipped["unmeasured_stage"] += 1
                    continue
                if not mixed_opponents and (
                    stage != holdout_replay.match_settings.stage
                    or any(opponent != holdout_opponent for _, _, opponent in matches)
                ):
                    skipped["stage_or_opponent"] += 1
                    continue
                if not all(
                    valid_saved_stream(replay, slot, fixed_settings=fixed_settings)
                    for slot, _, _ in matches
                ):
                    skipped["invalid_or_afk_inputs"] += 1
                    continue
                slot_paths = [
                    _cache_paths(
                        cache_dir,
                        digest,
                        replay,
                        slot,
                        fighter,
                        embed_states=embed_states,
                        embed_moves=embed_moves,
                        unclipped=unclipped,
                    )
                    for slot, fighter, _ in matches
                ]
                if cache_only and any(hit is None for _, hit in slot_paths):
                    skipped["uncached"] += 1
                    continue
                if (
                    not cache_only
                    and any(hit is None for _, hit in slot_paths)
                    and not allowed_versions
                    and isinstance(replay_version, str)
                    and not has_payload(replay_version)
                ):
                    skipped[f"no_payload:{replay_version}"] += 1
                    continue
                seen[digest] = None
                for (slot, fighter, opponent), (target, hit) in zip(matches, slot_paths, strict=True):
                    train_specs.append(
                        _CaptureSpec(
                            candidate,
                            digest,
                            replay,
                            slot,
                            fighter,
                            opponent,
                            target,
                            hit,
                            from_dir=True,
                        )
                    )
        else:
            digest = sha256(entry.read_bytes()).hexdigest()
            if digest in seen:
                raise ValueError(f"{entry.name}: duplicate training replay or identical to holdout")
            seen[digest] = None
            replay = SSFRec.from_path(entry)
            replay_version = getattr(replay, "version", None)
            if allowed_versions and replay_version not in allowed_versions:
                raise ValueError(f"{entry.name}: replay version {replay_version} not in {sorted(allowed_versions)}")
            if geometry and replay.match_settings.stage not in LEDGES:
                raise ValueError(f"{entry.name}: no measured ledges for {replay.match_settings.stage}")
            matches = _match_replay(replay, entry, fighters, player_names)
            for slot, fighter, opponent in matches:
                if not mixed_opponents and opponent != holdout_opponent:
                    raise ValueError(f"{entry.name}: use --mixed-opponents to train against other characters")
                target, hit = _cache_paths(
                    cache_dir,
                    digest,
                    replay,
                    slot,
                    fighter,
                    embed_states=embed_states,
                    embed_moves=embed_moves,
                    unclipped=unclipped,
                )
                if cache_only and hit is None:
                    raise ValueError(f"{entry.name} P{slot + 1}: no cached capture in {cache_dir}")
                train_specs.append(_CaptureSpec(entry, digest, replay, slot, fighter, opponent, target, hit))

    if not train_specs:
        raise ValueError("No eligible training replays found")
    if not mixed_opponents and any(
        spec.replay.match_settings.stage != holdout_replay.match_settings.stage
        for spec in train_specs
    ):
        raise ValueError("Use the same stage for training and held-out evaluation")
    if multi_fighter and holdout_fighter not in {spec.fighter for spec in train_specs}:
        raise ValueError(f"Training set includes no {holdout_fighter} demonstrations for holdout evaluation")
    if scanned_dirs:
        by_version = Counter(getattr(spec.replay, "version", "unknown") for spec in train_specs)
        summary = ", ".join(f"{ver}: {cnt}" for ver, cnt in sorted(by_version.items()))
        print(f"Selected {len(train_specs):,} training perspectives ({summary})")
        if skipped:
            details = ", ".join(f"{key}={cnt}" for key, cnt in sorted(skipped.items()))
            print(f"Skipped directory files: {details}")

    torch.manual_seed(0)
    torch.set_num_threads(threads)
    ordered = [*train_specs, *holdout_specs]
    fresh_captures: dict[tuple[str, int], tuple[ReplayPairs, list[str] | None]] = {}
    failed_digests: set[str] = set()

    uncached_by_version: dict[str | None, dict[str, list[_CaptureSpec]]] = {}
    for spec in ordered:
        if spec.hit is None:
            ver = getattr(spec.replay, "version", None)
            if not isinstance(ver, str):
                ver = None
            uncached_by_version.setdefault(ver, {}).setdefault(spec.digest, []).append(spec)

    if uncached_by_version:
        if capture_workers == 1:
            env: SSF2Env | None = None
            active_version: object = object()
            try:
                for ver, groups in uncached_by_version.items():
                    if ver != active_version:
                        if env is not None:
                            env.close()
                            stop_game()
                            env = None
                        env = (
                            SSF2Env(step_timeout=10)
                            if ver is None
                            else SSF2Env(step_timeout=10, game_version=ver, visible=False)
                        )
                        active_version = ver
                    for digest, group in groups.items():
                        try:
                            assert env is not None
                            for spec, pairs, motion in _capture_file_group(
                                env,
                                group,
                                embed_states=embed_states,
                                embed_moves=embed_moves,
                                unclipped=unclipped,
                                fighters=fighters,
                                player_names=player_names,
                            ):
                                if pairs is not None:
                                    fresh_captures[(spec.digest, spec.slot)] = (pairs, motion)
                        except BridgeError:
                            if env is not None:
                                env.close()
                            stop_game()
                            env = (
                                SSF2Env(step_timeout=10)
                                if ver is None
                                else SSF2Env(step_timeout=10, game_version=ver, visible=False)
                            )
                            if not group[0].from_dir:
                                raise
                            try:
                                for spec, pairs, motion in _capture_file_group(
                                    env,
                                    group,
                                    embed_states=embed_states,
                                    embed_moves=embed_moves,
                                    unclipped=unclipped,
                                    fighters=fighters,
                                    player_names=player_names,
                                ):
                                    if pairs is not None:
                                        fresh_captures[(spec.digest, spec.slot)] = (pairs, motion)
                            except (ValueError, BridgeError, LaunchError) as retry_exc:
                                print(f"Skipping {group[0].path.name}: {retry_exc}")
                                failed_digests.add(digest)
                                if isinstance(retry_exc, BridgeError):
                                    env.close()
                                    stop_game()
                                    env = (
                                        SSF2Env(step_timeout=10)
                                        if ver is None
                                        else SSF2Env(step_timeout=10, game_version=ver, visible=False)
                                    )
                        except ValueError as exc:
                            if not group[0].from_dir:
                                raise
                            print(f"Skipping {group[0].path.name}: {exc}")
                            failed_digests.add(digest)
            finally:
                if env is not None:
                    env.close()
                if active_version is not None and active_version is not object():
                    stop_game()
        else:
            stop_game()
            for ver, groups in uncached_by_version.items():
                items = list(groups.items())
                worker_count = min(capture_workers, len(items))
                with ExitStack() as stack:
                    pool_queue: Queue[int] = Queue()
                    envs: dict[int, SSF2Env] = {}
                    worker_ctxs: dict[int, object] = {}
                    for wid in range(worker_count):
                        port = WORKER_PORTS[wid]
                        ctx = launch_worker(port, game_version=ver, visible=False)
                        ctx.__enter__()
                        worker_ctxs[port] = ctx
                        stack.callback(lambda p=port: worker_ctxs[p].__exit__(None, None, None))
                        envs[port] = stack.enter_context(
                            closing(SSF2Env(port=port, auto_launch=False, step_timeout=20, game_version=ver))
                        )
                        pool_queue.put(port)

                    def _recover_worker(port: int) -> None:
                        envs[port].close()
                        if not port_open("127.0.0.1", port):
                            worker_ctxs[port].__exit__(None, None, None)
                            new_ctx = launch_worker(port, game_version=ver, visible=False)
                            new_ctx.__enter__()
                            worker_ctxs[port] = new_ctx
                        envs[port] = SSF2Env(port=port, auto_launch=False, step_timeout=20, game_version=ver)

                    def _run_group(item: tuple[str, list[_CaptureSpec]]):
                        digest, group = item
                        port = pool_queue.get()
                        try:
                            return (
                                digest,
                                _capture_file_group(
                                    envs[port],
                                    group,
                                    embed_states=embed_states,
                                    embed_moves=embed_moves,
                                    unclipped=unclipped,
                                    fighters=fighters,
                                    player_names=player_names,
                                ),
                                None,
                            )
                        except BridgeError as exc:
                            try:
                                _recover_worker(port)
                            except Exception:
                                pass
                            if not group[0].from_dir:
                                raise
                            return digest, None, exc
                        except ValueError as exc:
                            if not group[0].from_dir:
                                raise
                            return digest, None, exc
                        finally:
                            pool_queue.put(port)

                    t_ver = perf_counter()
                    with ThreadPoolExecutor(max_workers=worker_count) as executor:
                        for done_idx, (digest, captured_list, err) in enumerate(executor.map(_run_group, items), 1):
                            if err is not None or captured_list is None:
                                print(f"Skipping {groups[digest][0].path.name}: {err}", flush=True)
                                failed_digests.add(digest)
                            else:
                                for spec, pairs, motion in captured_list:
                                    if pairs is not None:
                                        fresh_captures[(spec.digest, spec.slot)] = (pairs, motion)
                            if len(items) >= 50 and (done_idx % 50 == 0 or done_idx == len(items)):
                                elapsed = perf_counter() - t_ver
                                rate = done_idx / max(elapsed, 1e-6)
                                rem = (len(items) - done_idx) / max(rate, 1e-6)
                                print(
                                    f"[capture {ver}] {done_idx:,}/{len(items):,} files "
                                    f"({elapsed / 60:.1f}m elapsed, ~{rem / 60:.1f}m remaining)",
                                    flush=True,
                                )

    if failed_digests:
        train_specs = [spec for spec in train_specs if spec.digest not in failed_digests]
        if not train_specs:
            raise ValueError("No eligible training replays captured")

    captures = [*holdout_specs, *train_specs]
    if capture_only:
        print(f"Verified or captured {len(captures)} perspectives in {cache_dir}")
        if colab_zip:
            assert cache_dir is not None
            flags = [
                flag
                for flag, enabled in (
                    ("--embed-states", embed_states),
                    ("--embed-moves", embed_moves),
                    ("--geometry", geometry),
                    ("--mirror", mirror),
                    ("--mixed-opponents", mixed_opponents),
                    ("--match-context", match_context),
                    ("--fixed-settings", fixed_settings),
                    ("--stateful", stateful),
                    ("--tx-like", tx_like),
                    ("--autoregressive", autoregressive),
                    ("--residual-head", residual_head),
                    ("--lstm-head", lstm_head),
                )
                if enabled
            ]
            if fighters != ("marth",):
                for fighter_name in fighters:
                    flags.extend(["--fighter", fighter_name])
            flags.extend(["--hidden-size", str(hidden_size), "--layers", str(layers)])
            package = Path(__file__).resolve().parents[3] / "python" / "ssf2_rl"
            with ZipFile(checkpoint, "x", ZIP_DEFLATED) as archive:
                archive.write(__file__, "behavioral_clone.py")
                for source in package.rglob("*.py"):
                    archive.write(source, source.relative_to(package.parent))
                paths = []
                archived: set[Path] = set()
                for spec in captures:
                    assert spec.target is not None
                    if spec.path not in archived:
                        paths.append(f"replays/{len(paths)}/{spec.path.name}")
                        archive.write(spec.path, paths[-1], compress_type=ZIP_STORED)
                        archived.add(spec.path)
                    archive.write(
                        spec.hit or spec.target,
                        Path("cache") / spec.target.relative_to(cache_dir),
                        compress_type=ZIP_STORED,
                    )
                archive.writestr("training.json", json.dumps(dict(replays=paths, flags=flags)))
            print(f"Upload {checkpoint} to Google Drive")
        return

    datasets: list[ReplayPairs] = []
    motion_vocab = {"": 1} if embed_moves else None
    final_ordered = [*train_specs, *holdout_specs]
    verbose_hits = len(final_ordered) <= 50
    cache_hits = 0
    for idx, spec in enumerate(final_ordered):
        is_holdout = idx == len(final_ordered) - 1
        use_compact = gru_epochs is not None and not embed_moves and not is_holdout
        cached_file = spec.hit or (spec.target if spec.target is not None and spec.target.is_file() else None)
        if cached_file is not None:
            motion = [] if embed_moves else None
            pairs = load_capture(
                cached_file,
                spec.replay,
                embed_states=embed_states,
                motion=motion,
                unclipped=unclipped,
                compact=use_compact,
            )
            if spec.hit is not None:
                cache_hits += 1
                if verbose_hits:
                    print(f"{spec.path.name} P{spec.slot + 1}: {len(pairs[0]):,} pairs (cache hit)")
        else:
            pairs, motion = fresh_captures[(spec.digest, spec.slot)]
        if motion_vocab is not None and motion is not None:
            # Cache IDs are local to the replay. Never fit on holdout labels.
            lookup = torch.tensor([0, *motion_ids(motion, motion_vocab, spec.path != test_path)])
            ids = pairs[0][:, -6:-2]
            ids.copy_(lookup[ids.long()])
        datasets.append(pairs)
    if not verbose_hits and cache_hits:
        print(f"Loaded {cache_hits:,} cached perspectives from {cache_dir}")

    print(f"Training device: {backend}; CPU threads: {threads}")
    train_files = list(dict.fromkeys(spec.path for spec in train_specs))
    names = [path.name for path in train_files]
    training_opponents = [spec.opponent for spec in train_specs]
    training_fighters = [spec.fighter for spec in train_specs]
    replay_hashes = (holdout_digest, *dict.fromkeys(spec.digest for spec in train_specs))
    if gru_epochs is not None:
        opponents = training_opponents if match_context else None
        fighter_list = training_fighters if multi_fighter else None
        extra_gru = {}
        if fighter_list is not None:
            extra_gru["fighters"] = fighter_list
            extra_gru["validation_match"] = (holdout_fighter, holdout_opponent)
        elif fighters != ("marth",):
            extra_gru["primary_fighter"] = fighters[0]
            extra_gru["validation_match"] = (holdout_fighter, holdout_opponent)
        train_gru(
            datasets[:-1],
            datasets[-1],
            names,
            test_path.name,
            checkpoint,
            gru_epochs,
            autoregressive=autoregressive,
            opponents=opponents,
            fixed_settings=fixed_settings,
            stateful=stateful,
            mirror=mirror,
            geometry=geometry,
            motion_vocab=motion_vocab,
            wandb_project=wandb_project,
            hidden_size=hidden_size,
            layers=layers,
            save_best=save_best,
            residual_head=residual_head,
            tx_like=tx_like,
            lstm_head=lstm_head,
            device=backend,
            batch_size=batch_size or 32,
            amp=amp,
            eval_every=eval_every,
            resume=resume,
            init_from=init_from,
            lr=0.0003 if lr is None else lr,
            save_latest=save_latest,
            replay_hashes=replay_hashes,
            **extra_gru,
        )
    else:
        train_collected(
            datasets[:-1],
            datasets[-1],
            names,
            test_path.name,
            checkpoint,
            device=backend,
            batch_size=batch_size or 256,
            fighter=fighters[0],
            lr=0.001 if lr is None else lr,
        )


def train_collected(
    training: list[ReplayPairs],
    holdout: ReplayPairs,
    train_names: list[str],
    holdout_name: str,
    checkpoint: Path,
    *,
    device: torch.device = torch.device("cpu"),
    batch_size: int = 256,
    fighter: str = "marth",
    lr: float = 0.001,
) -> None:
    val_x, val_y, val_previous, val_stage = holdout
    first_x, first_y, _, _ = training[0]
    windows = list(range(0, len(first_y), 128))
    start = max(
        windows,
        key=lambda i: torch.count_nonzero(first_y[i + 1 : i + 128] != first_y[i : i + 127])
        if i + 128 <= len(first_y)
        else 0,
    )
    tiny_x, tiny_y = first_x[start : start + 128], first_y[start : start + 128]
    tiny = fit(tiny_x, tiny_y, epochs=1200, lr=0.005)
    with torch.inference_mode():
        sanity = ((tiny(tiny_x) >= 0) == tiny_y.bool()).all(dim=1).float().mean().item()
    print(f"{len(tiny_y)}-tick overfit check (train only): {sanity:.1%} exact mask agreement")
    if sanity < 0.9:
        raise RuntimeError("Overfit check failed; inspect features and labels before training")

    x = torch.cat([obs for obs, _, _, _ in training])
    y = torch.cat([labels for _, labels, _, _ in training])
    print(f"Training on {len(y):,} pairs from {len(training)} sequences")
    model = fit(x.to(device), y.to(device), epochs=80, lr=lr, batch_size=batch_size)
    print(f"MLP: {OBS_DIM} -> 128 -> 128 -> {len(BITS)}; "
          f"{sum(p.numel() for p in model.parameters()):,} trainable parameters")
    with torch.inference_mode():
        predicted = (model(val_x.to(device)) >= 0).cpu().numpy()
    compare(predicted, val_previous, val_y.numpy().astype(bool))
    payload = {
        "weights": model.state_dict(),
        "bits": BITS.tolist(),
        "features": FEATURE_NAMES,
        "stage": val_stage,
        "train_replays": train_names,
        "holdout_replay": holdout_name,
    }
    if fighter != "marth":
        payload["fighters"] = [fighter]
    torch.save(payload, checkpoint)
    print(f"Saved {checkpoint}")


def play(
    checkpoint: Path,
    max_ticks: int,
    cpu_level: int,
    visible: bool,
    temperature: float = 0.0,
    seed: int = 0,
    *,
    stage: str | None = None,
    opponent: str = "lloyd",
    fighter: str | None = None,
) -> None:
    saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
    resolved_fighter = fighter or checkpoint_fighters(saved)[0]
    predict, stage, builder = _load_player(
        checkpoint,
        temperature,
        seed,
        stage=stage,
        opponent=opponent,
        fighter=resolved_fighter,
    )
    masks: Counter[int] = Counter()

    def policy(obs: np.ndarray) -> int:
        mask = predict(obs)
        masks[mask] += 1
        return mask

    env = SSF2Env(
        players={
            1: PolicyBot(resolved_fighter, policy, observation_builder=builder),
            2: CPU(opponent, cpu_level),
        },
        lockstep=True,
        lockstep_mode="render" if visible else "synchronous",
        stage=stage,
        step_timeout=10,
        lives=1,
        max_episode_frames=max_ticks,
    )
    try:
        _, info = env.reset()
        damage = [0.0, 0.0]
        closest = float("inf")
        for _ in range(max_ticks):
            _, _, done, capped, next_info = env.step()
            for i, slot in enumerate(("me", "opp")):
                damage[i] += max(0, next_info[slot]["damage"] - info[slot]["damage"])
            closest = min(closest, abs(next_info["me"]["x"] - next_info["opp"]["x"]))
            info = next_info
            if done or capped:
                break
        print(
            f"Live: {sum(masks.values()):,} ticks vs. {opponent.title()} CPU {cpu_level}; "
            f"stocks {resolved_fighter.title()}–{opponent.title()} {info['me']['stocks']}–{info['opp']['stocks']}; "
            f"damage taken {damage[0]:.1f}–{damage[1]:.1f}; closest horizontal gap {closest:.1f}"
        )
        print("Most-used masks:", ", ".join(f"{describe_mask(m)} ({n})" for m, n in masks.most_common(5)))
    finally:
        env.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    training = commands.add_parser("train")
    training.add_argument("train_replay", type=Path,
                          help="training .ssfrec file or directory of .ssfrec files")
    training.add_argument("holdout_replay", type=Path)
    training.add_argument("checkpoint", type=Path)
    training.add_argument("--fighter", dest="fighters", action="append", default=[],
                          help="target human fighter ID (default: marth; repeat or pass 'all' for multi-fighter)")
    training.add_argument("--player-name", dest="player_names", action="append", default=[],
                          help="restrict demonstrations to these in-file player tag(s) (case-insensitive; repeat or comma-separate)")
    training.add_argument("--device", choices=["auto", "cuda", "mps", "cpu"], default="auto")
    training.add_argument("--threads", type=int, default=1, help="PyTorch CPU threads")
    training.add_argument("--capture-workers", type=int, choices=range(1, len(WORKER_PORTS) + 1), default=1,
                          help="parallel AIR worker processes when capturing uncached replays (1-4)")
    training.add_argument("--version", dest="versions", action="append", default=[],
                          help="restrict training replays to this SSF2 version; repeat as needed")
    training.add_argument("--batch-size", type=int, help="windows (default 32) or MLP frames (256)")
    training.add_argument("--lr", type=float, help="Adam learning rate (default 0.0003 for recurrent, 0.001 for MLP)")
    training.add_argument("--amp", action="store_true", help="CUDA mixed precision for recurrent training")
    training.add_argument("--eval-every", type=int, default=1, help="epoch interval for best/W&B evaluation")
    training.add_argument("--save-latest", action="store_true", help="write resumable .latest snapshot each epoch")
    training.add_argument("--resume", type=Path, help="continue a .latest snapshot to --gru-epochs total")
    training.add_argument("--init-from", type=Path, help="initialize recurrent weights from a pretrained .pt/.best.pt checkpoint for fine-tuning")
    training.add_argument("--capture-only", action="store_true", help="populate cache and skip training")
    training.add_argument("--colab-zip", action="store_true", help="capture only and export to a new .zip instead of a checkpoint")
    training.add_argument("--gru-epochs", type=int, help="train a recurrent policy instead of the default MLP")
    training.add_argument("--tx-like", action="store_true", help="use Slippi-style TransformerLike blocks instead of GRU")
    training.add_argument("--hidden-size", type=int, default=256, help="recurrent width")
    training.add_argument("--layers", type=int, default=2, help="number of recurrent layers")
    training.add_argument("--save-best", action="store_true", help="also save lowest holdout BCE GRU")
    training.add_argument("--wandb-project", help="log GRU training to this W&B project")
    training.add_argument("--autoregressive", action="store_true", help="condition buttons on earlier same-tick choices")
    heads = training.add_mutually_exclusive_group()
    heads.add_argument("--residual-head", action="store_true", help="use residual autoregressive controller")
    heads.add_argument("--lstm-head", action="store_true", help="use a within-frame autoregressive LSTM")
    training.add_argument("--match-context", action="store_true", help="include stage and opponent identity")
    training.add_argument("--fixed-settings", action="store_true", help="condition on settings; predict only gameplay buttons")
    training.add_argument("--stateful", action="store_true", help="carry detached GRU memory across consecutive windows")
    training.add_argument("--mirror", action="store_true", help="add reflected examples on supported symmetric stages")
    training.add_argument("--geometry", action="store_true", help="add both fighters' distances from the main ledges")
    training.add_argument("--embed-moves", action="store_true",
                          help="include action states, animations, moves and animation frame numbers")
    training.add_argument("--embed-states", action="store_true",
                          help="learn embeddings of both fighters' action states (GRU only)")
    training.add_argument("--extra-train", type=Path, action="append", default=[],
                          help="additional training .ssfrec file or directory; repeat as needed")
    training.add_argument("--mixed-opponents", action="store_true",
                          help="allow other opponents and stages in training")
    training.add_argument("--cache-dir", type=Path,
                          help="reuse validated replay captures and save newly captured replays here")
    training.add_argument("--cache-only", action="store_true",
                          help="require every replay to be cached; never launch the game")
    live = commands.add_parser("play")
    live.add_argument("checkpoint", type=Path)
    live.add_argument("--stage", help="stage ID (default: holdout stage)")
    live.add_argument("--opponent", default="lloyd", help="CPU character ID")
    live.add_argument("--fighter", help="controlled character ID (default: checkpoint fighter)")
    live.add_argument("--temperature", type=float, default=0.0, help="0 thresholds; positive samples")
    live.add_argument("--seed", type=int, default=0, help="controller sampling seed")
    live.add_argument("--max-ticks", type=int, default=3600)
    live.add_argument("--cpu-level", type=int, choices=range(10), default=3)
    live.add_argument("--visible", action="store_true", help="render each stepped tick")
    args = parser.parse_args()
    try:
        if args.command == "train":
            if args.cache_only and args.cache_dir is None:
                parser.error("--cache-only requires --cache-dir")
            train(
                [args.train_replay, *args.extra_train],
                args.holdout_replay,
                args.checkpoint,
                mixed_opponents=args.mixed_opponents,
                cache_dir=args.cache_dir,
                cache_only=args.cache_only,
                gru_epochs=args.gru_epochs,
                embed_states=args.embed_states,
                autoregressive=args.autoregressive,
                match_context=args.match_context,
                fixed_settings=args.fixed_settings,
                stateful=args.stateful,
                mirror=args.mirror,
                geometry=args.geometry,
                embed_moves=args.embed_moves,
                wandb_project=args.wandb_project,
                hidden_size=args.hidden_size,
                layers=args.layers,
                save_best=args.save_best,
                residual_head=args.residual_head,
                tx_like=args.tx_like,
                lstm_head=args.lstm_head,
                device=args.device,
                threads=args.threads,
                batch_size=args.batch_size,
                amp=args.amp,
                eval_every=args.eval_every,
                resume=args.resume,
                init_from=args.init_from,
                lr=args.lr,
                save_latest=args.save_latest,
                capture_only=args.capture_only,
                colab_zip=args.colab_zip,
                versions=tuple(args.versions),
                capture_workers=args.capture_workers,
                fighters=tuple(args.fighters) if args.fighters else ("marth",),
                player_names=tuple(args.player_names),
            )
        else:
            if args.max_ticks < 1:
                parser.error("--max-ticks must be positive")
            play(
                args.checkpoint,
                args.max_ticks,
                args.cpu_level,
                args.visible,
                args.temperature,
                args.seed,
                stage=args.stage,
                opponent=args.opponent,
                fighter=args.fighter,
            )
    finally:
        stop_game()


if __name__ == "__main__":
    main()
