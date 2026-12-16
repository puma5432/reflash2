#!/usr/bin/env python3
"""Train and play an SSF2 behavioral cloning baseline."""

from __future__ import annotations

import argparse
from collections import Counter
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
CACHE_VERSION = 1
STATE_FEATURES = [*FEATURE_NAMES, "me_state", "opp_state"]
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


def collect(env: SSF2Env, path: Path, *, embed_states: bool = False) -> ReplayPairs:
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
    if embed_states:
        ids = np.asarray([action_states(row, slot + 1) for row in episode.frames], dtype=np.float32)
        obs = np.concatenate((obs, ids), axis=1)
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


def load_capture(path: Path, replay: SSFRec, *, embed_states: bool = False) -> ReplayPairs:
    try:
        with np.load(path, allow_pickle=False) as data:
            x, y, previous = data["x"], data["y"], data["previous"]
            stage = data["stage"].item()
            n = replay.frame_count - 1
            width = len(STATE_FEATURES) if embed_states else OBS_DIM
            if (n < 2 or x.shape != (n, width) or y.shape != (n, len(BITS))
                    or previous.shape != y.shape or x.dtype != np.float32
                    or y.dtype != np.float32 or previous.dtype != np.bool_
                    or not np.isfinite(x).all() or not np.all((y == 0) | (y == 1))
                    or not isinstance(stage, str) or stage != replay.match_settings.stage):
                raise ValueError("unexpected shapes, values, or stage")
            if embed_states:
                ids = x[:, OBS_DIM:]
                if not np.all((ids >= 0) & (ids < STATE_COUNT) & (ids == np.floor(ids))):
                    raise ValueError("invalid cached CState IDs")
    except (OSError, EOFError, BadZipFile, KeyError, ValueError, TypeError) as exc:
        raise ValueError(f"{path}: invalid replay cache; remove it and recapture ({exc})") from exc
    return torch.from_numpy(x), torch.from_numpy(y), previous, stage


def save_capture(path: Path, pairs: ReplayPairs) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    x, y, previous, stage = pairs
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
        pending = Path(temp.name)
        try:
            np.savez(temp, x=x.numpy(), y=y.numpy(), previous=previous, stage=stage)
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


class ButtonDependencies(nn.Module):
    """Condition each button's logit on earlier choices within the same tick."""

    def __init__(self) -> None:
        super().__init__()
        names = [BIT_NAMES[b] for b in BITS]
        first = ["RIGHT", "LEFT", "UP", "DOWN", "DASH", "JUMP"]
        self.order = [names.index(n) for n in first + [n for n in names if n not in first]]
        self.weights = nn.Parameter(torch.zeros(len(BITS), len(BITS)))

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


class GRUPolicy(nn.Module):
    def __init__(self, embed_states: bool = False, *, autoregressive: bool = False,
                 context_dim: int = 0) -> None:
        super().__init__()
        self.state_embedding = nn.Embedding(STATE_COUNT, EMBED_DIM) if embed_states else None
        width = OBS_DIM + len(BITS) + (2 * EMBED_DIM if embed_states else 0)
        self.gru = nn.GRU(width + context_dim, 256, num_layers=2, batch_first=True)
        self.head = nn.Linear(256, len(BITS))
        self.dependencies = ButtonDependencies() if autoregressive else None

    def forward(self, inputs: torch.Tensor, hidden: torch.Tensor | None = None
                ) -> tuple[torch.Tensor, torch.Tensor]:
        if self.state_embedding is not None:
            obs = inputs[..., :OBS_DIM]
            ids = inputs[..., OBS_DIM:OBS_DIM + 2]
            buttons = inputs[..., OBS_DIM + 2:]
            embedded = self.state_embedding(ids.long()).flatten(-2)
            inputs = torch.cat((obs, embedded, buttons), dim=-1)
        outputs, hidden = self.gru(inputs, hidden)
        return self.head(outputs), hidden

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


