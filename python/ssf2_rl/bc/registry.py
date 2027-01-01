"""Sequential model versioning, signature skins/tags, and JSON registry under models/registry.json."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from typing import Any

import torch

from .features import (
    EMBED_DIM,
    LEGACY_FEATURE_NAMES,
    LEGACY_MOVE_FEATURES,
    LEGACY_STATE_FEATURES,
    MOVE_FEATURES,
    STATE_FEATURES,
)

ALT_SKIN_SLOTS = 6
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def default_models_root() -> Path:
    return Path(__file__).resolve().parents[3] / "models"


def default_registry_path() -> Path:
    return default_models_root() / "registry.json"


def _clean_slug(slug: str) -> str:
    cleaned = _SLUG_RE.sub("-", slug.strip().lower()).strip("-")
    if not cleaned:
        raise ValueError(f"Expected a non-empty alphanumeric slug, got {slug!r}")
    return cleaned


def signature_costume(kind: str, version_num: int) -> int:
    """Deterministic alternate costume index in ``0..5`` (never ``-1`` base skin)."""
    offset = 0 if kind == "bc" else 3
    return (max(1, int(version_num)) - 1 + offset) % ALT_SKIN_SLOTS


def fallback_signature(stem: str) -> tuple[str, int]:
    """Derive a short uppercase in-game tag and deterministic alt skin for unregistered files."""
    digest = sha256(stem.encode("utf-8")).digest()
    costume = digest[0] % ALT_SKIN_SLOTS
    m = re.search(r"(bc|rl)[-_]?(\d{1,4})", stem, flags=re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}{int(m.group(2)):03d}", costume
    compact = re.sub(r"[^A-Za-z0-9]+", "", stem.removesuffix(".best").removesuffix(".latest")).upper()
    return (compact[:8] or "BOT"), costume


def _checkpoint_fighters_raw(saved: dict[str, Any]) -> list[str]:
    if saved.get("fighters"):
        return [str(f) for f in saved["fighters"]]
    vocab_f = (saved.get("match_vocab") or {}).get("fighters")
    if vocab_f:
        return [str(f) for f in vocab_f]
    if saved.get("fighter"):
        return [str(saved["fighter"])]
    return ["marth"]


def summarize_checkpoint(saved: dict[str, Any]) -> dict[str, Any]:
    """Extract human-readable architecture, feature schema, and metrics from a saved .pt dict."""
    from .checkpoints import coerce_checkpoint_payload

    saved = coerce_checkpoint_payload(saved)
    if "weights" not in saved or "features" not in saved or "bits" not in saved:
        raise ValueError("Expected a trained SSF2 policy checkpoint with 'weights', 'features', and 'bits'")

    kind = "rl" if isinstance(saved.get("self_play"), dict) else "bc"
    fighters = sorted(set(_checkpoint_fighters_raw(saved)))
    primary = "all" if len(fighters) > 1 else fighters[0]

    arch_name = str(saved.get("architecture", "mlp"))
    if arch_name in ("gru", "tx_like"):
        hs = int(saved.get("hidden_size", 256))
        ly = int(saved.get("layers", 2))
        head = (
            "lstm"
            if saved.get("lstm_head")
            else "res"
            if saved.get("residual_head")
            else "ar"
            if saved.get("autoregressive")
            else "indep"
        )
        architecture = f"{arch_name}({ly}x{hs},{head})"
    else:
        architecture = arch_name

    feats = saved["features"]
    is_v1 = feats in (LEGACY_FEATURE_NAMES, LEGACY_STATE_FEATURES, LEGACY_MOVE_FEATURES)
    parts = ["v1" if is_v1 else "v2"]
    edim = int(saved.get("embed_dim", EMBED_DIM))
    if feats in (MOVE_FEATURES, LEGACY_MOVE_FEATURES):
        mv_len = len(saved.get("motion_vocab") or {})
        parts.append(f"moves({mv_len},d{edim})" if edim != EMBED_DIM else f"moves({mv_len})")
    elif feats in (STATE_FEATURES, LEGACY_STATE_FEATURES):
        parts.append(f"states(d{edim})" if edim != EMBED_DIM else "states")
    if saved.get("geometry"):
        parts.append("geo")
    if saved.get("platforms"):
        parts.append("plat")
    if saved.get("mirror"):
        parts.append("mirror")
    vocab = saved.get("match_vocab")
    if isinstance(vocab, dict):
        parts.append("ctx")
        if "versions" in vocab:
            parts.append("ver")
    schema = "+".join(parts)

    bce_raw = saved.get("holdout_bce")
    bce = float(bce_raw) if isinstance(bce_raw, (int, float)) else None
    bits_len = len(saved.get("bits", []))
    total_bit_bce = round(bce * bits_len, 5) if bce is not None and bits_len else None
    train_replays = saved.get("train_replays")
    n_replays = len(train_replays) if isinstance(train_replays, list) else None
    sp_info = saved.get("self_play") if isinstance(saved.get("self_play"), dict) else None
    epochs = int(saved["epochs"]) if "epochs" in saved and saved["epochs"] is not None else None

    return {
        "kind": kind,
        "fighter": primary,
        "fighters": fighters,
        "architecture": architecture,
        "schema": schema,
        "epochs": epochs,
        "train_replays": n_replays,
        "holdout_bce": round(bce, 6) if bce is not None else None,
        "total_bit_bce": total_bit_bce,
        "rl_games": int(sp_info["games"]) if sp_info and "games" in sp_info else None,
        "rl_parent": str(sp_info["parent"]) if sp_info and sp_info.get("parent") else None,
    }


@dataclass(frozen=True)
class ModelRecord:
    id: str
    tag: str
    fighter: str
    fighters: list[str]
    kind: str
    version_num: int
    slug: str
    costume: int
    path: str
    sha256: str
    architecture: str
    schema: str
    epochs: int | None
    train_replays: int | None
    holdout_bce: float | None
    total_bit_bce: float | None
    parent: str | None
    created_at: str
    notes: str = ""

    def resolve_path(self, registry_path: Path | None = None) -> Path:
        reg = (registry_path or default_registry_path()).resolve()
        repo_root = reg.parent.parent
        candidate = Path(self.path)
        return candidate if candidate.is_absolute() else (repo_root / candidate)


def load_registry(registry_path: str | Path | None = None) -> list[ModelRecord]:
    reg_file = Path(registry_path) if registry_path is not None else default_registry_path()
    if not reg_file.is_file():
        return []
    payload = json.loads(reg_file.read_text())
    items = payload.get("models", []) if isinstance(payload, dict) else payload
    return [ModelRecord(**row) for row in items]


def save_registry(records: list[ModelRecord], registry_path: str | Path | None = None) -> Path:
    reg_file = Path(registry_path) if registry_path is not None else default_registry_path()
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "models": [asdict(r) for r in records]}
    tmp = reg_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    tmp.replace(reg_file)
    return reg_file


def register_model(
    source_path: str | Path,
    *,
    slug: str,
    kind: str | None = None,
    fighter: str | None = None,
    tag: str | None = None,
    costume: int | None = None,
    parent: str | None = None,
    notes: str = "",
    created_at: str | None = None,
    move: bool = False,
    registry_path: str | Path | None = None,
) -> ModelRecord:
    """Register a checkpoint with the next sequential ID (e.g. ``marth-bc004``) and copy/move into ``models/``."""
    src = Path(source_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {src}")
    reg_file = (Path(registry_path) if registry_path is not None else default_registry_path()).resolve()
    models_root = reg_file.parent
    repo_root = models_root.parent

    digest = sha256(src.read_bytes()).hexdigest()
    records = load_registry(reg_file)
    for existing in records:
        if existing.sha256 == digest:
            raise ValueError(
                f"Checkpoint {src.name} has identical SHA-256 ({digest[:12]}) to already-registered {existing.id} ({existing.path})"
            )

    saved = torch.load(src, map_location="cpu", weights_only=True)
    meta = summarize_checkpoint(saved)
    resolved_kind = (kind or meta["kind"]).lower()
    if resolved_kind not in ("bc", "rl"):
        raise ValueError(f"kind must be 'bc' or 'rl', got {resolved_kind!r}")
    resolved_fighter = (fighter or meta["fighter"]).lower()
    clean_slug = _clean_slug(slug)

    matching_nums = [
        r.version_num
        for r in records
        if r.fighter == resolved_fighter and r.kind == resolved_kind
    ]
    next_num = (max(matching_nums) + 1) if matching_nums else 1
    model_id = f"{resolved_fighter}-{resolved_kind}{next_num:03d}"
    resolved_tag = (tag.strip() if tag and tag.strip() else f"{resolved_kind.upper()}{next_num:03d}")
    resolved_costume = (
        signature_costume(resolved_kind, next_num)
        if costume is None
        else int(costume)
    )
    if resolved_costume < -1:
        raise ValueError(f"costume must be >= -1, got {resolved_costume}")

    dest_dir = models_root / resolved_kind
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = (dest_dir / f"{model_id}-{clean_slug}.pt").resolve()
    if src != dest:
        if dest.exists():
            raise FileExistsError(f"Destination model file already exists: {dest}")
        if move:
            shutil.move(str(src), str(dest))
        else:
            shutil.copy2(str(src), str(dest))

    try:
        rel_path = dest.relative_to(repo_root).as_posix()
    except ValueError:
        rel_path = str(dest)

    resolved_parent = parent
    if resolved_parent is None and meta["rl_parent"]:
        parent_name = meta["rl_parent"]
        for r in records:
            if Path(r.path).name == parent_name or r.id == parent_name:
                resolved_parent = r.id
                break
        else:
            resolved_parent = parent_name

    created = created_at or date.fromtimestamp(dest.stat().st_mtime).isoformat()
    record = ModelRecord(
        id=model_id,
        tag=resolved_tag,
        fighter=resolved_fighter,
        fighters=meta["fighters"],
        kind=resolved_kind,
        version_num=next_num,
        slug=clean_slug,
        costume=resolved_costume,
        path=rel_path,
        sha256=digest,
        architecture=meta["architecture"],
        schema=meta["schema"],
        epochs=meta["epochs"],
        train_replays=meta["train_replays"],
        holdout_bce=meta["holdout_bce"],
        total_bit_bce=meta["total_bit_bce"],
        parent=resolved_parent,
        created_at=created,
        notes=notes.strip(),
    )
    records.append(record)
    save_registry(records, reg_file)
    return record


def resolve_checkpoint(
    spec: str | Path,
    *,
    registry_path: str | Path | None = None,
) -> tuple[Path, ModelRecord | None]:
    """Resolve a registry ID (``marth-bc003``), selector (``marth:latest`` / ``marth:best``), or file path."""
    reg_file = (Path(registry_path) if registry_path is not None else default_registry_path()).resolve()
    records = load_registry(reg_file)
    raw = str(spec).strip()

    # 1) Exact ID match (e.g. "marth-bc003") or unambiguous tag match (e.g. "BC003").
    lowered = raw.lower()
    for r in records:
        if r.id.lower() == lowered:
            return r.resolve_path(reg_file), r
    tag_matches = [r for r in records if r.tag.lower() == lowered]
    if len(tag_matches) == 1:
        return tag_matches[0].resolve_path(reg_file), tag_matches[0]
    if len(tag_matches) > 1 and not Path(spec).expanduser().is_file():
        ids = ", ".join(r.id for r in tag_matches)
        raise ValueError(f"Ambiguous model tag {raw!r}; specify full ID ({ids})")

    # 2) Selector syntax: "<fighter>:latest", "<fighter>:latest-bc", "<fighter>:latest-rl", "<fighter>:best", "<fighter>:<tag>".
    if ":" in raw and not Path(spec).expanduser().exists():
        f_key, sel = [part.strip().lower() for part in raw.split(":", 1)]
        pool = [r for r in records if r.fighter == f_key or f_key in r.fighters]
        if not pool:
            raise ValueError(f"No registered models found for fighter {f_key!r}")
        if sel == "latest":
            chosen = pool[-1]
            return chosen.resolve_path(reg_file), chosen
        if sel in ("latest-bc", "bc"):
            bc_pool = [r for r in pool if r.kind == "bc"]
            if not bc_pool:
                raise ValueError(f"No registered BC models found for {f_key!r}")
            return bc_pool[-1].resolve_path(reg_file), bc_pool[-1]
        if sel in ("latest-rl", "rl"):
            rl_pool = [r for r in pool if r.kind == "rl"]
            if not rl_pool:
                raise ValueError(f"No registered RL models found for {f_key!r}")
            return rl_pool[-1].resolve_path(reg_file), rl_pool[-1]
        if sel == "best":
            scored = [r for r in pool if r.total_bit_bce is not None or r.holdout_bce is not None]
            if not scored:
                raise ValueError(f"No registered models with holdout BCE found for {f_key!r}")
            chosen = min(
                scored,
                key=lambda r: r.total_bit_bce if r.total_bit_bce is not None else float(r.holdout_bce or 1e9),
            )
            return chosen.resolve_path(reg_file), chosen
        by_tag = [r for r in pool if r.tag.lower() == sel]
        if len(by_tag) == 1:
            return by_tag[0].resolve_path(reg_file), by_tag[0]
        raise ValueError(f"Unknown model selector {raw!r}; expected :latest, :latest-bc, :latest-rl, :best, or :<TAG>")

    # 3) Filesystem path (also match back to registry by canonical path or SHA-256 so tag & costume auto-attach!).
    path = Path(spec).expanduser()
    if not path.is_file():
        models_root = reg_file.parent
        for candidate in (
            models_root / "bc" / raw,
            models_root / "bc" / f"{raw}.pt",
            models_root / "rl" / raw,
            models_root / "rl" / f"{raw}.pt",
            models_root / raw,
            models_root / f"{raw}.pt",
        ):
            if candidate.is_file():
                path = candidate
                break
    if not path.is_file():
        if isinstance(spec, Path) or raw.endswith(".pt") or "/" in raw or "\\" in raw:
            return path, None
        known = ", ".join(r.id for r in records) or "(none registered)"
        raise FileNotFoundError(f"Unknown model ID {spec!r}. Registered models: {known}")
    resolved = path.resolve()
    for r in records:
        if r.resolve_path(reg_file).resolve() == resolved:
            return path, r
    digest = sha256(resolved.read_bytes()).hexdigest()
    for r in records:
        if r.sha256 == digest:
            return path, r
    return path, None


def format_models_table(records: list[ModelRecord]) -> str:
    if not records:
        return "No models registered in models/registry.json."
    headers = ("ID", "Tag", "Skin", "Arch", "Schema", "Replays", "BCE (bit)", "Path")
    rows = [
        (
            r.id,
            r.tag,
            str(r.costume),
            r.architecture,
            r.schema,
            "-" if r.train_replays is None else f"{r.train_replays:,}",
            "-"
            if r.holdout_bce is None
            else f"{r.holdout_bce:.5f}" + (f" ({r.total_bit_bce:.3f})" if r.total_bit_bce is not None else ""),
            r.path,
        )
        for r in records
    ]
    widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)
    lines = [fmt.format(*headers), sep, *(fmt.format(*row) for row in rows)]
    return "\n".join(lines)


def list_models(
    fighter: str | None = None,
    *,
    kind: str | None = None,
    print_table: bool = True,
    registry_path: str | Path | None = None,
) -> list[ModelRecord]:
    records = load_registry(registry_path)
    if fighter is not None:
        fk = fighter.strip().lower()
        records = [r for r in records if r.fighter == fk or fk in r.fighters]
    if kind is not None:
        kk = kind.strip().lower()
        records = [r for r in records if r.kind == kk]
    if print_table:
        print(format_models_table(records))
    return records
