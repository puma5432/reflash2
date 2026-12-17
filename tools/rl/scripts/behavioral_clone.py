#!/usr/bin/env python3
"""Train and play an SSF2 behavioral cloning baseline."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

import numpy as np
import torch
from torch import nn

from ssf2_rl import CPU, SSF2Env, SSFRec, PolicyBot, stop_game
from ssf2_rl.game.controls import ALL_BITS, JUMP, JUMP2, JUMP3, START, bit_name_map, describe_mask
from ssf2_rl.policy.observation import OBS_DIM, build_obs, obs_feature_names, pick_chars

BIT_NAMES = bit_name_map()
LEGACY_BITS = sorted(BIT_NAMES.keys() - {START})
BITS = np.asarray([bit for bit in LEGACY_BITS if bit not in {JUMP2, JUMP3}], dtype=np.int64)
LABEL_MASKS = np.where(BITS == JUMP, JUMP | JUMP2 | JUMP3, BITS)
FEATURE_NAMES = obs_feature_names()
CLOCK_COLUMNS = [FEATURE_NAMES.index(name) for name in ("frame", "paused")]
GAMEPLAY_COLUMNS = np.asarray([BIT_NAMES[bit] not in {"TAP_JUMP", "AUTO_DASH", "DT_DASH"}
                               for bit in BITS])
# Bump when capture, feature encoding, or label alignment changes.
GAME_BITS = BITS[GAMEPLAY_COLUMNS]
SETTING_BITS = BITS[~GAMEPLAY_COLUMNS]
CACHE_VERSION = 1
STATE_FEATURES = [*FEATURE_NAMES, "me_state", "opp_state"]
MOVE_FEATURES = [*STATE_FEATURES, "me_animation", "opp_animation", "me_move", "opp_move",
                 "me_frame_num", "opp_frame_num"]
STATE_COUNT = 59  # CState.IDLE through CState.LOCKED
EMBED_DIM = 16
ReplayPairs = tuple[torch.Tensor, torch.Tensor, np.ndarray, str]


def features(observations: np.ndarray) -> torch.Tensor:
    data = observations.copy()
    # Replay and lockstep expose different pause flags; elapsed time can identify a replay tick.
    data[..., CLOCK_COLUMNS] = 0
    return torch.from_numpy(data)


def encode_inputs(saved: np.ndarray) -> np.ndarray:
    return (saved[:, None] & LABEL_MASKS) != 0


def action_states(frame: dict, player_id: int) -> tuple[int, int]:
    me, opponent = pick_chars(frame, player_id)
    if me is None or opponent is None or "state" not in me or "state" not in opponent:
        raise ValueError("Missing fighter action states; rebuild and restart the research SWF")
    states = me["state"], opponent["state"]
    if any(type(s) is not int or not 0 <= s < STATE_COUNT for s in states):
        raise ValueError(f"Invalid CState IDs: {states}")
    return states


def state_observation(frame: dict, player_id: int) -> np.ndarray:
    ids = np.asarray(action_states(frame, player_id), dtype=np.float32)
    return np.concatenate((build_obs(frame, player_id), ids))


# Left and right hang X, then hang Y, measured in training replays (positive Y down).
LEDGES = {
    "battlefield": (-259.6, 262.7, 134.2),
    "battlefield2": (-270.6, 265.7, 133.2),
    "waitingroom": (150.6, 661.8, 287.15),
    "pokemoncolosseum": (-321.0, 262.4, -344.1),
    "dreamland": (-84.8, 501.5, 140.1),
    "yoshisstory": (43.4, 462.25, 153.0),
    "smashville": (-16.95, 466.25, 156.575),
    "towerofsalvation": (-17.1, 495.9, 175.9),
    "warioware": (37.5, 425.5, 191.1),
}
MIRROR_STAGES = {"battlefield", "battlefield2", "waitingroom"}


def unclip_positions(obs: np.ndarray, frame: dict, player_id: int) -> None:
    me, opp = pick_chars(frame, player_id)
    if me is None or opp is None:
        raise ValueError("Stage features require two fighters")
    for prefix, fighter in (("me", me), ("opp", opp)):
        for axis in ("x", "y"):
            obs[FEATURE_NAMES.index(f"{prefix}_{axis}")] = fighter[axis] / 400.0


def ledge_features(x: torch.Tensor, stage: str) -> torch.Tensor:
    if stage not in LEDGES:
        raise ValueError(f"No measured ledges for {stage}")
    left, right, height = LEDGES[stage]
    values = []
    for prefix in ("me", "opp"):
        px = x[..., FEATURE_NAMES.index(prefix + "_x")]
        py = x[..., FEATURE_NAMES.index(prefix + "_y")]
        dl, dr = px - left / 400, right / 400 - px
        values.extend((dl, dr, height / 400 - py, ((dl < 0) | (dr < 0)).float()))
    return torch.stack(values, dim=-1)


def mirror_replay(pairs: ReplayPairs) -> ReplayPairs:
    x, y, previous, stage = pairs
    if stage not in MIRROR_STAGES:
        raise ValueError(f"Mirroring not supported for {stage}")
    mirrored = x.clone()
    left, right, _ = LEDGES[stage]
    for prefix in ("me", "opp"):
        col = FEATURE_NAMES.index(prefix + "_x")
        mirrored[:, col] = (left + right) / 400 - x[:, col]
        for field in ("_nxs", "_facing"):
            mirrored[:, FEATURE_NAMES.index(prefix + field)] *= -1
    dx = FEATURE_NAMES.index("rel_dx")
    mirrored[:, dx] *= -1
    # At dx == 0 the observation builder treats the opponent as to the right.
    mirrored[x[:, dx] == 0, FEATURE_NAMES.index("facing_align")] *= -1
    swaps = {"LEFT": "RIGHT", "RIGHT": "LEFT", "C_LEFT": "C_RIGHT", "C_RIGHT": "C_LEFT"}
    names = [BIT_NAMES[b] for b in BITS]
    order = [names.index(swaps.get(n, n)) for n in names]
    return mirrored, y[:, order], previous[:, order], stage


def motion_row(frame: dict, player_id: int) -> tuple[str, str, str, str, int, int]:
    me, opp = pick_chars(frame, player_id)
    if me is None or opp is None:
        raise ValueError("Motion features require both fighters")
    for fighter in (me, opp):
        if not {"animation", "move", "frameNum"} <= fighter.keys():
            raise ValueError("Missing motion data; rebuild and restart the research SWF")
        if type(fighter["frameNum"]) is not int or fighter["frameNum"] < 0:
            raise ValueError("Invalid animation frame")
    return (me["animation"] or "", opp["animation"] or "", me["move"] or "",
            opp["move"] or "", me["frameNum"], opp["frameNum"])


def motion_ids(labels: list[str], vocab: dict[str, int], learn: bool) -> list[int]:
    # 0 is unseen, 1 is absent (e.g. not attacking).
    return [vocab.setdefault(label, len(vocab) + 1) if learn else vocab.get(label, 0)
            for label in labels]


def collect(env: SSF2Env, path: Path, *, embed_states: bool = False,
            unclipped: bool = False, motion: list[str] | None = None) -> ReplayPairs:
    replay = SSFRec.from_path(path)
    if len(replay.characters) != 2 or replay.characters.count("marth") != 1:
        raise ValueError(f"{path.name}: expected a two-player replay with one Marth")
    slot = next(i for i, p in enumerate(replay.player_settings) if p.exist and p.character == "marth")
    stream = np.asarray(replay.controls_for_player(slot), dtype=np.int64)
    saved = np.repeat(stream[::2], stream[1::2]) if replay.optimized else stream
    if len(saved) != replay.frame_count or len(saved) < 3 or np.any(saved & ~ALL_BITS):
        raise ValueError(f"{path.name}: invalid saved input stream")

    episode = env.replay_ssfrec(str(path), speed="fast", timeout=60)
    if any(row["frame"] != i or len(row["chars"]) != 2 for i, row in enumerate(episode.frames, 1)):
        raise ValueError(f"{path.name}: expected contiguous two-player ticks")
    if len(episode) != len(saved):
        raise ValueError(f"{path.name}: expected {len(saved)} ticks, captured {len(episode)}")
    obs, captured = episode.to_bc_dataset(slot + 1)
    if unclipped:
        for vector, row in zip(obs, episode.frames, strict=True):
            unclip_positions(vector, row, slot + 1)
    if embed_states:
        ids = np.asarray([action_states(row, slot + 1) for row in episode.frames], dtype=np.float32)
        obs = np.concatenate((obs, ids), axis=1)
    if motion is not None:
        if not embed_states or motion:
            raise ValueError("Move capture requires states and an empty replay vocabulary")
        local = {"": 1}
        rows = []
        for row in episode.frames:
            a, b, c, d, t, u = motion_row(row, slot + 1)
            rows.append([*motion_ids([a, b, c, d], local, True), t / 60, u / 60])
        motion.extend(local)
        obs = np.concatenate((obs, np.asarray(rows, dtype=np.float32)), axis=1)
    if not np.isfinite(obs).all():
        raise ValueError(f"{path.name}: non-finite observations")
    changes = np.flatnonzero((saved[1:-1] != saved[:-2]) | (saved[1:-1] != saved[2:])) + 1
    if not changes.size:
        raise ValueError(f"{path.name}: no action transitions to verify alignment")
    scores = [np.mean(captured[changes] == saved[changes + lag]) for lag in (-1, 0, 1)]
    if scores[1] <= max(scores[0], scores[2], 0.5):
        raise ValueError(f"{path.name}: expected same-tick capture alignment, got {scores}")
    stage = replay.match_settings.stage
    if stage is None:
        raise ValueError(f"{path.name}: no stage in replay")
    print(f"{path.name}: {len(saved) - 1:,} pairs; {scores[1]:.1%} same-tick agreement near input changes")
    labels = encode_inputs(saved)
    return features(obs[:-1]), torch.from_numpy(labels[1:].astype(np.float32)), labels[:-1], stage


def load_capture(path: Path, replay: SSFRec, *, embed_states: bool = False,
                 motion: list[str] | None = None) -> ReplayPairs:
    try:
        with np.load(path, allow_pickle=False) as data:
            x, y, previous = data["x"], data["y"], data["previous"]
            stage = data["stage"].item()
            n = replay.frame_count - 1
            width = len(STATE_FEATURES) if embed_states else OBS_DIM
            if motion is not None:
                width = len(MOVE_FEATURES)
            if (n < 2 or x.shape != (n, width) or y.shape != (n, len(BITS))
                    or previous.shape != y.shape or x.dtype != np.float32
                    or y.dtype != np.float32 or previous.dtype != np.bool_
                    or not np.isfinite(x).all() or not np.all((y == 0) | (y == 1))
                    or not isinstance(stage, str) or stage != replay.match_settings.stage):
                raise ValueError("unexpected shapes, values, or stage")
            if embed_states:
                ids = x[:, OBS_DIM:OBS_DIM + 2]
                if not np.all((ids >= 0) & (ids < STATE_COUNT) & (ids == np.floor(ids))):
                    raise ValueError("invalid cached CState IDs")
            if motion is not None:
                labels = data["motion"]
                ids = x[:, -6:-2]
                if (not embed_states or motion or labels.ndim != 1 or labels.dtype.kind != "U"
                        or not len(labels) or labels[0] != "" or len(set(labels)) != len(labels)
                        or not np.all((ids >= 1) & (ids <= len(labels)) & (ids == np.floor(ids)))
                        or (x[:, -2:] < 0).any()):
                    raise ValueError("invalid cached motion data")
                motion.extend(labels.tolist())
    except (OSError, EOFError, BadZipFile, KeyError, ValueError, TypeError) as exc:
        raise ValueError(f"{path}: invalid replay cache; remove it and recapture ({exc})") from exc
    return torch.from_numpy(x), torch.from_numpy(y), previous, stage


def save_capture(path: Path, pairs: ReplayPairs, *, motion: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    x, y, previous, stage = pairs
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
        pending = Path(temp.name)
        try:
            extra = {"motion": np.asarray(motion)} if motion is not None else {}
            np.savez(temp, x=x.numpy(), y=y.numpy(), previous=previous, stage=stage, **extra)
            temp.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def make_model(output_dim: int = len(BITS)) -> nn.Sequential:
    return nn.Sequential(nn.Linear(OBS_DIM, 128), nn.ReLU(), nn.Linear(128, 128),
                         nn.ReLU(), nn.Linear(128, output_dim))


def fit(x: torch.Tensor, y: torch.Tensor, epochs: int, lr: float) -> nn.Sequential:
    model = make_model()
    optimizer = torch.optim.Adam(model.parameters(), lr=lr)
    loss_fn = nn.BCEWithLogitsLoss()
    for _ in range(epochs):
        for batch in torch.randperm(len(x)).split(256):
            optimizer.zero_grad()
            loss_fn(model(x[batch]), y[batch]).backward()
            optimizer.step()
    return model.eval()


def compare(model: np.ndarray, repeat: np.ndarray, actual: np.ndarray) -> None:
    actual_presses = actual & ~repeat
    for name, predicted in (("Model", model), ("Repeat previous saved input", repeat)):
        tp = np.count_nonzero(predicted & actual, axis=0)
        pred_count = np.count_nonzero(predicted, axis=0)
        support = np.count_nonzero(actual, axis=0)
        # Score the next-step decision given the same demonstrator input at tick t.
        predicted_presses = predicted & ~repeat
        press_hits = np.count_nonzero(predicted_presses & actual_presses, axis=0)
        press_predictions = np.count_nonzero(predicted_presses, axis=0)
        press_support = np.count_nonzero(actual_presses, axis=0)
        print(f"{name}: exact mask {np.mean(np.all(predicted == actual, axis=1)):.1%}, "
              f"micro-F1 {ratio(2 * tp.sum(), pred_count.sum() + support.sum(), '.3f')}")
        gameplay_exact = np.all(predicted[:, GAMEPLAY_COLUMNS] == actual[:, GAMEPLAY_COLUMNS], axis=1)
        print(f"  Exact mask excluding controller settings: {np.mean(gameplay_exact):.1%}")
        print(f"  New presses: {press_hits.sum():,} matched, {press_predictions.sum():,} predicted, "
              f"{press_support.sum():,} actual; precision {ratio(press_hits.sum(), press_predictions.sum())}, "
              f"recall {ratio(press_hits.sum(), press_support.sum())}")
        for i, bit in enumerate(BITS):
            print(f"  {BIT_NAMES[bit]:<10} on={support[i]:4d} "
                  f"P/R={ratio(tp[i], pred_count[i]):>6}/{ratio(tp[i], support[i]):>6}  "
                  f"new={press_support[i]:3d} "
                  f"P/R={ratio(press_hits[i], press_predictions[i]):>6}/{ratio(press_hits[i], press_support[i]):>6}")


def ratio(numerator: int, denominator: int, spec: str = ".1%") -> str:
    return format(numerator / denominator, spec) if denominator else "n/a"


def match_vocab(matches: list[tuple[str, str]]) -> dict[str, list[str]]:
    return {"stages": sorted({s for s, _ in matches}),
            "opponents": sorted({c for _, c in matches})}


def match_features(vocab: dict[str, list[str]], stage: str, opponent: str) -> torch.Tensor:
    return torch.tensor([s == stage for s in vocab["stages"]] +
                        [c == opponent for c in vocab["opponents"]], dtype=torch.float32)


def choose(logits: torch.Tensor, temperature: float, generator: torch.Generator | None) -> torch.Tensor:
    if temperature:
        return torch.bernoulli(torch.sigmoid(logits / temperature), generator=generator)
    return (logits >= 0).float()


def button_order(bits: np.ndarray) -> list[int]:
    names = [BIT_NAMES[b] for b in bits]
    first = ["RIGHT", "LEFT", "UP", "DOWN", "DASH", "JUMP"]
    return [names.index(n) for n in first + [n for n in names if n not in first]]


class ButtonDependencies(nn.Module):
    """Condition each button's logit on earlier choices within the same tick."""

    def __init__(self, bits: np.ndarray = BITS) -> None:
        super().__init__()
        self.order = button_order(bits)
        self.weights = nn.Parameter(torch.zeros(len(bits), len(bits)))

    def forward(self, base: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        # Strictly lower triangular: no access to the current or later labels.
        offsets = nn.functional.linear(targets[..., self.order], self.weights.tril(-1))
        logits = base.clone()
        logits[..., self.order] += offsets
        return logits

    def generate(self, base: torch.Tensor, temperature: float,
                 generator: torch.Generator | None) -> torch.Tensor:
        result = torch.empty_like(base)
        ordered = torch.zeros_like(base)
        for i, button in enumerate(self.order):
            logit = base[..., button] + (ordered[..., :i] * self.weights[i, :i]).sum(-1)
            ordered[..., i] = choose(logit, temperature, generator)
            result[..., button] = ordered[..., i]
        return result


class ResidualButtons(nn.Module):
    """Update a per-tick residual after each demonstrated or sampled bit."""

    width = 128

    def __init__(self, bits: np.ndarray) -> None:
        super().__init__()
        self.order = button_order(bits)
        self.readers = nn.ModuleList(nn.Linear(self.width + 1, 1) for _ in bits)
        # One learned update for each binary outcome; the last bit has no successors.
        self.updates = nn.Parameter(torch.zeros(len(bits) - 1, 2, self.width))

    def _decode(self, base: torch.Tensor, targets: torch.Tensor | None,
                temperature: float, generator: torch.Generator | None) -> torch.Tensor:
        residual, previous = base.split([self.width, len(self.order)], dim=-1)
        result = torch.empty_like(previous)
        for i, button in enumerate(self.order):
            features = torch.cat((residual, previous[..., button:button + 1]), dim=-1)
            logit = self.readers[i](features).squeeze(-1)
            if targets is None:
                bit = choose(logit, temperature, generator)
                result[..., button] = bit
            else:
                bit = targets[..., button]
                result[..., button] = logit
            if i < len(self.updates):
                residual = residual + self.updates[i][bit.long()]
        return result

    def forward(self, base: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        return self._decode(base, targets, 0, None)

    def generate(self, base: torch.Tensor, temperature: float,
                 generator: torch.Generator | None) -> torch.Tensor:
        return self._decode(base, None, temperature, generator)


class TransformerLikeBlock(nn.Module):
    def __init__(self, width: int) -> None:
        super().__init__()
        self.lstm = nn.LSTM(width, width, batch_first=True)
        projection = nn.Linear(4 * width, width)
        nn.init.zeros_(projection.weight)
        nn.init.zeros_(projection.bias)
        self.ff = nn.Sequential(nn.LayerNorm(width, eps=1e-6), nn.Linear(width, 4 * width),
                                nn.GELU(approximate="tanh"), projection)

    def forward(self, x: torch.Tensor, state: torch.Tensor | None
                ) -> tuple[torch.Tensor, torch.Tensor]:
        carry = None if state is None else (state[:1].contiguous(), state[1:].contiguous())
        temporal, (h, c) = self.lstm(x, carry)
        x = x + temporal
        return x + self.ff(x), torch.cat((h, c), dim=0)


class TransformerLike(nn.Module):
    """Slippi-AI-style recurrent residual stack, with batch on state axis 1."""

    def __init__(self, input_size: int, width: int, layers: int) -> None:
        super().__init__()
        self.encoder = nn.Linear(input_size, width)
        self.blocks = nn.ModuleList(TransformerLikeBlock(width) for _ in range(layers))

    def forward(self, inputs: torch.Tensor, hidden: torch.Tensor | None = None
                ) -> tuple[torch.Tensor, torch.Tensor]:
        x = self.encoder(inputs)
        states = []
        for i, block in enumerate(self.blocks):
            # Pack h,c per layer so the same lane selection works for both backbones.
            x, state = block(x, None if hidden is None else hidden[2*i:2*i+2])
            states.append(state)
        return x, torch.cat(states, dim=0)


class GRUPolicy(nn.Module):
    def __init__(self, embed_states: bool = False, *, autoregressive: bool = False,
                 context_dim: int = 0, fixed_settings: bool = False, motion_size: int = 0,
                 hidden_size: int = 256, layers: int = 2, residual_head: bool = False,
                 geometry: bool = False, tx_like: bool = False) -> None:
        super().__init__()
        self.state_embedding = nn.Embedding(STATE_COUNT, EMBED_DIM) if embed_states else None
        width = OBS_DIM + len(BITS) + (2 * EMBED_DIM if embed_states else 0)
        self.motion_embedding = None
        if motion_size:
            if not embed_states:
                raise ValueError("Motion embeddings require action states")
            self.motion_embedding = nn.Embedding(motion_size, EMBED_DIM, padding_idx=0)
            width += 4 * EMBED_DIM + 2
        self.previous_start = width - len(BITS) + (8 if geometry else 0)
        input_size = self.previous_start + len(BITS) + context_dim
        if tx_like:
            self.tx = TransformerLike(input_size, hidden_size, layers)
        else:
            self.tx = None
            self.gru = nn.GRU(input_size, hidden_size, num_layers=layers, batch_first=True)
        bits = GAME_BITS if fixed_settings else BITS
        self.fixed_settings = fixed_settings
        self.head = nn.Linear(hidden_size, ResidualButtons.width if residual_head else len(bits))
        self.dependencies = (ResidualButtons(bits) if residual_head else
                             ButtonDependencies(bits) if autoregressive else None)

    def forward(self, inputs: torch.Tensor, hidden: torch.Tensor | None = None
                ) -> tuple[torch.Tensor, torch.Tensor]:
        if self.state_embedding is not None:
            obs = inputs[..., :OBS_DIM]
            ids = inputs[..., OBS_DIM:OBS_DIM + 2]
            buttons = inputs[..., OBS_DIM + 2:]
            embedded = self.state_embedding(ids.long()).flatten(-2)
            if self.motion_embedding is not None:
                motion = self.motion_embedding(buttons[..., :4].long()).flatten(-2)
                buttons = torch.cat((motion, buttons[..., 4:]), dim=-1)
            inputs = torch.cat((obs, embedded, buttons), dim=-1)
        backbone = self.tx if self.tx is not None else self.gru
        outputs, hidden = backbone(inputs, hidden)
        base = self.head(outputs)
        if isinstance(self.dependencies, ResidualButtons):
            previous = inputs[..., self.previous_start:self.previous_start + len(BITS)]
            if self.fixed_settings:
                previous = previous[..., GAMEPLAY_COLUMNS]
            base = torch.cat((base, previous), dim=-1)
        return base, hidden

    def generate(self, logits: torch.Tensor, temperature: float = 0,
                 generator: torch.Generator | None = None) -> torch.Tensor:
        if self.dependencies is not None:
            return self.dependencies.generate(logits, temperature, generator)
        return choose(logits, temperature, generator)


def sequence_inputs(pairs: ReplayPairs, context: torch.Tensor | None = None) -> torch.Tensor:
    x, _, previous, _ = pairs
    parts = [x, torch.from_numpy(previous).float()]
    if context is not None:
        parts.append(context.expand(len(x), -1))
    return torch.cat(parts, dim=-1)


def sequence_windows(training: list[ReplayPairs], length: int = 80,
                     contexts: list[torch.Tensor] | None = None
                     ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    windows = []
    for i, pairs in enumerate(training):
        inputs = sequence_inputs(pairs, contexts[i] if contexts is not None else None)
        rows = torch.cat((inputs, pairs[1]), dim=-1)
        windows.extend(rows.split(length))
    padded = nn.utils.rnn.pad_sequence(windows, batch_first=True)
    valid = torch.arange(padded.size(1))[None, :] < torch.tensor([len(w) for w in windows])[:, None]
    return padded[..., :-len(BITS)], padded[..., -len(BITS):], valid


def controller_profile(pairs: ReplayPairs) -> int:
    _, targets, previous, _ = pairs
    settings = previous[:, ~GAMEPLAY_COLUMNS]
    if not np.all(settings == settings[0]) or not np.all(targets.numpy()[:, ~GAMEPLAY_COLUMNS] == settings[0]):
        raise ValueError("Fixed settings require a constant controller profile within each replay")
    return int(SETTING_BITS[settings[0]].sum())


def recurrent_batches(lengths: list[int], batch_size: int = 32):
    """Yield ordered window indices and the corresponding lanes from the last batch."""
    starts = np.cumsum([0, *lengths])
    for group in torch.randperm(len(lengths)).split(batch_size):
        active = group.tolist()
        step = 0
        lanes = None
        while active:
            yield torch.tensor([starts[i] + step for i in active]), lanes
            step += 1
            lanes = [j for j, i in enumerate(active) if step < lengths[i]]
            active = [active[j] for j in lanes]


def tracking_run(project: str | None, config: dict):
    if project is None:
        return nullcontext()
    try:
        import wandb
    except ImportError as exc:
        raise RuntimeError("Install tracking with pip install -e './python[tracking]'") from exc
    return wandb.init(project=project, config=config, settings=wandb.Settings(
        disable_git=True, disable_code=True, console="off"))


def holdout_metrics(predicted: np.ndarray, previous: np.ndarray, actual: np.ndarray) -> dict:
    presses = predicted & ~previous
    hits = int((presses & actual).sum())
    predicted_count, actual_count = int(presses.sum()), int((actual & ~previous).sum())
    total = int(predicted.sum() + actual.sum())
    metrics = {
        "holdout/exact": float((predicted == actual).all(axis=1).mean()),
        "holdout/new_press_hits": hits, "holdout/new_press_predictions": predicted_count,
        "holdout/new_press_actual": actual_count,
    }
    if total:
        metrics["holdout/micro_f1"] = 2 * int((predicted & actual).sum()) / total
    if predicted_count:
        metrics["holdout/new_press_precision"] = hits / predicted_count
    if actual_count:
        metrics["holdout/new_press_recall"] = hits / actual_count
    return metrics


def train_gru(training: list[ReplayPairs], holdout: ReplayPairs, train_names: list[str],
              holdout_name: str, checkpoint: Path, epochs: int, *, autoregressive: bool = False,
              opponents: list[str] | None = None, fixed_settings: bool = False,
              stateful: bool = False, mirror: bool = False, geometry: bool = False,
              motion_vocab: dict[str, int] | None = None, wandb_project: str | None = None,
              hidden_size: int = 256, layers: int = 2, save_best: bool = False,
              residual_head: bool = False, tx_like: bool = False) -> None:
    architecture = "tx_like" if tx_like else "gru"
    autoregressive = autoregressive or residual_head
    original_count = len(training)
    if mirror:
        extra = [i for i, p in enumerate(training) if p[3] in MIRROR_STAGES]
        if not extra:
            raise ValueError("No training replay supports mirroring")
        training = training + [mirror_replay(training[i]) for i in extra]
        if opponents is not None:
            opponents = opponents + [opponents[i] for i in extra]
        print(f"Mirrored {len(extra)} of {original_count} training replays")
    vocab = contexts = val_context = None
    if opponents is not None:
        matches = [(pairs[3], opp) for pairs, opp in zip(training, opponents, strict=True)]
        vocab = match_vocab(matches)
        contexts = [match_features(vocab, *match) for match in matches]
        val_context = match_features(vocab, holdout[3], "lloyd")
    profile = None
    if fixed_settings:
        counts: Counter[int] = Counter()
        for pairs in training[:original_count]:
            counts[controller_profile(pairs)] += len(pairs[0])
        profile = counts.most_common(1)[0][0]
        controller_profile(holdout)
        print(f"Fixed playback settings: {describe_mask(profile) or 'none'}")
    embed_states = training[0][0].shape[1] in (len(STATE_FEATURES), len(MOVE_FEATURES))
    if (training[0][0].shape[1] == len(MOVE_FEATURES)) != (motion_vocab is not None):
        raise ValueError("Motion features and vocabulary must be provided together")
    if geometry:
        def augment(p: ReplayPairs) -> ReplayPairs:
            x, y, previous, stage = p
            return torch.cat((x, ledge_features(x, stage)), dim=-1), y, previous, stage
        training = [augment(p) for p in training]
        holdout = augment(holdout)
    length = 80
    inputs, targets, valid = sequence_windows(training, length, contexts)
    lengths = [(len(p[0]) + length - 1) // length for p in training]
    if fixed_settings:
        targets = targets[..., GAMEPLAY_COLUMNS]
    model = GRUPolicy(embed_states, autoregressive=autoregressive, fixed_settings=fixed_settings,
                      hidden_size=hidden_size, layers=layers,
                      motion_size=len(motion_vocab) + 1 if motion_vocab else 0,
                      geometry=geometry, residual_head=residual_head, tx_like=tx_like,
                      context_dim=0 if val_context is None else val_context.numel())
    optimizer = torch.optim.Adam(model.parameters(), lr=0.0003)
    loss_fn = nn.BCEWithLogitsLoss()
    count = int(valid.sum())
    print(f"{architecture.upper()}: {sum(p.numel() for p in model.parameters()):,} parameters; "
          f"{count:,} pairs from {len(training)} replays")
    def train_epoch() -> float:
        model.train()
        total = 0.0
        hidden = None
        batches = (recurrent_batches(lengths) if stateful else
                   ((batch, None) for batch in torch.randperm(len(inputs)).split(32)))
        for batch, lanes in batches:
            optimizer.zero_grad()
            carry = None if lanes is None or hidden is None else hidden[:, lanes].detach()
            logits, hidden = model(inputs[batch], carry)
            if model.dependencies is not None:
                logits = model.dependencies(logits, targets[batch])
            mask = valid[batch]
            loss = loss_fn(logits[mask], targets[batch][mask])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            total += loss.item() * int(mask.sum())
        return total / count

    config = dict(architecture=architecture, hidden_size=hidden_size, layers=layers, epochs=epochs, seed=torch.initial_seed(),
                  parameters=sum(p.numel() for p in model.parameters()), pairs=count,
                  train_replays=original_count, sequences=len(training), unroll=length,
                  batch_size=32, learning_rate=optimizer.param_groups[0]["lr"],
                  embed_states=embed_states, embed_moves=bool(motion_vocab), match_context=bool(vocab),
                  autoregressive=autoregressive, residual_head=residual_head,
                  fixed_settings=fixed_settings, stateful=stateful,
                  mirror=mirror, geometry=geometry)
    actual = holdout[1].numpy().astype(bool)
    val_targets = holdout[1][:, GAMEPLAY_COLUMNS] if fixed_settings else holdout[1]
    best_loss = float("inf")
    best_path = checkpoint.with_name(f"{checkpoint.stem}.best{checkpoint.suffix}")

    def save(path: Path, epoch: int, bce: float) -> None:
        torch.save({
            "architecture": architecture, "epochs": epoch, "weights": model.state_dict(),
            "holdout_bce": bce, "hidden_size": hidden_size, "layers": layers,
            "autoregressive": autoregressive, "residual_head": residual_head, "match_vocab": vocab,
            "features": MOVE_FEATURES if motion_vocab else STATE_FEATURES if embed_states else FEATURE_NAMES,
            "motion_vocab": motion_vocab,
            "bits": (GAME_BITS if fixed_settings else BITS).tolist(), "stage": holdout[3],
            "settings_mask": profile, "stateful": stateful,
            "mirror": mirror, "geometry": geometry,
            "train_replays": train_names, "holdout_replay": holdout_name,
        }, path)

    with tracking_run(wandb_project, config) as run:
        for epoch in range(1, epochs + 1):
            loss = train_epoch()
            print(f"Epoch {epoch}/{epochs}: BCE {loss:.5f}", flush=True)
            if run is None and not save_best and epoch != epochs:
                continue
            model.eval()
            with torch.inference_mode():
                logits, _ = model(sequence_inputs(holdout, val_context).unsqueeze(0))
                predicted = model.generate(logits[0]).bool().numpy()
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
                    run.log({"epoch": epoch, "train/bce": loss,
                             "holdout/bce": bce,
                             **holdout_metrics(predicted, holdout[2], actual)})
                if epoch == epochs:
                    print("Holdout with human input history, deterministic threshold:")
                    compare(predicted, holdout[2], actual)
                    save(checkpoint, epoch, bce)
    print(f"Saved {checkpoint}")


def train(train_paths: list[Path], test_path: Path, checkpoint: Path, *,
          mixed_opponents: bool = False, cache_dir: Path | None = None,
          cache_only: bool = False, gru_epochs: int | None = None,
          embed_states: bool = False, autoregressive: bool = False, match_context: bool = False,
          fixed_settings: bool = False, stateful: bool = False,
          mirror: bool = False, geometry: bool = False, embed_moves: bool = False,
          wandb_project: str | None = None, hidden_size: int = 256, layers: int = 2,
          save_best: bool = False, residual_head: bool = False, tx_like: bool = False) -> None:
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
    seen: set[str] = set()
    captures: list[tuple[Path, SSFRec, Path | None, Path | None]] = []
    for path in [test_path, *train_paths]:
        digest = sha256(path.read_bytes()).hexdigest()
        if digest in seen:
            raise ValueError(f"{path.name}: duplicate training replay or identical to holdout")
        seen.add(digest)
        replay = SSFRec.from_path(path)
        if geometry and replay.match_settings.stage not in LEDGES:
            raise ValueError(f"{path.name}: no measured ledges for {replay.match_settings.stage}")
        if len(replay.characters) != 2 or replay.characters.count("marth") != 1:
            raise ValueError(f"{path.name}: expected a two-player replay with one Marth")
        is_lloyd = sorted(replay.characters) == ["lloyd", "marth"]
        if path == test_path and not is_lloyd:
            raise ValueError("Held-out evaluation requires a Marth–Lloyd replay")
        if not mixed_opponents and not is_lloyd:
            raise ValueError(f"{path.name}: use --mixed-opponents to train against other characters")
        target = hit = None
        if cache_dir is not None:
            version = f"v{CACHE_VERSION}-states" if embed_states else f"v{CACHE_VERSION}"
            if embed_moves:
                version += "-moves"
            if geometry or mirror:
                version += "-unclipped"
            target = cache_dir / version / f"{digest}.npz"
            legacy = cache_dir / target.name
            if target.is_file():
                hit = target
            elif version == "v1" and legacy.is_file():
                # The pooled experiment stored v1 captures directly in the cache root.
                hit = legacy
            if cache_only and hit is None:
                raise ValueError(f"{path.name}: no cached capture in {cache_dir}")
        captures.append((path, replay, target, hit))
    if not mixed_opponents and any(replay.match_settings.stage != captures[0][1].match_settings.stage
                                   for _, replay, _, _ in captures[1:]):
        raise ValueError("Use the same stage for training and held-out evaluation")

    torch.manual_seed(0)
    torch.set_num_threads(1)
    env: SSF2Env | None = None
    datasets: list[ReplayPairs] = []
    motion_vocab = {"": 1} if embed_moves else None
    try:
        for path, replay, target, hit in captures[1:] + captures[:1]:
            motion: list[str] | None = [] if embed_moves else None
            if hit is not None:
                pairs = load_capture(hit, replay, embed_states=embed_states, motion=motion)
                print(f"{path.name}: {len(pairs[0]):,} pairs (cache hit)")
            else:
                if env is None:
                    env = SSF2Env(step_timeout=10)
                pairs = collect(env, path, embed_states=embed_states, unclipped=geometry or mirror,
                                motion=motion)
                if target is not None:
                    save_capture(target, pairs, motion=motion)
            if motion_vocab is not None and motion is not None:
                # Cache IDs are local to the replay. Never fit on holdout labels.
                lookup = torch.tensor([0, *motion_ids(motion, motion_vocab, path != test_path)])
                ids = pairs[0][:, -6:-2]
                ids.copy_(lookup[ids.long()])
            datasets.append(pairs)
    finally:
        if env is not None:
            env.close()
    names = [path.name for path in train_paths]
    if gru_epochs is not None:
        opponents = ([next(c for c in replay.characters if c != "marth")
                      for _, replay, _, _ in captures[1:]] if match_context else None)
        train_gru(datasets[:-1], datasets[-1], names, test_path.name, checkpoint, gru_epochs,
                  autoregressive=autoregressive, opponents=opponents,
                  fixed_settings=fixed_settings, stateful=stateful, mirror=mirror, geometry=geometry,
                  motion_vocab=motion_vocab, wandb_project=wandb_project,
                  hidden_size=hidden_size, layers=layers, save_best=save_best,
                  residual_head=residual_head, tx_like=tx_like)
    else:
        train_collected(datasets[:-1], datasets[-1], names, test_path.name, checkpoint)


def train_collected(
    training: list[ReplayPairs],
    holdout: ReplayPairs,
    train_names: list[str], holdout_name: str, checkpoint: Path,
) -> None:
    val_x, val_y, val_previous, val_stage = holdout
    first_x, first_y, _, _ = training[0]
    windows = list(range(0, len(first_y), 128))
    start = max(windows, key=lambda i: torch.count_nonzero(first_y[i + 1:i + 128] != first_y[i:i + 127])
                if i + 128 <= len(first_y) else 0)
    tiny_x, tiny_y = first_x[start:start + 128], first_y[start:start + 128]
    tiny = fit(tiny_x, tiny_y, epochs=1200, lr=0.005)
    with torch.inference_mode():
        sanity = ((tiny(tiny_x) >= 0) == tiny_y.bool()).all(dim=1).float().mean().item()
    print(f"{len(tiny_y)}-tick overfit check (train only): {sanity:.1%} exact mask agreement")
    if sanity < 0.9:
        raise RuntimeError("Overfit check failed; inspect features and labels before training")

    x = torch.cat([obs for obs, _, _, _ in training])
    y = torch.cat([labels for _, labels, _, _ in training])
    print(f"Training on {len(y):,} pairs from {len(training)} replays")
    model = fit(x, y, epochs=80, lr=0.001)
    print(f"MLP: {OBS_DIM} -> 128 -> 128 -> {len(BITS)}; "
          f"{sum(p.numel() for p in model.parameters()):,} trainable parameters")
    with torch.inference_mode():
        predicted = (model(val_x) >= 0).numpy()
    compare(predicted, val_previous, val_y.numpy().astype(bool))
    torch.save({"weights": model.state_dict(), "bits": BITS.tolist(), "features": FEATURE_NAMES,
                "stage": val_stage, "train_replays": train_names,
                "holdout_replay": holdout_name}, checkpoint)
    print(f"Saved {checkpoint}")


def load_policy(checkpoint: Path, temperature: float = 0.0, seed: int = 0, *,
                stage: str | None = None, opponent: str = "lloyd"):
    policy, stage, _ = _load_player(checkpoint, temperature, seed, stage=stage, opponent=opponent)
    return policy, stage


def _load_player(checkpoint: Path, temperature: float, seed: int, *,
                 stage: str | None = None, opponent: str = "lloyd"):
    if not np.isfinite(temperature) or temperature < 0:
        raise ValueError("Temperature must be finite and nonnegative")
    saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
    model, context, stage = restore_model(saved, stage, opponent)
    return make_player(saved, model, context, stage, temperature, seed)


def restore_model(saved: dict, stage: str | None, opponent: str):
    embed_states = saved["features"] in (STATE_FEATURES, MOVE_FEATURES)
    motion_vocab = saved.get("motion_vocab")
    if (saved["features"] == MOVE_FEATURES) != (motion_vocab is not None):
        raise ValueError("Checkpoint motion layout and vocabulary disagree")
    if motion_vocab is not None and (motion_vocab.get("") != 1 or
            sorted(motion_vocab.values()) != list(range(1, len(motion_vocab) + 1))):
        raise ValueError("Invalid checkpoint motion vocabulary")
    profile = saved.get("settings_mask")
    fixed = profile is not None
    architecture = saved.get("architecture", "mlp")
    recurrent = architecture in ("gru", "tx_like")
    if fixed and (type(profile) is not int or profile & ~int(SETTING_BITS.sum())
                  or not recurrent):
        raise ValueError("Invalid fixed controller profile")
    layouts = (GAME_BITS.tolist(),) if fixed else (BITS.tolist(), LEGACY_BITS)
    if saved["bits"] not in layouts or not (embed_states or saved["features"] == FEATURE_NAMES):
        raise ValueError("Checkpoint uses an unsupported action or observation layout")
    output_bits = np.asarray(saved["bits"], dtype=np.int64)
    stage = stage if stage is not None else saved["stage"]
    geometry = saved.get("geometry", False)
    if geometry and stage not in LEDGES:
        raise ValueError(f"No measured ledges for {stage}")
    vocab = saved.get("match_vocab")
    context = match_features(vocab, stage, opponent) if vocab is not None else torch.empty(0)
    if recurrent and (fixed or saved["bits"] == BITS.tolist()):
        model = GRUPolicy(embed_states, autoregressive=saved.get("autoregressive", False),
                          tx_like=architecture == "tx_like",
                          hidden_size=saved.get("hidden_size", 256), layers=saved.get("layers", 2),
                          motion_size=len(motion_vocab) + 1 if motion_vocab else 0,
                          geometry=geometry, residual_head=saved.get("residual_head", False),
                          context_dim=context.numel(), fixed_settings=fixed)
    elif architecture == "mlp" and not embed_states:
        model = make_model(len(output_bits))
    else:
        raise ValueError("Unsupported checkpoint architecture or button layout")
    model.eval()
    model.load_state_dict(saved["weights"])
    return model, context, stage


def make_player(saved: dict, model: nn.Module, context: torch.Tensor, stage: str,
                temperature: float, seed: int, *,
                trajectory: list[tuple[torch.Tensor, torch.Tensor]] | None = None):
    profile = saved.get("settings_mask")
    fixed = profile is not None
    output_bits = np.asarray(saved["bits"], dtype=np.int64)
    geometry = saved.get("geometry", False)
    motion_vocab = saved.get("motion_vocab")
    embed_states = saved["features"] in (STATE_FEATURES, MOVE_FEATURES)
    hidden = None
    previous = (torch.from_numpy((BITS & profile) != 0).float() if fixed
                else torch.zeros(len(output_bits)))
    generator = torch.Generator().manual_seed(seed)

    @torch.inference_mode()
    def policy(obs: np.ndarray) -> int:
        nonlocal hidden, previous
        x = features(obs)
        if geometry:
            x = torch.cat((x, ledge_features(x, stage)))
        if isinstance(model, GRUPolicy):
            inputs = torch.cat((x, previous, context))
            output, hidden = model(inputs.view(1, 1, -1), hidden)
            pressed = model.generate(output[0, 0], temperature, generator)
            if trajectory is not None:
                trajectory.append((inputs, pressed))
            if fixed:
                previous[GAMEPLAY_COLUMNS] = pressed
                return profile | int(output_bits[pressed.bool().numpy()].sum())
            previous = pressed
        else:
            previous = choose(model(x), temperature, generator)
        return int(output_bits[previous.bool().numpy()].sum())

    builder = state_observation if embed_states else build_obs
    unclipped = geometry or saved.get("mirror", False)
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


def play(checkpoint: Path, max_ticks: int, cpu_level: int, visible: bool,
         temperature: float = 0.0, seed: int = 0, *, stage: str | None = None,
         opponent: str = "lloyd") -> None:
    predict, stage, builder = _load_player(checkpoint, temperature, seed, stage=stage, opponent=opponent)
    masks: Counter[int] = Counter()

    def policy(obs: np.ndarray) -> int:
        mask = predict(obs)
        masks[mask] += 1
        return mask

    env = SSF2Env(players={1: PolicyBot("marth", policy, observation_builder=builder), 2: CPU(opponent, cpu_level)},
                  lockstep=True, lockstep_mode="render" if visible else "synchronous",
                  stage=stage, step_timeout=10, lives=1, max_episode_frames=max_ticks)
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
        print(f"Live: {sum(masks.values()):,} ticks vs. {opponent.title()} CPU {cpu_level}; "
              f"stocks Marth–{opponent.title()} {info['me']['stocks']}–{info['opp']['stocks']}; "
              f"damage taken {damage[0]:.1f}–{damage[1]:.1f}; closest horizontal gap {closest:.1f}")
        print("Most-used masks:", ", ".join(f"{describe_mask(m)} ({n})" for m, n in masks.most_common(5)))
    finally:
        env.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    training = commands.add_parser("train")
    training.add_argument("train_replay", type=Path)
    training.add_argument("holdout_replay", type=Path)
    training.add_argument("checkpoint", type=Path)
    training.add_argument("--gru-epochs", type=int, help="train a recurrent policy instead of the default MLP")
    training.add_argument("--tx-like", action="store_true", help="use Slippi-style TransformerLike blocks instead of GRU")
    training.add_argument("--hidden-size", type=int, default=256, help="recurrent width")
    training.add_argument("--layers", type=int, default=2, help="number of recurrent layers")
    training.add_argument("--save-best", action="store_true", help="also save lowest holdout BCE GRU")
    training.add_argument("--wandb-project", help="log GRU training to this W&B project")
    training.add_argument("--autoregressive", action="store_true", help="condition buttons on earlier same-tick choices")
    training.add_argument("--residual-head", action="store_true", help="use residual autoregressive GRU controller")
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
                          help="additional training replay; repeat for each match")
    training.add_argument("--mixed-opponents", action="store_true",
                          help="allow other opponents and stages in training; evaluate against Lloyd")
    training.add_argument("--cache-dir", type=Path,
                          help="reuse validated replay captures and save newly captured replays here")
    training.add_argument("--cache-only", action="store_true",
                          help="require every replay to be cached; never launch the game")
    live = commands.add_parser("play")
    live.add_argument("checkpoint", type=Path)
    live.add_argument("--stage", help="stage ID (default: holdout stage)")
    live.add_argument("--opponent", default="lloyd", help="CPU character ID")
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
            train([args.train_replay, *args.extra_train], args.holdout_replay, args.checkpoint,
                  mixed_opponents=args.mixed_opponents, cache_dir=args.cache_dir,
                  cache_only=args.cache_only, gru_epochs=args.gru_epochs, embed_states=args.embed_states,
                  autoregressive=args.autoregressive, match_context=args.match_context,
                  fixed_settings=args.fixed_settings, stateful=args.stateful,
                  mirror=args.mirror, geometry=args.geometry, embed_moves=args.embed_moves,
                  wandb_project=args.wandb_project, hidden_size=args.hidden_size, layers=args.layers,
                  save_best=args.save_best, residual_head=args.residual_head, tx_like=args.tx_like)
        else:
            if args.max_ticks < 1:
                parser.error("--max-ticks must be positive")
            play(args.checkpoint, args.max_ticks, args.cpu_level, args.visible,
                 args.temperature, args.seed, stage=args.stage, opponent=args.opponent)
    finally:
        stop_game()


if __name__ == "__main__":
    main()
