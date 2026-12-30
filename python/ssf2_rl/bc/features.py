"""Observation features, control-bit encodings, stage geometry, and capture cache I/O."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

import numpy as np
import torch

from ..data.replay import SSFRec
from ..env.gym_env import SSF2Env
from ..game.controls import ALL_BITS, JUMP, JUMP2, JUMP3, SHIELD, SHIELD2, START, bit_name_map
from ..policy.observation import OBS_DIM as LEGACY_OBS_DIM, build_obs, chars_by_id, obs_feature_names, pick_chars

BIT_NAMES = bit_name_map()
SETTING_NAMES = frozenset({"TAP_JUMP", "AUTO_DASH", "DT_DASH"})
LEGACY_BITS = sorted(BIT_NAMES.keys() - {START})
LEGACY_19_BITS = np.asarray([bit for bit in LEGACY_BITS if bit not in {JUMP2, JUMP3}], dtype=np.int64)
BITS = np.asarray([bit for bit in LEGACY_19_BITS if bit != SHIELD2], dtype=np.int64)
LABEL_MASKS = np.where(
    BITS == JUMP,
    JUMP | JUMP2 | JUMP3,
    np.where(BITS == SHIELD, SHIELD | SHIELD2, BITS),
)
LEGACY_FEATURE_NAMES = obs_feature_names()
COMBAT_PROJ_FEATURES = [
    "me_invincible",
    "me_intangible",
    "me_hitlag",
    "me_iasa",
    "me_jumps_left",
    "me_holding_item",
    "opp_invincible",
    "opp_intangible",
    "opp_hitlag",
    "opp_iasa",
    "opp_jumps_left",
    "opp_holding_item",
    "opp_proj_active",
    "opp_proj_dx",
    "opp_proj_dy",
    "opp_proj_vx",
    "opp_proj_vy",
    "me_proj_active",
    "me_proj_dx",
    "me_proj_dy",
    "me_proj_vx",
    "me_proj_vy",
]
FEATURE_NAMES = [*LEGACY_FEATURE_NAMES, *COMBAT_PROJ_FEATURES]
OBS_DIM = len(FEATURE_NAMES)
CLOCK_COLUMNS = [FEATURE_NAMES.index(name) for name in ("frame", "paused")]
GAMEPLAY_COLUMNS = np.asarray([BIT_NAMES[bit] not in SETTING_NAMES for bit in BITS])
LEGACY_GAMEPLAY_COLUMNS = np.asarray([BIT_NAMES[bit] not in SETTING_NAMES for bit in LEGACY_19_BITS])
# Bump when capture, feature encoding, or label alignment changes.
GAME_BITS = BITS[GAMEPLAY_COLUMNS]
LEGACY_GAME_BITS = LEGACY_19_BITS[LEGACY_GAMEPLAY_COLUMNS]
SETTING_BITS = BITS[~GAMEPLAY_COLUMNS]
CACHE_VERSION = 2
LEGACY_STATE_FEATURES = [*LEGACY_FEATURE_NAMES, "me_state", "opp_state"]
LEGACY_MOVE_FEATURES = [
    *LEGACY_STATE_FEATURES,
    "me_animation",
    "opp_animation",
    "me_move",
    "opp_move",
    "me_frame_num",
    "opp_frame_num",
]
STATE_FEATURES = [*FEATURE_NAMES, "me_state", "opp_state"]
MOVE_FEATURES = [
    *STATE_FEATURES,
    "me_animation",
    "opp_animation",
    "me_move",
    "opp_move",
    "me_frame_num",
    "opp_frame_num",
]
STATE_COUNT = 59  # CState.IDLE through CState.LOCKED
EMBED_DIM = 16
ReplayPairs = tuple[torch.Tensor, torch.Tensor, np.ndarray, str]

_SHIELD_COL = int(np.flatnonzero(BITS == SHIELD)[0])
_LEGACY_SHIELD2_COL = int(np.flatnonzero(LEGACY_19_BITS == SHIELD2)[0])
_ME_X = FEATURE_NAMES.index("me_x")
_ME_Y = FEATURE_NAMES.index("me_y")
_OPP_X = FEATURE_NAMES.index("opp_x")
_OPP_Y = FEATURE_NAMES.index("opp_y")
_REL_DX = FEATURE_NAMES.index("rel_dx")
_REL_DY = FEATURE_NAMES.index("rel_dy")
_REL_DIST = FEATURE_NAMES.index("rel_dist")
_MIRROR_PROJ_COLS = [
    FEATURE_NAMES.index(name)
    for name in ("opp_proj_dx", "opp_proj_vx", "me_proj_dx", "me_proj_vx")
]

# Left and right hang X, then hang Y, measured in training replays (positive Y down).
LEDGES = {
    "battlefield": (-259.6, 262.7, 134.2),
    "battlefield2": (-270.6, 265.7, 133.2),
    "finaldestination": (-233.85, 235.45, 133.3),
    "waitingroom": (150.6, 661.8, 287.15),
    "pokemoncolosseum": (-321.0, 262.4, -344.1),
    "dreamland": (-84.8, 501.5, 140.1),
    "yoshisstory": (43.4, 462.25, 153.0),
    "smashville": (-16.95, 466.25, 156.575),
    "towerofsalvation": (-17.1, 495.9, 175.9),
    "warioware": (37.5, 425.5, 191.1),
}
MIRROR_STAGES = {
    "battlefield",
    "battlefield2",
    "finaldestination",
    "waitingroom",
    "pokemoncolosseum",
    "dreamland",
    "yoshisstory",
    "smashville",
    "warioware",
}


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


def _combat_vec(fighter: dict) -> list[float]:
    hitlag = min(1.0, max(0.0, float(fighter.get("hitLag", 0.0))) / 20.0)
    max_jump = int(fighter.get("maxJump", 2))
    jumps_left = min(1.0, max(0.0, float(max_jump - int(fighter.get("jumpCount", 0)))) / 5.0)
    return [
        1.0 if fighter.get("invincible") else -1.0,
        1.0 if fighter.get("intangible") else -1.0,
        hitlag,
        1.0 if fighter.get("atkIASA") else -1.0,
        jumps_left,
        1.0 if fighter.get("holdingItem") else -1.0,
    ]


def _nearest_proj_vec(projs: list[dict], anchor: dict, predicate) -> list[float]:
    ax, ay = float(anchor["x"]), float(anchor["y"])
    best = None
    best_d2 = float("inf")
    for proj in projs:
        if not predicate(proj):
            continue
        dx = float(proj["x"]) - ax
        dy = float(proj["y"]) - ay
        d2 = dx * dx + dy * dy
        if d2 < best_d2:
            best_d2 = d2
            best = (dx, dy, float(proj.get("xs", 0.0)), float(proj.get("ys", 0.0)))
    if best is None:
        return [0.0, 0.0, 0.0, 0.0, 0.0]
    dx, dy, xs, ys = best
    return [
        1.0,
        dx / 400.0,
        dy / 400.0,
        max(-1.0, min(1.0, xs / 25.0)),
        max(-1.0, min(1.0, ys / 25.0)),
    ]


def combat_projectile_features(frame: dict, player_id: int) -> np.ndarray:
    chars = {c["id"]: c for c in frame.get("chars", ()) if isinstance(c, dict) and "id" in c}
    me = chars.get(player_id)
    opp_id = next((cid for cid in chars if cid != player_id), None)
    opp = chars.get(opp_id) if opp_id is not None else None
    if me is None or opp is None or "x" not in me or "x" not in opp:
        return np.zeros((len(COMBAT_PROJ_FEATURES),), dtype=np.float32)
    projs = frame.get("projs") or []
    me_id = me["id"]
    values = (
        _combat_vec(me)
        + _combat_vec(opp)
        + _nearest_proj_vec(projs, me, lambda p: p.get("owner") != me_id)
        + _nearest_proj_vec(projs, opp, lambda p: p.get("owner") == me_id)
    )
    return np.asarray(values, dtype=np.float32)


def bc_observation(frame: dict, player_id: int) -> np.ndarray:
    return np.concatenate((build_obs(frame, player_id), combat_projectile_features(frame, player_id)))


def legacy_state_observation(frame: dict, player_id: int) -> np.ndarray:
    ids = np.asarray(action_states(frame, player_id), dtype=np.float32)
    return np.concatenate((build_obs(frame, player_id), ids))


def state_observation(frame: dict, player_id: int) -> np.ndarray:
    ids = np.asarray(action_states(frame, player_id), dtype=np.float32)
    return np.concatenate((bc_observation(frame, player_id), ids))


def unclip_relative_columns(obs: np.ndarray) -> None:
    dx = obs[..., _OPP_X] - obs[..., _ME_X]
    dy = obs[..., _OPP_Y] - obs[..., _ME_Y]
    obs[..., _REL_DX] = dx
    obs[..., _REL_DY] = dy
    obs[..., _REL_DIST] = np.hypot(dx, dy)


def unclip_positions(obs: np.ndarray, frame: dict, player_id: int) -> None:
    me, opp = pick_chars(frame, player_id)
    if me is None or opp is None:
        raise ValueError("Stage features require two fighters")
    for prefix, fighter in (("me", me), ("opp", opp)):
        for axis in ("x", "y"):
            obs[FEATURE_NAMES.index(f"{prefix}_{axis}")] = fighter[axis] / 400.0
    unclip_relative_columns(obs)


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
    if x.shape[1] >= OBS_DIM:
        mirrored[:, _MIRROR_PROJ_COLS] *= -1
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
    return (
        me["animation"] or "",
        opp["animation"] or "",
        me["move"] or "",
        opp["move"] or "",
        me["frameNum"],
        opp["frameNum"],
    )


def motion_ids(labels: list[str], vocab: dict[str, int], learn: bool) -> list[int]:
    # 0 is unseen, 1 is absent (e.g. not attacking).
    return [
        vocab.setdefault(label, len(vocab) + 1) if learn else vocab.get(label, 0)
        for label in labels
    ]


def fighter_matches(
    replay: SSFRec,
    path: Path,
    fighters: tuple[str, ...] = ("marth",),
) -> list[tuple[int, str, str]]:
    active = [(i, p) for i, p in enumerate(replay.player_settings) if p.exist and p.character]
    allowed = None if "all" in fighters else {f.lower() for f in fighters}
    humans = [
        (i, p.character)
        for i, p in active
        if p.human and p.character and p.character != "random"
        and (allowed is None or p.character in allowed)
    ]
    if len(active) != 2 or not humans:
        target_label = (
            "human fighter"
            if allowed is None
            else f"human {fighters[0].title()}"
            if len(fighters) == 1
            else f"human in {sorted(allowed)}"
        )
        raise ValueError(f"{path.name}: expected two players with at least one {target_label}")
    matches = []
    for slot, fighter in humans:
        opponent = next(p.character for i, p in active if i != slot)
        if not opponent:
            raise ValueError(f"{path.name}: missing opponent character")
        matches.append((slot, fighter, opponent))
    return matches


def marth_match(replay: SSFRec, path: Path) -> list[tuple[int, str]]:
    return [(slot, opponent) for slot, _, opponent in fighter_matches(replay, path, ("marth",))]


def saved_controls(replay: SSFRec, slot: int, path: Path) -> np.ndarray:
    stream = np.asarray(replay.controls_for_player(slot), dtype=np.int64)
    saved = np.repeat(stream[::2], stream[1::2]) if replay.optimized else stream
    if len(saved) != replay.frame_count or len(saved) < 3 or np.any(saved & ~ALL_BITS):
        raise ValueError(f"{path.name}: invalid saved input stream")
    return saved


def valid_saved_stream(replay: SSFRec, slot: int, *, fixed_settings: bool = False) -> bool:
    try:
        saved = saved_controls(replay, slot, Path("replay.ssfrec"))
    except ValueError:
        return False
    changes = np.flatnonzero((saved[1:-1] != saved[:-2]) | (saved[1:-1] != saved[2:])) + 1
    if not changes.size:
        return False
    if fixed_settings:
        settings = encode_inputs(saved)[:, ~GAMEPLAY_COLUMNS]
        if not (settings == settings[0]).all():
            return False
    return True


def extract_pairs(
    episode,
    replay: SSFRec,
    path: Path,
    *,
    slot: int,
    embed_states: bool = False,
    unclipped: bool = False,
    motion: list[str] | None = None,
) -> ReplayPairs:
    saved = saved_controls(replay, slot, path)
    if any(row["frame"] != i or len(row["chars"]) != 2 for i, row in enumerate(episode.frames, 1)):
        raise ValueError(f"{path.name}: expected contiguous two-player ticks")
    if len(episode) != len(saved):
        raise ValueError(f"{path.name}: expected {len(saved)} ticks, captured {len(episode)}")
    base_obs, captured = episode.to_bc_dataset(slot + 1)
    extra = np.stack([combat_projectile_features(row, slot + 1) for row in episode.frames])
    obs = np.concatenate((base_obs, extra), axis=1)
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
    print(f"{path.name} P{slot + 1}: {len(saved) - 1:,} pairs; "
          f"{scores[1]:.1%} same-tick agreement near input changes")
    labels = encode_inputs(saved)
    return features(obs[:-1]), torch.from_numpy(labels[1:].astype(np.float32)), labels[:-1], stage


def collect(
    env: SSF2Env,
    path: Path,
    *,
    slot: int,
    embed_states: bool = False,
    unclipped: bool = False,
    motion: list[str] | None = None,
    fighters: tuple[str, ...] = ("marth",),
) -> ReplayPairs:
    replay = SSFRec.from_path(path)
    if slot not in [index for index, _, _ in fighter_matches(replay, path, fighters)]:
        raise ValueError(f"{path.name}: player {slot + 1} is not an eligible human {fighters}")
    saved_controls(replay, slot, path)
    timeout = max(60.0, replay.frame_count / 150.0)
    episode = env.replay_ssfrec(str(path), speed="fast", timeout=timeout)
    return extract_pairs(
        episode,
        replay,
        path,
        slot=slot,
        embed_states=embed_states,
        unclipped=unclipped,
        motion=motion,
    )


def _fold_legacy_shield2(y: np.ndarray, previous: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    if y.shape[1] == len(BITS):
        return y, previous
    assert _LEGACY_SHIELD2_COL == len(BITS)
    merged_y = y[:, :len(BITS)].copy()
    merged_y[:, _SHIELD_COL] = np.maximum(merged_y[:, _SHIELD_COL], y[:, _LEGACY_SHIELD2_COL])
    merged_prev = previous[:, :len(BITS)].copy()
    merged_prev[:, _SHIELD_COL] |= previous[:, _LEGACY_SHIELD2_COL]
    return merged_y, merged_prev


def load_capture(
    path: Path,
    replay: SSFRec,
    *,
    embed_states: bool = False,
    motion: list[str] | None = None,
    unclipped: bool | None = None,
) -> ReplayPairs:
    try:
        with np.load(path, allow_pickle=False) as data:
            x, y, previous = data["x"], data["y"], data["previous"]
            stage = data["stage"].item()
            n = replay.frame_count - 1
            if motion is not None:
                expected_widths = (len(MOVE_FEATURES), len(LEGACY_MOVE_FEATURES))
            elif embed_states:
                expected_widths = (len(STATE_FEATURES), len(LEGACY_STATE_FEATURES))
            else:
                expected_widths = (OBS_DIM, LEGACY_OBS_DIM)
            valid_y_widths = (len(BITS), len(LEGACY_19_BITS))
            if (
                n < 2
                or x.ndim != 2
                or x.shape[0] != n
                or x.shape[1] not in expected_widths
                or y.ndim != 2
                or y.shape[0] != n
                or y.shape[1] not in valid_y_widths
                or previous.shape != y.shape
                or x.dtype != np.float32
                or y.dtype != np.float32
                or previous.dtype != np.bool_
                or not np.isfinite(x).all()
                or not np.all((y == 0) | (y == 1))
                or not isinstance(stage, str)
                or stage != replay.match_settings.stage
            ):
                raise ValueError("unexpected shapes, values, or stage")
            base_dim = LEGACY_OBS_DIM if x.shape[1] == expected_widths[1] else OBS_DIM
            if embed_states:
                ids = x[:, base_dim : base_dim + 2]
                if not np.all((ids >= 0) & (ids < STATE_COUNT) & (ids == np.floor(ids))):
                    raise ValueError("invalid cached CState IDs")
            if motion is not None:
                labels = data["motion"]
                ids = x[:, -6:-2]
                if (
                    not embed_states
                    or motion
                    or labels.ndim != 1
                    or labels.dtype.kind != "U"
                    or not len(labels)
                    or labels[0] != ""
                    or len(set(labels)) != len(labels)
                    or not np.all((ids >= 1) & (ids <= len(labels)) & (ids == np.floor(ids)))
                    or (x[:, -2:] < 0).any()
                ):
                    raise ValueError("invalid cached motion data")
                motion.extend(labels.tolist())
            y, previous = _fold_legacy_shield2(y, previous)
            is_unclipped = ("-unclipped" in path.parent.name) if unclipped is None else unclipped
            if is_unclipped:
                x = x.copy()
                unclip_relative_columns(x)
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


def match_vocab(matches: list[tuple[str, str]]) -> dict[str, list[str]]:
    return {
        "stages": sorted({s for s, _ in matches}),
        "opponents": sorted({c for _, c in matches if c != "random"}),
    }


def match_features(
    vocab: dict[str, list[str]],
    stage: str,
    opponent: str,
    fighter: str = "marth",
) -> torch.Tensor:
    return torch.tensor(
        [s == stage for s in vocab["stages"]]
        + [c == opponent for c in vocab["opponents"]]
        + [c == fighter for c in vocab.get("fighters", [])],
        dtype=torch.float32,
    )


def controller_profile(pairs: ReplayPairs) -> int:
    _, targets, previous, _ = pairs
    settings = previous[:, ~GAMEPLAY_COLUMNS]
    if not np.all(settings == settings[0]) or not np.all(targets.numpy()[:, ~GAMEPLAY_COLUMNS] == settings[0]):
        raise ValueError("Fixed settings require a constant controller profile within each replay")
    return int(SETTING_BITS[settings[0]].sum())


def ratio(numerator: int, denominator: int, spec: str = ".1%") -> str:
    return format(numerator / denominator, spec) if denominator else "n/a"


def compare(model: np.ndarray, repeat: np.ndarray, actual: np.ndarray) -> None:
    actual_presses = actual & ~repeat
    for name, predicted in (("Model", model), ("Repeat previous saved input", repeat)):
        tp = np.count_nonzero(predicted & actual, axis=0)
        pred_count = np.count_nonzero(predicted, axis=0)
        support = np.count_nonzero(actual, axis=0)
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


def holdout_metrics(predicted: np.ndarray, previous: np.ndarray, actual: np.ndarray) -> dict:
    presses = predicted & ~previous
    hits = int((presses & actual).sum())
    predicted_count, actual_count = int(presses.sum()), int((actual & ~previous).sum())
    total = int(predicted.sum() + actual.sum())
    metrics = {
        "holdout/exact": float((predicted == actual).all(axis=1).mean()),
        "holdout/new_press_hits": hits,
        "holdout/new_press_predictions": predicted_count,
        "holdout/new_press_actual": actual_count,
    }
    if total:
        metrics["holdout/micro_f1"] = 2 * int((predicted & actual).sum()) / total
    if predicted_count:
        metrics["holdout/new_press_precision"] = hits / predicted_count
    if actual_count:
        metrics["holdout/new_press_recall"] = hits / actual_count
    return metrics


def tracking_run(project: str | None, config: dict):
    if project is None:
        return nullcontext()
    try:
        import wandb
    except ImportError as exc:
        raise RuntimeError("Install tracking with pip install -e './python[tracking]'") from exc
    return wandb.init(
        project=project,
        config=config,
        settings=wandb.Settings(disable_git=True, disable_code=True, console="off"),
    )
