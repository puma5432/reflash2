"""MLP and recurrent (GRU / TransformerLike) supervised policy training."""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter

import numpy as np
import torch
from torch import nn

from ..game.controls import describe_mask
from .features import (
    BITS,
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
    training: list[ReplayPairs],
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
    motion_vocab: dict[str, int] | None = None,
    wandb_project: str | None = None,
    hidden_size: int = 256,
    layers: int = 2,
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
    observation_mask: list[int] | None = None,
) -> None:
    if lr <= 0 or not np.isfinite(lr):
        raise ValueError("Learning rate must be finite and positive")
    if resume is not None and init_from is not None:
        raise ValueError("--resume and --init-from are mutually exclusive")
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
    extra_mirror_indices: list[int] = []
    if mirror:
        extra_mirror_indices = [i for i, p in enumerate(training) if p[3] in MIRROR_STAGES]
        if not extra_mirror_indices:
            raise ValueError("No training replay supports mirroring")
        if opponents is not None:
            opponents = opponents + [opponents[i] for i in extra_mirror_indices]
        if fighters is not None:
            fighters = fighters + [fighters[i] for i in extra_mirror_indices]
        print(f"Mirrored {len(extra_mirror_indices)} of {original_count} training replays")
    vocab = contexts = val_context = None
    old_vocab = init_payload.get("match_vocab") if init_payload is not None else None
    if opponents is not None:
        all_stages = [p[3] for p in training] + [training[i][3] for i in extra_mirror_indices]
        matches = list(zip(all_stages, opponents, strict=True))
        vocab = match_vocab(matches)
        if fighters is not None:
            vocab["fighters"] = sorted(set(fighters))
        if isinstance(old_vocab, dict):
            vocab["stages"] = sorted(set(old_vocab.get("stages", [])) | set(vocab["stages"]))
            vocab["opponents"] = sorted(set(old_vocab.get("opponents", [])) | set(vocab["opponents"]))
            if "fighters" in old_vocab or "fighters" in vocab:
                vocab["fighters"] = sorted(
                    set(old_vocab.get("fighters", [])) | set(vocab.get("fighters", []))
                )
        contexts = [
            match_features(vocab, *match, fighters[i] if fighters else primary_fighter)
            for i, match in enumerate(matches)
        ]
        val_context = match_features(vocab, holdout[3], validation_match[1], validation_match[0])
    profile = None
    if fixed_settings:
        counts: Counter[int] = Counter()
        for pairs in training[:original_count]:
            counts[controller_profile(pairs)] += len(pairs[0])
        profile = counts.most_common(1)[0][0]
        controller_profile(holdout)
        print(f"Fixed playback settings: {describe_mask(profile) or 'none'}")
    raw_width = training[0][0].shape[1]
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
        holdout = torch.cat((hx, ledge_features(hx, hstage)), dim=-1), hy, hprev, hstage
    length = 80
    store = LazyWindowStore(
        training,
        length=length,
        mirror=mirror,
        geometry=geometry,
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
        residual_head=residual_head,
        tx_like=tx_like,
        lstm_head=lstm_head,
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
            )
            new_keys = (
                [("s", s) for s in vocab.get("stages", [])]
                + [("o", c) for c in vocab.get("opponents", [])]
                + [("f", c) for c in vocab.get("fighters", [])]
            )
            if old_w.shape[1] == base_cols + len(old_keys) and target_w.shape[1] == base_cols + len(new_keys):
                adapted = torch.zeros_like(target_w, device=old_w.device)
                adapted[:, :base_cols] = old_w[:, :base_cols]
                old_index = {key: idx for idx, key in enumerate(old_keys)}
                for new_idx, key in enumerate(new_keys):
                    if key in old_index:
                        adapted[:, base_cols + new_idx] = old_w[:, base_cols + old_index[key]]
                init_weights[first_key] = adapted
        model.load_state_dict(init_weights)
        print(f"Initialized weights from {init_from}")
    optimizer = torch.optim.Adam(model.parameters(), lr=lr)
    scaler = torch.amp.GradScaler("cuda") if amp else None
    loss_fn = nn.BCEWithLogitsLoss()
    count = store.total_pairs
    print(f"{architecture.upper()}: {sum(p.numel() for p in model.parameters()):,} parameters; "
          f"{count:,} pairs from {seq_count} sequences")

    def train_epoch() -> float:
        model.train()
        total = torch.zeros((), device=device)
        hidden = None
        batches = (
            recurrent_batches(lengths, batch_size)
            if stateful
            else ((batch, None) for batch in torch.randperm(len(store)).split(batch_size))
        )
        for batch, lanes in batches:
            optimizer.zero_grad()
            carry = None if lanes is None or hidden is None else hidden[:, lanes].detach()
            xb_cpu, labels_cpu, mask_cpu = store.fetch(batch)
            if pin:
                xb_cpu = xb_cpu.pin_memory()
                labels_cpu = labels_cpu.pin_memory()
                mask_cpu = mask_cpu.pin_memory()
            xb = xb_cpu.to(device, non_blocking=pin)
            labels = labels_cpu.to(device, non_blocking=pin)
            mask = mask_cpu.to(device, non_blocking=pin)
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
            torch.save(
                dict(
                    signature=signature,
                    epoch=epoch,
                    weights=model.state_dict(),
                    optimizer=optimizer.state_dict(),
                    rng=torch.get_rng_state(),
                    scaler=scaler.state_dict() if scaler else None,
                    best_loss=best_loss,
                ),
                temp,
            )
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
        if saved_fighters is not None:
            payload["fighters"] = saved_fighters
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
            snapshot(epoch)
    print(f"Saved {checkpoint}")
