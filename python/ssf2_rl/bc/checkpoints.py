"""Checkpoint restoration and live PolicyBot player builders."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import torch
from torch import nn

from ..policy.bots.policy import PolicyBot
from ..policy.observation import build_obs
from .features import (
    BITS,
    EMBED_DIM,
    FEATURE_NAMES,
    GAMEPLAY_COLUMNS,
    GAME_BITS,
    LEDGES,
    LEGACY_19_BITS,
    LEGACY_BITS,
    LEGACY_FEATURE_NAMES,
    LEGACY_GAMEPLAY_COLUMNS,
    LEGACY_GAME_BITS,
    LEGACY_MOVE_FEATURES,
    LEGACY_OBS_DIM,
    LEGACY_STATE_FEATURES,
    MOVE_FEATURES,
    OBS_DIM,
    PLATFORMS,
    SETTING_BITS,
    STATE_FEATURES,
    bc_observation,
    features,
    ledge_features,
    legacy_state_observation,
    match_features,
    motion_ids,
    motion_row,
    platform_features,
    state_observation,
    unclip_positions,
)
from .models import GRUPolicy, choose, make_model
from .registry import fallback_signature, resolve_checkpoint


def coerce_checkpoint_payload(saved: dict) -> dict:
    """Convert a resumable ``.latest.pt`` snapshot into a playable inference checkpoint dict if needed."""
    if "features" in saved or "signature" not in saved or "weights" not in saved:
        return saved
    sig = saved["signature"]
    obs_dim_hint = len(sig.get("observation_mask") or ())
    is_v1 = obs_dim_hint == LEGACY_OBS_DIM
    move_vocab = sig.get("motions")
    if move_vocab:
        feats = LEGACY_MOVE_FEATURES if is_v1 else MOVE_FEATURES
    elif sig.get("embed_states"):
        feats = LEGACY_STATE_FEATURES if is_v1 else STATE_FEATURES
    else:
        feats = LEGACY_FEATURE_NAMES if is_v1 else FEATURE_NAMES
    fixed = bool(sig.get("fixed_settings"))
    profile = saved.get("settings_mask", 0 if fixed else None)
    vocab = sig.get("vocab")
    stages = (vocab or {}).get("stages") or []
    stage = saved.get("stage") or ("battlefield" if "battlefield" in stages else (stages[0] if stages else "battlefield"))
    best_loss = saved.get("best_loss")
    bce = float(best_loss) if isinstance(best_loss, (int, float)) and np.isfinite(best_loss) else None
    payload: dict = {
        "architecture": sig["architecture"],
        "epochs": saved.get("epoch"),
        "weights": saved["weights"],
        "holdout_bce": bce,
        "hidden_size": sig.get("hidden_size", 256),
        "layers": sig.get("layers", 2),
        "autoregressive": sig.get("autoregressive", False),
        "residual_head": sig.get("residual_head", False),
        "match_vocab": vocab,
        "lstm_head": sig.get("lstm_head", False),
        "mirror_stages": sig.get("mirror_stages", []),
        "features": feats,
        "motion_vocab": move_vocab,
        "bits": (GAME_BITS if fixed else BITS).tolist(),
        "stage": stage,
        "settings_mask": profile,
        "stateful": sig.get("stateful", False),
        "mirror": sig.get("mirror", False),
        "geometry": sig.get("geometry", False),
        "train_replays": sig.get("names", []),
        "holdout_replay": sig.get("holdout", ""),
        "observation_mask": sig.get("observation_mask"),
    }
    if sig.get("platforms"):
        payload["platforms"] = True
    if sig.get("embed_dim", EMBED_DIM) != EMBED_DIM:
        payload["embed_dim"] = sig["embed_dim"]
    sig_fighters = sig.get("fighters")
    primary = sig.get("primary_fighter", "marth")
    if sig_fighters is not None:
        payload["fighters"] = sorted(set(sig_fighters))
    elif primary != "marth":
        payload["fighters"] = [primary]
    holdout_ver = sig.get("holdout_version")
    if holdout_ver is not None and (sig.get("version_context") or (vocab and "versions" in vocab)):
        payload["game_version"] = holdout_ver
    return payload


def checkpoint_fighters(saved: dict) -> list[str]:
    saved = coerce_checkpoint_payload(saved)
    if saved.get("fighters"):
        return list(saved["fighters"])
    vocab_fighters = (saved.get("match_vocab") or {}).get("fighters")
    if vocab_fighters:
        return list(vocab_fighters)
    if saved.get("fighter"):
        return [str(saved["fighter"])]
    return ["marth"]


def restore_model(
    saved: dict,
    stage: str | None,
    opponent: str,
    fighter: str | None = None,
    *,
    game_version: str | None = None,
):
    saved = coerce_checkpoint_payload(saved)
    saved_features = saved["features"]
    is_legacy_v1 = saved_features in (
        LEGACY_FEATURE_NAMES,
        LEGACY_STATE_FEATURES,
        LEGACY_MOVE_FEATURES,
    )
    obs_dim = LEGACY_OBS_DIM if is_legacy_v1 else OBS_DIM
    state_feats = LEGACY_STATE_FEATURES if is_legacy_v1 else STATE_FEATURES
    move_feats = LEGACY_MOVE_FEATURES if is_legacy_v1 else MOVE_FEATURES
    base_feats = LEGACY_FEATURE_NAMES if is_legacy_v1 else FEATURE_NAMES
    embed_states = saved_features in (state_feats, move_feats)
    motion_vocab = saved.get("motion_vocab")
    if (saved_features == move_feats) != (motion_vocab is not None):
        raise ValueError("Checkpoint motion layout and vocabulary disagree")
    if motion_vocab is not None and (
        motion_vocab.get("") != 1
        or sorted(motion_vocab.values()) != list(range(1, len(motion_vocab) + 1))
    ):
        raise ValueError("Invalid checkpoint motion vocabulary")
    profile = saved.get("settings_mask")
    fixed = profile is not None
    architecture = saved.get("architecture", "mlp")
    recurrent = architecture in ("gru", "tx_like")
    if fixed and (
        type(profile) is not int or profile & ~int(SETTING_BITS.sum()) or not recurrent
    ):
        raise ValueError("Invalid fixed controller profile")
    layouts = (
        (GAME_BITS.tolist(), LEGACY_GAME_BITS.tolist())
        if fixed
        else (BITS.tolist(), LEGACY_19_BITS.tolist(), LEGACY_BITS)
    )
    if saved["bits"] not in layouts or not (embed_states or saved_features == base_feats):
        raise ValueError("Checkpoint uses an unsupported action or observation layout")
    output_bits = np.asarray(saved["bits"], dtype=np.int64)
    stage = stage if stage is not None else saved["stage"]
    geometry = saved.get("geometry", False)
    platforms = saved.get("platforms", False)
    if geometry and stage not in LEDGES:
        raise ValueError(f"No measured ledges for {stage}")
    if platforms and stage not in PLATFORMS:
        raise ValueError(f"No measured platforms for {stage}")
    trained_fighters = checkpoint_fighters(saved)
    resolved_fighter = trained_fighters[0] if fighter is None else fighter
    if resolved_fighter not in trained_fighters:
        raise ValueError(f"Checkpoint was not trained to play {resolved_fighter}")
    resolved_version = game_version if game_version is not None else saved.get("game_version")
    vocab = saved.get("match_vocab")
    context = (
        match_features(vocab, stage, opponent, resolved_fighter, resolved_version)
        if vocab is not None
        else torch.empty(0)
    )
    uses_legacy_19 = saved["bits"] in (LEGACY_GAME_BITS.tolist(), LEGACY_19_BITS.tolist())
    input_bits = LEGACY_19_BITS if uses_legacy_19 else BITS
    if recurrent and (fixed or saved["bits"] in (BITS.tolist(), LEGACY_19_BITS.tolist())):
        model = GRUPolicy(
            embed_states,
            autoregressive=saved.get("autoregressive", False),
            tx_like=architecture == "tx_like",
            hidden_size=saved.get("hidden_size", 256),
            layers=saved.get("layers", 2),
            motion_size=len(motion_vocab) + 1 if motion_vocab else 0,
            geometry=geometry,
            platforms=platforms,
            residual_head=saved.get("residual_head", False),
            lstm_head=saved.get("lstm_head", False),
            embed_dim=saved.get("embed_dim", EMBED_DIM),
            context_dim=context.numel(),
            fixed_settings=fixed,
            input_bits=input_bits,
            obs_dim=obs_dim,
        )
    elif architecture == "mlp" and not embed_states:
        model = make_model(len(output_bits), obs_dim)
    else:
        raise ValueError("Unsupported checkpoint architecture or button layout")
    model.eval()
    model.load_state_dict(saved["weights"])
    return model, context, stage


def make_player(
    saved: dict,
    model: nn.Module,
    context: torch.Tensor,
    stage: str,
    temperature: float,
    seed: int,
    *,
    trajectory: list[tuple[torch.Tensor, torch.Tensor]] | None = None,
    game_version: str | None = None,
):
    saved = coerce_checkpoint_payload(saved)
    profile = saved.get("settings_mask")
    fixed = profile is not None
    output_bits = np.asarray(saved["bits"], dtype=np.int64)
    uses_legacy_19 = saved["bits"] in (LEGACY_GAME_BITS.tolist(), LEGACY_19_BITS.tolist())
    input_bits = LEGACY_19_BITS if uses_legacy_19 else BITS
    gameplay_cols = LEGACY_GAMEPLAY_COLUMNS if uses_legacy_19 else GAMEPLAY_COLUMNS
    geometry = saved.get("geometry", False)
    platforms = saved.get("platforms", False)
    resolved_version = game_version if game_version is not None else saved.get("game_version")
    motion_vocab = saved.get("motion_vocab")
    saved_features = saved["features"]
    is_legacy_v1 = saved_features in (
        LEGACY_FEATURE_NAMES,
        LEGACY_STATE_FEATURES,
        LEGACY_MOVE_FEATURES,
    )
    embed_states = saved_features in (
        STATE_FEATURES,
        MOVE_FEATURES,
        LEGACY_STATE_FEATURES,
        LEGACY_MOVE_FEATURES,
    )
    initial_previous = (
        torch.from_numpy((input_bits & profile) != 0).float()
        if fixed
        else torch.zeros(len(output_bits))
    )
    hidden = None
    previous = initial_previous.clone()
    generator = torch.Generator().manual_seed(seed)

    def _prepare_obs(obs: np.ndarray) -> torch.Tensor:
        x = features(obs)
        if saved.get("observation_mask"):
            x[saved["observation_mask"]] = 0
        if geometry:
            x = torch.cat((x, ledge_features(x, stage, resolved_version)))
        if platforms:
            x = torch.cat((x, platform_features(x, stage, resolved_version)))
        return x

    def reset_state() -> None:
        nonlocal hidden, previous
        hidden = None
        previous = initial_previous.clone()

    @torch.inference_mode()
    def peek_input(obs: np.ndarray) -> torch.Tensor:
        return torch.cat((_prepare_obs(obs), previous, context))

    @torch.inference_mode()
    def policy(obs: np.ndarray) -> int:
        nonlocal hidden, previous
        x = _prepare_obs(obs)
        if isinstance(model, GRUPolicy):
            inputs = torch.cat((x, previous, context))
            output, hidden = model(inputs.view(1, 1, -1), hidden)
            pressed = model.generate(output[0, 0], temperature, generator)
            if trajectory is not None:
                trajectory.append((inputs, pressed))
            if fixed:
                previous[gameplay_cols] = pressed
                return profile | int(output_bits[pressed.bool().numpy()].sum())
            previous = pressed
        else:
            previous = choose(model(x), temperature, generator)
        return int(output_bits[previous.bool().numpy()].sum())

    policy.reset = reset_state  # type: ignore[attr-defined]
    policy.peek_input = peek_input  # type: ignore[attr-defined]

    if is_legacy_v1:
        builder = legacy_state_observation if embed_states else build_obs
    else:
        builder = state_observation if embed_states else bc_observation
    unclipped = geometry or platforms or saved.get("mirror", False)
    if unclipped or motion_vocab is not None:

        def build_extended(frame: dict, player_id: int) -> np.ndarray:
            obs = builder(frame, player_id)
            if unclipped:
                unclip_positions(obs, frame, player_id)
            if motion_vocab is not None:
                a, b, c, d, t, u = motion_row(frame, player_id)
                ids = motion_ids([a, b, c, d], motion_vocab, False)
                obs = np.concatenate((obs, np.asarray([*ids, t / 60, u / 60], dtype=np.float32)))
            return obs

        return policy, stage, build_extended
    return policy, stage, builder


def _load_player(
    checkpoint: str | Path,
    temperature: float,
    seed: int,
    *,
    stage: str | None = None,
    opponent: str = "lloyd",
    fighter: str | None = None,
    game_version: str | None = None,
    registry_path: str | Path | None = None,
):
    if not np.isfinite(temperature) or temperature < 0:
        raise ValueError("Temperature must be finite and nonnegative")
    ckpt_path, _ = resolve_checkpoint(checkpoint, registry_path=registry_path)
    saved = torch.load(ckpt_path, map_location="cpu", weights_only=True)
    model, context, stage = restore_model(
        saved, stage, opponent, fighter, game_version=game_version
    )
    return make_player(
        saved, model, context, stage, temperature, seed, game_version=game_version
    )


def load_policy(
    checkpoint: str | Path,
    temperature: float = 0.0,
    seed: int = 0,
    *,
    stage: str | None = None,
    opponent: str = "lloyd",
    fighter: str | None = None,
    game_version: str | None = None,
    registry_path: str | Path | None = None,
):
    policy, stage, _ = _load_player(
        checkpoint,
        temperature,
        seed,
        stage=stage,
        opponent=opponent,
        fighter=fighter,
        game_version=game_version,
        registry_path=registry_path,
    )
    return policy, stage


def load_bot(
    checkpoint: str | Path,
    *,
    opponent: str = "marth",
    stage: str | None = None,
    fighter: str | None = None,
    game_version: str | None = None,
    temperature: float = 1.0,
    seed: int = 0,
    costume: int | None = None,
    tag: str | None = None,
    registry_path: str | Path | None = None,
) -> PolicyBot:
    """Load a trained BC/RL checkpoint (by registry ID, ``fighter:latest``, or path) as a ``PolicyBot``."""
    ckpt_path, record = resolve_checkpoint(checkpoint, registry_path=registry_path)
    saved = torch.load(ckpt_path, map_location="cpu", weights_only=True)
    resolved_fighter = fighter or checkpoint_fighters(saved)[0]
    predict, _, builder = _load_player(
        ckpt_path,
        temperature,
        seed,
        stage=stage,
        opponent=opponent,
        fighter=resolved_fighter,
        game_version=game_version,
        registry_path=registry_path,
    )
    if record is not None:
        bot_name = record.id
        default_tag = record.tag
        default_costume = record.costume
    else:
        bot_name = ckpt_path.stem
        default_tag, default_costume = fallback_signature(ckpt_path.stem)
    resolved_costume = default_costume if costume is None else costume
    resolved_tag = default_tag if tag is None else tag
    return PolicyBot(
        resolved_fighter,
        predict,
        name=bot_name,
        observation_builder=builder,
        costume=resolved_costume,
        tag=resolved_tag,
        auto_costume=(costume is None),
    )
