"""MLP and recurrent (GRU / TransformerLike) supervised policy training."""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import perf_counter

import numpy as np
import torch
from torch import nn

from ..game.controls import describe_mask
from .features import (
    BITS,
    EMBED_DIM,
    FEATURE_NAMES,
    GAMEPLAY_COLUMNS,
    GAME_BITS,
    LEGACY_FEATURE_NAMES,
    LEGACY_MOVE_FEATURES,
    LEGACY_OBS_DIM,
    LEGACY_STATE_FEATURES,
    MIRROR_STAGES,
    MOVE_FEATURES,
    OBS_DIM,
    ReplayPairs,
    STATE_FEATURES,
    compare,
    controller_profile,
    holdout_metrics,
    ledge_features,
    match_features,
    match_vocab,
    mirror_replay,
    platform_features,
    tracking_run,
)
from .models import (
    GRUPolicy,
    LazyWindowStore,
    make_model,
    recurrent_batches,
    sequence_inputs,
    sequence_windows,
)
from .shards import ShardReader


def fit(
    x: torch.Tensor,
    y: torch.Tensor,
    epochs: int,
    lr: float,
    batch_size: int = 256,
) -> nn.Sequential:
    model = make_model(y.shape[1], x.shape[1]).to(x.device)
    optimizer = torch.optim.Adam(model.parameters(), lr=lr)
    loss_fn = nn.BCEWithLogitsLoss()
    for _ in range(epochs):
        for batch in torch.randperm(len(x), device=x.device).split(batch_size):
            optimizer.zero_grad()
            loss_fn(model(x[batch]), y[batch]).backward()
            optimizer.step()
    return model.eval()