def train_gru(training: list[ReplayPairs], holdout: ReplayPairs, train_names: list[str],
              holdout_name: str, checkpoint: Path, epochs: int, *, autoregressive: bool = False,
              opponents: list[str] | None = None) -> None:
    vocab = contexts = val_context = None
    if opponents is not None:
        matches = [(pairs[3], opp) for pairs, opp in zip(training, opponents, strict=True)]
        vocab = match_vocab(matches)
        contexts = [match_features(vocab, *match) for match in matches]
        val_context = match_features(vocab, holdout[3], "lloyd")
    inputs, targets, valid = sequence_windows(training, contexts=contexts)
    embed_states = training[0][0].shape[1] == len(STATE_FEATURES)
    model = GRUPolicy(embed_states, autoregressive=autoregressive,
                      context_dim=0 if val_context is None else val_context.numel())
    optimizer = torch.optim.Adam(model.parameters(), lr=0.0003)
    loss_fn = nn.BCEWithLogitsLoss()
    count = int(valid.sum())
    print(f"GRU: {sum(p.numel() for p in model.parameters()):,} parameters; "
          f"{count:,} pairs from {len(training)} replays")
    for epoch in range(epochs):
        total = 0.0
        for batch in torch.randperm(len(inputs)).split(32):
            optimizer.zero_grad()
            logits, _ = model(inputs[batch])
            if model.dependencies is not None:
                logits = model.dependencies(logits, targets[batch])
            mask = valid[batch]
            loss = loss_fn(logits[mask], targets[batch][mask])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            total += loss.item() * int(mask.sum())
        print(f"Epoch {epoch + 1}/{epochs}: BCE {total / count:.5f}", flush=True)

    model.eval()
    with torch.inference_mode():
        logits, _ = model(sequence_inputs(holdout, val_context).unsqueeze(0))
        print("Holdout with human input history, deterministic threshold:")
        compare(model.generate(logits[0]).bool().numpy(), holdout[2], holdout[1].numpy().astype(bool))
    torch.save({"architecture": "gru", "epochs": epochs, "weights": model.state_dict(),
                "autoregressive": autoregressive, "match_vocab": vocab,
                "features": STATE_FEATURES if embed_states else FEATURE_NAMES,
                "bits": BITS.tolist(), "stage": holdout[3],
                "train_replays": train_names, "holdout_replay": holdout_name}, checkpoint)
    print(f"Saved {checkpoint}")


def train(train_paths: list[Path], test_path: Path, checkpoint: Path, *,
          mixed_opponents: bool = False, cache_dir: Path | None = None,
          cache_only: bool = False, gru_epochs: int | None = None,
          embed_states: bool = False, autoregressive: bool = False, match_context: bool = False) -> None:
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
            target = cache_dir / version / f"{digest}.npz"
            legacy = cache_dir / target.name
            if target.is_file():
                hit = target
            elif not embed_states and CACHE_VERSION == 1 and legacy.is_file():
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
    try:
        for path, replay, target, hit in captures[1:] + captures[:1]:
            if hit is not None:
                pairs = load_capture(hit, replay, embed_states=embed_states)
                print(f"{path.name}: {len(pairs[0]):,} pairs (cache hit)")
            else:
                if env is None:
                    env = SSF2Env(step_timeout=10)
                pairs = collect(env, path, embed_states=embed_states)
                if target is not None:
                    save_capture(target, pairs)
            datasets.append(pairs)
    finally:
        if env is not None:
            env.close()
    names = [path.name for path in train_paths]
    if gru_epochs is not None:
        opponents = ([next(c for c in replay.characters if c != "marth")
                      for _, replay, _, _ in captures[1:]] if match_context else None)
        train_gru(datasets[:-1], datasets[-1], names, test_path.name, checkpoint, gru_epochs,
                  autoregressive=autoregressive, opponents=opponents)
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
    embed_states = saved["features"] == STATE_FEATURES
    if saved["bits"] not in (BITS.tolist(), LEGACY_BITS) or not (embed_states or saved["features"] == FEATURE_NAMES):
        raise ValueError("Checkpoint uses an unsupported action or observation layout")
    output_bits = np.asarray(saved["bits"], dtype=np.int64)
    architecture = saved.get("architecture", "mlp")
    stage = stage if stage is not None else saved["stage"]
    vocab = saved.get("match_vocab")
    context = match_features(vocab, stage, opponent) if vocab is not None else torch.empty(0)
    if architecture == "gru" and saved["bits"] == BITS.tolist():
        model = GRUPolicy(embed_states, autoregressive=saved.get("autoregressive", False),
                          context_dim=context.numel())
    elif architecture == "mlp" and not embed_states:
        model = make_model(len(output_bits))
    else:
        raise ValueError("Unsupported checkpoint architecture or button layout")
    model.eval()
    model.load_state_dict(saved["weights"])
    hidden = None
    previous = torch.zeros(len(output_bits))
    generator = torch.Generator().manual_seed(seed)

    @torch.inference_mode()
    def policy(obs: np.ndarray) -> int:
        nonlocal hidden, previous
        x = features(obs)
        if isinstance(model, GRUPolicy):
            output, hidden = model(torch.cat((x, previous, context)).view(1, 1, -1), hidden)
            previous = model.generate(output[0, 0], temperature, generator)
        else:
            previous = choose(model(x), temperature, generator)
        return int(output_bits[previous.bool().numpy()].sum())

    return policy, stage, state_observation if embed_states else build_obs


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
    training.add_argument("--gru-epochs", type=int, help="train a GRU instead of the default MLP")
    training.add_argument("--autoregressive", action="store_true", help="condition buttons on earlier same-tick choices")
    training.add_argument("--match-context", action="store_true", help="include stage and opponent identity")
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
                  autoregressive=args.autoregressive, match_context=args.match_context)
        else:
            if args.max_ticks < 1:
                parser.error("--max-ticks must be positive")
            play(args.checkpoint, args.max_ticks, args.cpu_level, args.visible,
                 args.temperature, args.seed, stage=args.stage, opponent=args.opponent)
    finally:
        stop_game()


if __name__ == "__main__":
    main()