def train_gru(
    training: list[ReplayPairs] | ShardReader,
    holdout: ReplayPairs,
    train_names: list[str],
    holdout_name: str,
    checkpoint: Path,
    epochs: int,
    *,
    autoregressive: bool = False,
    opponents: list[str] | None = None,
    fixed_settings: bool = False,
    stateful: bool = False,
    mirror: bool = False,
    geometry: bool = False,
    platforms: bool = False,
    motion_vocab: dict[str, int] | None = None,
    wandb_project: str | None = None,
    hidden_size: int = 256,
    layers: int = 2,
    embed_dim: int = EMBED_DIM,
    save_best: bool = False,
    residual_head: bool = False,
    tx_like: bool = False,
    lstm_head: bool = False,
    device: torch.device = torch.device("cpu"),
    batch_size: int = 32,
    amp: bool = False,
    eval_every: int = 1,
    resume: Path | None = None,
    init_from: Path | None = None,
    lr: float = 0.0003,
    save_latest: bool = False,
    replay_hashes: tuple[str, ...] = (),
    fighters: list[str] | None = None,
    primary_fighter: str = "marth",
    validation_match: tuple[str, str] = ("marth", "lloyd"),
    versions: list[str | None] | None = None,
    holdout_version: str | None = None,
    version_context: bool = False,
    observation_mask: list[int] | None = None,
) -> None:
    if lr <= 0 or not np.isfinite(lr):
        raise ValueError("Learning rate must be finite and positive")
    if resume is not None and init_from is not None:
        raise ValueError("--resume and --init-from are mutually exclusive")
    if not training:
        raise ValueError("Expected at least one training sequence")
    init_payload = (
        torch.load(init_from, map_location="cpu", weights_only=True)
        if init_from is not None
        else None
    )
    if init_payload is not None and "weights" not in init_payload:
        raise ValueError(f"{init_from}: expected a saved BC checkpoint with 'weights'")
    architecture = "tx_like" if tx_like else "gru"
    autoregressive = autoregressive or residual_head or lstm_head
    original_count = len(training)
    if fighters is not None and (opponents is None or len(fighters) != original_count):
        raise ValueError("Each fighter needs a matching opponent and training sequence")
    if versions is not None and len(versions) != original_count:
        raise ValueError("Each training sequence needs a matching version entry")
    base_stages = (
        list(training.stages)
        if isinstance(training, ShardReader)
        else [p[3] for p in training]
    )
    extra_mirror_indices: list[int] = []
    mirrored_opponents = opponents
    mirrored_fighters = fighters
    mirrored_versions = versions
    if mirror:
        extra_mirror_indices = [i for i, st in enumerate(base_stages) if st in MIRROR_STAGES]
        if not extra_mirror_indices:
            raise ValueError("No training replay supports mirroring")
        if mirrored_opponents is not None:
            mirrored_opponents = mirrored_opponents + [mirrored_opponents[i] for i in extra_mirror_indices]
        if mirrored_fighters is not None:
            mirrored_fighters = mirrored_fighters + [mirrored_fighters[i] for i in extra_mirror_indices]
        if mirrored_versions is not None:
            mirrored_versions = mirrored_versions + [mirrored_versions[i] for i in extra_mirror_indices]
        print(f"Mirrored {len(extra_mirror_indices)} of {original_count} training replays")
    vocab = contexts = val_context = None
    old_vocab = init_payload.get("match_vocab") if init_payload is not None else None
    if mirrored_opponents is not None:
        all_stages = base_stages + [base_stages[i] for i in extra_mirror_indices]
        matches = list(zip(all_stages, mirrored_opponents, strict=True))
        vocab = match_vocab(matches)
        if mirrored_fighters is not None:
            vocab["fighters"] = sorted(set(mirrored_fighters))
        if version_context and mirrored_versions is not None:
            vocab["versions"] = sorted({v for v in mirrored_versions if v})
        if isinstance(old_vocab, dict):
            vocab["stages"] = sorted(set(old_vocab.get("stages", [])) | set(vocab["stages"]))
            vocab["opponents"] = sorted(set(old_vocab.get("opponents", [])) | set(vocab["opponents"]))
            if "fighters" in old_vocab or "fighters" in vocab:
                vocab["fighters"] = sorted(
                    set(old_vocab.get("fighters", [])) | set(vocab.get("fighters", []))
                )
            if "versions" in old_vocab or "versions" in vocab:
                vocab["versions"] = sorted(
                    set(old_vocab.get("versions", [])) | set(vocab.get("versions", []))
                )
        contexts = [
            match_features(
                vocab,
                *match,
                mirrored_fighters[i] if mirrored_fighters else primary_fighter,
                mirrored_versions[i] if mirrored_versions is not None else None,
            )
            for i, match in enumerate(matches)
        ]
        val_context = match_features(
            vocab,
            holdout[3],
            validation_match[1],
            validation_match[0],
            holdout_version,
        )
    profile = None
    if fixed_settings:
        if isinstance(training, ShardReader) and training.fixed_settings_profile is not None:
            profile = training.fixed_settings_profile
        elif isinstance(training, ShardReader):
            counts: Counter[int] = Counter()
            for idx in range(original_count):
                s_len = training.seq_len(idx)
                sx, sy_bool, sprev = training.slice_window(idx, 0, s_len)
                counts[controller_profile((sx, sy_bool.float(), sprev, base_stages[idx]))] += s_len
            profile = counts.most_common(1)[0][0]
        else:
            counts = Counter()
            for pairs in training[:original_count]:
                p_x, p_y, p_prev, p_st = pairs
                p_y_f = p_y.float() if p_y.dtype == torch.bool else p_y
                counts[controller_profile((p_x, p_y_f, p_prev, p_st))] += len(p_x)
            profile = counts.most_common(1)[0][0]
        hx0, hy0, hprev0, hst0 = holdout
        controller_profile((hx0, hy0.float() if hy0.dtype == torch.bool else hy0, hprev0, hst0))
        print(f"Fixed playback settings: {describe_mask(profile) or 'none'}")
    raw_width = (
        training.raw_x_dim
        if isinstance(training, ShardReader)
        else training[0][0].shape[1]
    )
    is_legacy_v1 = raw_width in (
        LEGACY_OBS_DIM,
        len(LEGACY_STATE_FEATURES),
        len(LEGACY_MOVE_FEATURES),
    )
    obs_dim = LEGACY_OBS_DIM if is_legacy_v1 else OBS_DIM
    state_feats = LEGACY_STATE_FEATURES if is_legacy_v1 else STATE_FEATURES
    move_feats = LEGACY_MOVE_FEATURES if is_legacy_v1 else MOVE_FEATURES
    base_feats = LEGACY_FEATURE_NAMES if is_legacy_v1 else FEATURE_NAMES
    embed_states = raw_width in (len(state_feats), len(move_feats))
    if (raw_width == len(move_feats)) != (motion_vocab is not None):
        raise ValueError("Motion features and vocabulary must be provided together")
    if geometry:
        hx, hy, hprev, hstage = holdout
        holdout = torch.cat((hx, ledge_features(hx, hstage, holdout_version)), dim=-1), hy, hprev, hstage
    if platforms:
        hx, hy, hprev, hstage = holdout
        holdout = torch.cat((hx, platform_features(hx, hstage, holdout_version)), dim=-1), hy, hprev, hstage
    length = 80
    store = LazyWindowStore(
        training,
        length=length,
        mirror=mirror,
        geometry=geometry,
        platforms=platforms,
        versions=versions,
        contexts=contexts,
        gameplay_only=fixed_settings,
    )
    lengths = store.lengths
    seq_count = store.seq_count
    pin = device.type == "cuda"
    model = GRUPolicy(
        embed_states,
        autoregressive=autoregressive,
        fixed_settings=fixed_settings,
        hidden_size=hidden_size,
        layers=layers,
        motion_size=len(motion_vocab) + 1 if motion_vocab else 0,
        geometry=geometry,
        platforms=platforms,
        residual_head=residual_head,
        tx_like=tx_like,
        lstm_head=lstm_head,
        embed_dim=embed_dim,
        context_dim=0 if val_context is None else val_context.numel(),
        obs_dim=obs_dim,
    )
    model.to(device)
    if init_payload is not None:
        init_weights = dict(init_payload["weights"])
        first_key = "tx.encoder.weight" if tx_like else "gru.weight_ih_l0"
        target_w = model.state_dict()[first_key]
        if (
            first_key in init_weights
            and init_weights[first_key].shape != target_w.shape
            and isinstance(old_vocab, dict)
            and vocab is not None
        ):
            old_w = init_weights[first_key]
            base_cols = model.previous_start + model.input_bits_count
            old_keys = (
                [("s", s) for s in old_vocab.get("stages", [])]
                + [("o", c) for c in old_vocab.get("opponents", [])]
                + [("f", c) for c in old_vocab.get("fighters", [])]
                + [("v", v) for v in old_vocab.get("versions", [])]
            )
            new_keys = (
                [("s", s) for s in vocab.get("stages", [])]
                + [("o", c) for c in vocab.get("opponents", [])]
                + [("f", c) for c in vocab.get("fighters", [])]
                + [("v", v) for v in vocab.get("versions", [])]
            )
            if old_w.shape[1] == base_cols + len(old_keys) and target_w.shape[1] == base_cols + len(new_keys):
                adapted = torch.zeros_like(target_w, device=old_w.device)
                adapted[:, :base_cols] = old_w[:, :base_cols]
                old_index = {key: idx for idx, key in enumerate(old_keys)}
                for new_idx, key in enumerate(new_keys):
                    if key in old_index:
                        adapted[:, base_cols + new_idx] = old_w[:, base_cols + old_index[key]]
                init_weights[first_key] = adapted
        old_motion_vocab = init_payload.get("motion_vocab")
        if (
            model.motion_embedding is not None
            and "motion_embedding.weight" in init_weights
            and isinstance(old_motion_vocab, dict)
            and motion_vocab is not None
            and old_motion_vocab != motion_vocab
        ):
            old_m = init_weights["motion_embedding.weight"]
            target_m = model.motion_embedding.weight.detach().to(old_m.device)
            adapted_m = target_m.clone()
            adapted_m[0] = old_m[0]
            for label, new_id in motion_vocab.items():
                old_id = old_motion_vocab.get(label)
                if old_id is not None and 0 <= old_id < len(old_m) and 0 <= new_id < len(adapted_m):
                    adapted_m[new_id] = old_m[old_id]
            init_weights["motion_embedding.weight"] = adapted_m
        model.load_state_dict(init_weights)
        print(f"Initialized weights from {init_from}")
    optimizer = torch.optim.Adam(model.parameters(), lr=lr)
    scaler = torch.amp.GradScaler("cuda") if amp else None
    loss_fn = nn.BCEWithLogitsLoss()
    count = store.total_pairs
    print(f"{architecture.upper()}: {sum(p.numel() for p in model.parameters()):,} parameters; "
          f"{count:,} pairs from {seq_count} sequences")

    pad_batch = batch_size if device.type == "mps" else None
    use_prefetch = device.type in ("cuda", "mps")

    def _iter_prepared_batches(plan: list[tuple[torch.Tensor, list[int] | None]]):
        if not use_prefetch or len(plan) <= 1:
            for batch, lanes in plan:
                yield store.fetch_raw(batch, pad_to=pad_batch, pin=pin), lanes
            return

        q: Queue[object] = Queue(maxsize=2)
        stop_evt = Event()
        sentinel = object()

        def _producer() -> None:
            try:
                for batch, lanes in plan:
                    if stop_evt.is_set():
                        return
                    raw = store.fetch_raw(batch, pad_to=pad_batch, pin=pin)
                    while not stop_evt.is_set():
                        try:
                            q.put((raw, lanes), timeout=0.05)
                            break
                        except Full:
                            continue
            except BaseException as exc:
                while not stop_evt.is_set():
                    try:
                        q.put(exc, timeout=0.05)
                        break
                    except Full:
                        continue
            finally:
                while not stop_evt.is_set():
                    try:
                        q.put(sentinel, timeout=0.05)
                        break
                    except Full:
                        continue

        worker = Thread(target=_producer, daemon=True, name="ssf2-bc-prefetch")
        worker.start()
        try:
            while True:
                item = q.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item  # type: ignore[misc]
        finally:
            stop_evt.set()
            while True:
                try:
                    q.get_nowait()
                except Empty:
                    break
            worker.join(timeout=1.0)

    def train_epoch() -> float:
        model.train()
        total = torch.zeros((), device=device)
        hidden = None
        plan = (
            list(recurrent_batches(lengths, batch_size))
            if stateful
            else [(batch, None) for batch in torch.randperm(len(store)).split(batch_size)]
        )
        for raw_pack, lanes in _iter_prepared_batches(plan):
            optimizer.zero_grad(set_to_none=True)
            xb, labels, mask = store.transform_batch(raw_pack, device=device, non_blocking=pin)
            bsz = xb.shape[0]
            if lanes is None or hidden is None:
                carry = None
            elif len(lanes) == hidden.shape[1] == bsz and all(src in (idx, -1) for idx, src in enumerate(lanes)):
                carry = hidden.detach()
                reset_cols = [idx for idx, src in enumerate(lanes) if src < 0]
                if reset_cols:
                    carry = carry.clone()
                    carry[:, reset_cols] = 0
            else:
                carry = hidden.new_zeros((hidden.shape[0], bsz, hidden.shape[2]))
                valid_pairs = [(dst, src) for dst, src in enumerate(lanes) if src >= 0]
                if valid_pairs:
                    dst_idx = [p[0] for p in valid_pairs]
                    src_idx = [p[1] for p in valid_pairs]
                    carry[:, dst_idx] = hidden[:, src_idx].detach()
            with torch.autocast("cuda") if amp else nullcontext():
                logits, hidden = model(xb, carry)
                if model.dependencies is not None:
                    logits = model.dependencies(logits, labels)
                losses = nn.functional.binary_cross_entropy_with_logits(
                    logits, labels, reduction="none"
                )
                summed = (losses.mean(-1) * mask).sum()
                loss = summed / mask.sum()
            if scaler is None:
                loss.backward()
                nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
                optimizer.step()
            else:
                scaler.scale(loss).backward()
                scaler.unscale_(optimizer)
                nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                scaler.step(optimizer)
                scaler.update()
            total += summed.detach()
        return total.item() / count

    config = dict(
        architecture=architecture,
        hidden_size=hidden_size,
        layers=layers,
        epochs=epochs,
        seed=torch.initial_seed(),
        parameters=sum(p.numel() for p in model.parameters()),
        pairs=count,
        train_replays=len(train_names),
        sequences=seq_count,
        unroll=length,
        batch_size=batch_size,
        amp=amp,
        learning_rate=optimizer.param_groups[0]["lr"],
        embed_states=embed_states,
        embed_moves=bool(motion_vocab),
        match_context=bool(vocab),
        autoregressive=autoregressive,
        residual_head=residual_head,
        lstm_head=lstm_head,
        mirror_stages=sorted(MIRROR_STAGES) if mirror else [],
        fixed_settings=fixed_settings,
        stateful=stateful,
        mirror=mirror,
        geometry=geometry,
    )
    if platforms:
        config["platforms"] = True
    if version_context:
        config["version_context"] = True
    if embed_dim != EMBED_DIM:
        config["embed_dim"] = embed_dim
    actual = holdout[1].numpy().astype(bool)
    val_targets = holdout[1][:, GAMEPLAY_COLUMNS] if fixed_settings else holdout[1]
    val_targets = val_targets.to(device)
    val_inputs = sequence_inputs(holdout, val_context).unsqueeze(0).to(device)
    best_loss = float("inf")
    best_path = checkpoint.with_name(f"{checkpoint.stem}.best{checkpoint.suffix}")
    latest_path = checkpoint.with_name(f"{checkpoint.stem}.latest{checkpoint.suffix}")
    signature = {k: v for k, v in config.items() if k != "epochs"}
    signature.update(
        replays=replay_hashes,
        names=train_names,
        holdout=holdout_name,
        vocab=vocab,
        motions=motion_vocab,
    )
    if lr != 0.0003:
        signature["lr"] = lr
    if fighters is not None or observation_mask is not None or primary_fighter != "marth":
        signature.update(
            fighters=fighters,
            primary_fighter=primary_fighter,
            validation_match=validation_match,
            observation_mask=observation_mask,
        )
    if versions is not None or holdout_version is not None or version_context:
        signature.update(
            versions=versions,
            holdout_version=holdout_version,
            version_context=version_context,
        )
    start = 1
    if resume is not None:
        state = torch.load(resume, map_location="cpu", weights_only=True)
        if state.get("signature") != signature:
            raise ValueError(
                "Resume requires a matching .latest checkpoint, replay order and training settings"
            )
        start = state["epoch"] + 1
        if start > epochs:
            raise ValueError("--gru-epochs must exceed the last completed epoch")
        model.load_state_dict(state["weights"])
        optimizer.load_state_dict(state["optimizer"])
        if scaler is not None:
            scaler.load_state_dict(state["scaler"])
        best_loss = state["best_loss"]
        torch.set_rng_state(state["rng"])
        del state

    def snapshot(epoch: int) -> None:
        if save_latest or resume is not None:
            temp = latest_path.with_suffix(latest_path.suffix + ".tmp")
            snap = dict(
                signature=signature,
                epoch=epoch,
                weights=model.state_dict(),
                optimizer=optimizer.state_dict(),
                rng=torch.get_rng_state(),
                scaler=scaler.state_dict() if scaler else None,
                best_loss=best_loss,
                settings_mask=profile,
                stage=holdout[3],
            )
            torch.save(snap, temp)
            temp.replace(latest_path)

    saved_fighters = (
        sorted(set(fighters))
        if fighters is not None
        else ([primary_fighter] if primary_fighter != "marth" else None)
    )

    def save(path: Path, epoch: int, bce: float) -> None:
        payload = {
            "architecture": architecture,
            "epochs": epoch,
            "weights": model.state_dict(),
            "holdout_bce": bce,
            "hidden_size": hidden_size,
            "layers": layers,
            "autoregressive": autoregressive,
            "residual_head": residual_head,
            "match_vocab": vocab,
            "lstm_head": lstm_head,
            "mirror_stages": config["mirror_stages"],
            "features": (
                move_feats
                if motion_vocab
                else state_feats
                if embed_states
                else base_feats
            ),
            "motion_vocab": motion_vocab,
            "bits": (GAME_BITS if fixed_settings else BITS).tolist(),
            "stage": holdout[3],
            "settings_mask": profile,
            "stateful": stateful,
            "mirror": mirror,
            "geometry": geometry,
            "train_replays": train_names,
            "holdout_replay": holdout_name,
            "observation_mask": observation_mask,
        }
        if platforms:
            payload["platforms"] = True
        if embed_dim != EMBED_DIM:
            payload["embed_dim"] = embed_dim
        if saved_fighters is not None:
            payload["fighters"] = saved_fighters
        if holdout_version is not None and (version_context or (vocab and "versions" in vocab)):
            payload["game_version"] = holdout_version
        torch.save(payload, path)

    with tracking_run(wandb_project, config) as run:
        for epoch in range(start, epochs + 1):
            before = perf_counter()
            loss = train_epoch()
            elapsed = perf_counter() - before
            print(
                f"Epoch {epoch}/{epochs}: BCE {loss:.5f} | {elapsed:.2f}s | "
                f"{count / elapsed:,.0f} pairs/s",
                flush=True,
            )
            if epoch != epochs and (epoch % eval_every or (run is None and not save_best)):
                if run is not None:
                    run.log({"epoch": epoch, "train/bce": loss})
                snapshot(epoch)
                continue
            model.eval()
            with torch.inference_mode():
                logits, _ = model(val_inputs)
                predicted = model.generate(logits[0]).bool().cpu().numpy()
                if fixed_settings:
                    full = holdout[2].copy()
                    full[:, GAMEPLAY_COLUMNS] = predicted
                    predicted = full
                teacher = logits[0]
                if model.dependencies is not None:
                    teacher = model.dependencies(teacher, val_targets)
                bce = loss_fn(teacher, val_targets).item()
                if not np.isfinite(bce):
                    raise ValueError(f"Nonfinite holdout loss at epoch {epoch}")
                if save_best and bce < best_loss:
                    best_loss = bce
                    save(best_path, epoch, bce)
                    print(f"Best holdout BCE {bce:.5f} at epoch {epoch}: {best_path}")
                if run is not None:
                    run.log(
                        {
                            "epoch": epoch,
                            "train/bce": loss,
                            "holdout/bce": bce,
                            **holdout_metrics(predicted, holdout[2], actual),
                        }
                    )
                if epoch == epochs:
                    print("Holdout with human input history, deterministic threshold:")
                    compare(predicted, holdout[2], actual)
                    save(checkpoint, epoch, bce)
            if device.type == "mps":
                torch.mps.empty_cache()
            snapshot(epoch)
    print(f"Saved {checkpoint}")
