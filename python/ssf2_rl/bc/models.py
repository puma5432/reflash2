"""Supervised and RL policy architectures, button heads, and window batching."""

from __future__ import annotations

from collections import deque

import numpy as np
import torch
from torch import nn

from .features import (
    BITS,
    BIT_NAMES,
    EMBED_DIM,
    FEATURE_NAMES,
    GAMEPLAY_COLUMNS,
    LEDGES,
    LEGACY_MOVE_FEATURES,
    MIRROR_STAGES,
    MOVE_FEATURES,
    OBS_DIM,
    PLATFORMS,
    PLATFORM_DIM,
    ReplayPairs,
    SETTING_NAMES,
    STATE_COUNT,
    stage_ledges,
    stage_platforms,
)
from .shards import ShardReader

_ME_X = FEATURE_NAMES.index("me_x")
_ME_Y = FEATURE_NAMES.index("me_y")
_OPP_X = FEATURE_NAMES.index("opp_x")
_OPP_Y = FEATURE_NAMES.index("opp_y")
_REL_DX = FEATURE_NAMES.index("rel_dx")
_FACING_ALIGN = FEATURE_NAMES.index("facing_align")
_MIRROR_NEG_BASE_COLS = [
    FEATURE_NAMES.index(name)
    for name in ("me_nxs", "me_facing", "opp_nxs", "opp_facing", "rel_dx")
]
_MIRROR_PROJ_COLS = [
    FEATURE_NAMES.index(name)
    for name in ("opp_proj_dx", "opp_proj_vx", "me_proj_dx", "me_proj_vx")
]
_BUTTON_SWAPS = {"LEFT": "RIGHT", "RIGHT": "LEFT", "C_LEFT": "C_RIGHT", "C_RIGHT": "C_LEFT"}
_BIT_NAME_LIST = [BIT_NAMES[b] for b in BITS]
_MIRROR_BUTTON_ORDER = [_BIT_NAME_LIST.index(_BUTTON_SWAPS.get(n, n)) for n in _BIT_NAME_LIST]
_MAX_PLATFORMS = max(len(segs) for segs in PLATFORMS.values())


def make_model(output_dim: int = len(BITS), input_dim: int = OBS_DIM) -> nn.Sequential:
    return nn.Sequential(
        nn.Linear(input_dim, 128),
        nn.ReLU(),
        nn.Linear(128, 128),
        nn.ReLU(),
        nn.Linear(128, output_dim),
    )


def training_device(name: str) -> torch.device:
    available = {
        "cuda": torch.cuda.is_available(),
        "mps": torch.backends.mps.is_available(),
        "cpu": True,
    }
    if name == "auto":
        name = next(key for key, enabled in available.items() if enabled)
    if not available.get(name):
        raise ValueError(f"Training device {name} unavailable; try --device cpu")
    return torch.device(name)


def choose(
    logits: torch.Tensor,
    temperature: float,
    generator: torch.Generator | None,
) -> torch.Tensor:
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

    def generate(
        self,
        base: torch.Tensor,
        temperature: float,
        generator: torch.Generator | None,
    ) -> torch.Tensor:
        result = torch.empty_like(base)
        ordered = torch.zeros_like(base)
        for i, button in enumerate(self.order):
            logit = base[..., button] + (ordered[..., :i] * self.weights[i, :i]).sum(-1)
            ordered[..., i] = choose(logit, temperature, generator)
            result[..., button] = ordered[..., i]
        return result


class ConditionedButtons(nn.Module):
    """Decode a single tick in button order, teaching or sampling each decision."""

    width: int

    def __init__(self, bits: np.ndarray) -> None:
        super().__init__()
        self.order = button_order(bits)
        self.readers = nn.ModuleList(nn.Linear(self.width + 1, 1) for _ in bits)

    def advance(
        self,
        index: int,
        bit: torch.Tensor,
        hidden: torch.Tensor,
        memory: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        raise NotImplementedError

    def _decode(
        self,
        base: torch.Tensor,
        targets: torch.Tensor | None,
        temperature: float,
        generator: torch.Generator | None,
    ) -> torch.Tensor:
        residual, previous = base.split([self.width, len(self.order)], dim=-1)
        memory = residual
        result = torch.empty_like(previous)
        for i, button in enumerate(self.order):
            features = torch.cat((residual, previous[..., button : button + 1]), dim=-1)
            logit = self.readers[i](features).squeeze(-1)
            if targets is None:
                bit = choose(logit, temperature, generator)
                result[..., button] = bit
            else:
                bit = targets[..., button]
                result[..., button] = logit
            if i + 1 < len(self.order):
                residual, memory = self.advance(i, bit, residual, memory)
        return result

    def forward(self, base: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        return self._decode(base, targets, 0, None)

    def generate(
        self,
        base: torch.Tensor,
        temperature: float,
        generator: torch.Generator | None,
    ) -> torch.Tensor:
        return self._decode(base, None, temperature, generator)


class ResidualButtons(ConditionedButtons):
    width = 128

    def __init__(self, bits: np.ndarray) -> None:
        super().__init__(bits)
        self.updates = nn.Parameter(torch.zeros(len(bits) - 1, 2, self.width))

    def advance(
        self,
        index: int,
        bit: torch.Tensor,
        hidden: torch.Tensor,
        memory: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        return hidden + self.updates[index][bit.long()], memory


class LSTMButtons(ConditionedButtons):
    width = 256

    def __init__(self, bits: np.ndarray) -> None:
        super().__init__(bits)
        self.outcomes = nn.Embedding(2 * (len(bits) - 1), 32)
        self.cell = nn.LSTMCell(32, self.width)

    def advance(
        self,
        index: int,
        bit: torch.Tensor,
        hidden: torch.Tensor,
        memory: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        # Batch frames independently; only the button axis is recurrent here.
        outcome = self.outcomes(2 * index + bit.long().reshape(-1))
        h, c = self.cell(outcome, (hidden.reshape(-1, self.width), memory.reshape(-1, self.width)))
        return h.reshape_as(hidden), c.reshape_as(memory)


class TransformerLikeBlock(nn.Module):
    def __init__(self, width: int) -> None:
        super().__init__()
        self.lstm = nn.LSTM(width, width, batch_first=True)
        projection = nn.Linear(4 * width, width)
        nn.init.zeros_(projection.weight)
        nn.init.zeros_(projection.bias)
        self.ff = nn.Sequential(
            nn.LayerNorm(width, eps=1e-6),
            nn.Linear(width, 4 * width),
            nn.GELU(approximate="tanh"),
            projection,
        )

    def forward(
        self,
        x: torch.Tensor,
        state: torch.Tensor | None,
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

    def forward(
        self,
        inputs: torch.Tensor,
        hidden: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        x = self.encoder(inputs)
        states = []
        for i, block in enumerate(self.blocks):
            # Pack h,c per layer so the same lane selection works for both backbones.
            x, state = block(x, None if hidden is None else hidden[2 * i : 2 * i + 2])
            states.append(state)
        return x, torch.cat(states, dim=0)


class GRUPolicy(nn.Module):
    def __init__(
        self,
        embed_states: bool = False,
        *,
        autoregressive: bool = False,
        context_dim: int = 0,
        fixed_settings: bool = False,
        motion_size: int = 0,
        hidden_size: int = 256,
        layers: int = 2,
        residual_head: bool = False,
        geometry: bool = False,
        platforms: bool = False,
        tx_like: bool = False,
        lstm_head: bool = False,
        embed_dim: int = EMBED_DIM,
        input_bits: np.ndarray = BITS,
        obs_dim: int = OBS_DIM,
    ) -> None:
        super().__init__()
        self.obs_dim = obs_dim
        self.embed_dim = embed_dim
        self.hidden_size = hidden_size
        self.layers = layers
        self.input_bits_count = len(input_bits)
        self.gameplay_columns = np.asarray([BIT_NAMES[b] not in SETTING_NAMES for b in input_bits])
        self.state_embedding = nn.Embedding(STATE_COUNT, embed_dim) if embed_states else None
        width = self.obs_dim + self.input_bits_count + (2 * embed_dim if embed_states else 0)
        self.motion_embedding = None
        if motion_size:
            if not embed_states:
                raise ValueError("Motion embeddings require action states")
            self.motion_embedding = nn.Embedding(motion_size, embed_dim, padding_idx=0)
            width += 4 * embed_dim + 2
        self.previous_start = (
            width
            - self.input_bits_count
            + (8 if geometry else 0)
            + (PLATFORM_DIM if platforms else 0)
        )
        input_size = self.previous_start + self.input_bits_count + context_dim
        if tx_like:
            self.tx = TransformerLike(input_size, hidden_size, layers)
        else:
            self.tx = None
            self.gru = nn.GRU(input_size, hidden_size, num_layers=layers, batch_first=True)
        bits = input_bits[self.gameplay_columns] if fixed_settings else input_bits
        self.fixed_settings = fixed_settings
        if residual_head and lstm_head:
            raise ValueError("Residual and LSTM heads are mutually exclusive")
        head_width = (
            LSTMButtons.width
            if lstm_head
            else ResidualButtons.width
            if residual_head
            else len(bits)
        )
        self.head = nn.Linear(hidden_size, head_width)
        self.dependencies = (
            LSTMButtons(bits)
            if lstm_head
            else ResidualButtons(bits)
            if residual_head
            else ButtonDependencies(bits)
            if autoregressive
            else None
        )

    def initial_state(
        self,
        batch_size: int = 1,
        device: torch.device | None = None,
        dtype: torch.dtype | None = None,
    ) -> torch.Tensor:
        param = self.head.weight
        dev = param.device if device is None else device
        dt = param.dtype if dtype is None else dtype
        depth = 2 * self.layers if self.tx is not None else self.layers
        return torch.zeros((depth, batch_size, self.hidden_size), device=dev, dtype=dt)

    def encode(
        self,
        inputs: torch.Tensor,
        hidden: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if self.state_embedding is not None:
            obs = inputs[..., : self.obs_dim]
            ids = inputs[..., self.obs_dim : self.obs_dim + 2]
            buttons = inputs[..., self.obs_dim + 2 :]
            embedded = self.state_embedding(ids.long()).flatten(-2)
            if self.motion_embedding is not None:
                motion = self.motion_embedding(buttons[..., :4].long()).flatten(-2)
                buttons = torch.cat((motion, buttons[..., 4:]), dim=-1)
            inputs = torch.cat((obs, embedded, buttons), dim=-1)
        backbone = self.tx if self.tx is not None else self.gru
        outputs, hidden = backbone(inputs, hidden)
        return outputs, hidden, inputs

    def head_from_encoded(self, outputs: torch.Tensor, embedded_inputs: torch.Tensor) -> torch.Tensor:
        base = self.head(outputs)
        if isinstance(self.dependencies, ConditionedButtons):
            previous = embedded_inputs[..., self.previous_start : self.previous_start + self.input_bits_count]
            if self.fixed_settings:
                previous = previous[..., self.gameplay_columns]
            base = torch.cat((base, previous), dim=-1)
        return base

    def forward(
        self,
        inputs: torch.Tensor,
        hidden: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        outputs, hidden, embedded = self.encode(inputs, hidden)
        return self.head_from_encoded(outputs, embedded), hidden

    def generate(
        self,
        logits: torch.Tensor,
        temperature: float = 0,
        generator: torch.Generator | None = None,
    ) -> torch.Tensor:
        if self.dependencies is not None:
            return self.dependencies.generate(logits, temperature, generator)
        return choose(logits, temperature, generator)


def sequence_inputs(pairs: ReplayPairs, context: torch.Tensor | None = None) -> torch.Tensor:
    x, _, previous, _ = pairs
    parts = [x, torch.from_numpy(previous).float()]
    if context is not None:
        parts.append(context.expand(len(x), -1))
    return torch.cat(parts, dim=-1)


def sequence_windows(
    training: list[ReplayPairs],
    length: int = 80,
    contexts: list[torch.Tensor] | None = None,
    *,
    gameplay_only: bool = False,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    if not training:
        raise ValueError("Expected at least one training sequence")
    first_x, first_y, first_prev, _ = training[0]
    ctx_dim = 0 if contexts is None else contexts[0].numel()
    in_dim = first_x.shape[1] + first_prev.shape[1] + ctx_dim
    out_dim = int(GAMEPLAY_COLUMNS.sum()) if gameplay_only else first_y.shape[1]
    total_windows = sum((len(pairs[0]) + length - 1) // length for pairs in training)
    inputs = torch.zeros((total_windows, length, in_dim), dtype=torch.float32)
    targets = torch.zeros((total_windows, length, out_dim), dtype=torch.float32)
    valid = torch.zeros((total_windows, length), dtype=torch.bool)
    row = 0
    for idx, pairs in enumerate(training):
        seq_in = sequence_inputs(pairs, contexts[idx] if contexts is not None else None)
        seq_out = pairs[1][:, GAMEPLAY_COLUMNS] if gameplay_only else pairs[1]
        for in_chunk, out_chunk in zip(seq_in.split(length), seq_out.split(length), strict=True):
            span = len(in_chunk)
            inputs[row, :span] = in_chunk
            targets[row, :span] = out_chunk
            valid[row, :span] = True
            row += 1
    return inputs, targets, valid


class LazyWindowStore:
    """Compact float16 / mmap sequence store that materializes float32 80-tick windows per mini-batch."""

    def __init__(
        self,
        training: list[ReplayPairs] | ShardReader,
        *,
        length: int = 80,
        mirror: bool = False,
        geometry: bool = False,
        platforms: bool = False,
        versions: list[str | None] | None = None,
        contexts: list[torch.Tensor] | None = None,
        gameplay_only: bool = False,
    ) -> None:
        if not training:
            raise ValueError("Expected at least one training sequence")
        self.length = length
        self.geometry = geometry
        self.platforms = platforms
        self.gameplay_only = gameplay_only
        self.contexts = contexts
        self.gameplay_mask = torch.from_numpy(GAMEPLAY_COLUMNS)

        if isinstance(training, ShardReader):
            self.shard: ShardReader | None = training
            n_orig = len(training)
            raw_x_dim = training.raw_x_dim
            self.has_moves = training.has_moves
            prev_dim = training.prev_width
            out_full_dim = training.bits_width
            self.xs: list[torch.Tensor] = []
            self.move_ids: list[torch.Tensor] | None = None
            self.move_times: list[torch.Tensor] | None = None
            self.ys: list[torch.Tensor] = []
            self.prevs: list[np.ndarray] = []
            self.stages: list[str] = list(training.stages)
            for st in self.stages:
                if geometry and st not in LEDGES:
                    raise ValueError(f"No measured ledges for {st}")
                if platforms and st not in PLATFORMS:
                    raise ValueError(f"No measured platforms for {st}")
            seq_lengths = [training.seq_len(idx) for idx in range(n_orig)]
            base_versions = versions if versions is not None else training.versions[:n_orig]
        else:
            self.shard = None
            raw_x_dim = training[0][0].shape[1]
            self.has_moves = raw_x_dim in (len(MOVE_FEATURES), len(LEGACY_MOVE_FEATURES))
            prev_dim = training[0][2].shape[1]
            out_full_dim = training[0][1].shape[1]
            self.xs = []
            self.move_ids = [] if self.has_moves else None
            self.move_times = [] if self.has_moves else None
            self.ys = []
            self.prevs = []
            self.stages = []

            # Pop from training in-place and store observations in float16 (preserving exact int32 motion IDs).
            n_orig = len(training)
            for _ in range(n_orig):
                x, y, previous, stage = training.pop(0)
                if geometry and stage not in LEDGES:
                    raise ValueError(f"No measured ledges for {stage}")
                if platforms and stage not in PLATFORMS:
                    raise ValueError(f"No measured platforms for {stage}")
                if self.has_moves:
                    assert self.move_ids is not None and self.move_times is not None
                    self.xs.append(x[:, :-6].to(torch.float16).contiguous())
                    self.move_ids.append(x[:, -6:-2].to(torch.int32).contiguous())
                    self.move_times.append(x[:, -2:].to(torch.float16).contiguous())
                else:
                    self.xs.append(x.to(torch.float16).contiguous())
                y_bool = y if y.dtype == torch.bool else (y > 0.5)
                self.ys.append(y_bool.contiguous())
                self.prevs.append(np.ascontiguousarray(previous, dtype=bool))
                self.stages.append(stage)
            seq_lengths = [len(t) for t in self.xs]
            base_versions = versions[:n_orig] if versions is not None else [None] * n_orig

        self.versions: list[str | None] = list(base_versions)
        self.raw_x_dim = raw_x_dim
        self.prev_dim = prev_dim
        self.out_full_dim = out_full_dim
        self.ctx_dim = 0 if contexts is None else contexts[0].numel()
        self.obs_with_geo_dim = (
            raw_x_dim + (8 if geometry else 0) + (PLATFORM_DIM if platforms else 0)
        )
        self.in_dim = self.obs_with_geo_dim + prev_dim + self.ctx_dim
        self.out_dim = int(GAMEPLAY_COLUMNS.sum()) if gameplay_only else out_full_dim

        # Precompute per-sequence stage ledge & platform lookup tables (already scaled by 1/400)
        # so fetch/transform_batch execute one vectorized tensor op per batch instead of B Python calls.
        lrh_rows = [
            stage_ledges(st, ver) if st in LEDGES else (0.0, 0.0, 0.0)
            for st, ver in zip(self.stages, self.versions)
        ]
        self.seq_lrh = torch.tensor(lrh_rows, dtype=torch.float32) / 400.0
        plat_buf = np.full((n_orig, _MAX_PLATFORMS, 3), 1e6, dtype=np.float32)
        has_plat_buf = np.zeros((n_orig,), dtype=bool)
        for idx, (st, ver) in enumerate(zip(self.stages, self.versions)):
            if st in PLATFORMS:
                segs = stage_platforms(st, ver)
                if segs:
                    has_plat_buf[idx] = True
                    plat_buf[idx, : len(segs)] = np.asarray(segs, dtype=np.float32) / 400.0
        self.seq_plat_segs = torch.from_numpy(plat_buf)
        self.seq_has_plat = torch.from_numpy(has_plat_buf)
        self.contexts_mat = torch.stack(contexts) if contexts is not None else None
        self._mirror_neg_cols = (
            [*_MIRROR_NEG_BASE_COLS, *_MIRROR_PROJ_COLS]
            if raw_x_dim >= OBS_DIM
            else list(_MIRROR_NEG_BASE_COLS)
        )
        self._dev_tables: dict[torch.device, dict[str, torch.Tensor | None]] = {}

        entries: list[tuple[int, int, bool]] = [(idx, idx, False) for idx in range(n_orig)]
        self.mirrored_count = 0
        if mirror:
            extra = [idx for idx, st in enumerate(self.stages) if st in MIRROR_STAGES]
            if not extra:
                raise ValueError("No training replay supports mirroring")
            self.mirrored_count = len(extra)
            for offset, base_idx in enumerate(extra):
                ctx_idx = n_orig + offset if contexts is not None and len(contexts) > n_orig else base_idx
                entries.append((base_idx, ctx_idx, True))

        self.seq_count = len(entries)
        self.lengths: list[int] = []
        rows: list[tuple[int, int, int, int, int]] = []
        for base_idx, ctx_idx, is_mir in entries:
            seq_len = seq_lengths[base_idx]
            win_count = (seq_len + length - 1) // length
            self.lengths.append(win_count)
            for start in range(0, seq_len, length):
                span = min(length, seq_len - start)
                rows.append((base_idx, ctx_idx, start, span, int(is_mir)))
        self.table = np.asarray(rows, dtype=np.int32)
        self.total_pairs = int(self.table[:, 3].sum())

    def __len__(self) -> int:
        return len(self.table)

    def _tables_for(self, device: torch.device) -> dict[str, torch.Tensor | None]:
        cached = self._dev_tables.get(device)
        if cached is not None:
            return cached
        tables: dict[str, torch.Tensor | None] = {
            "lrh": self.seq_lrh.to(device),
            "plat_segs": self.seq_plat_segs.to(device),
            "has_plat": self.seq_has_plat.to(device),
            "gameplay_mask": self.gameplay_mask.to(device),
            "neg_cols": torch.tensor(self._mirror_neg_cols, dtype=torch.long, device=device),
            "mirror_order": torch.tensor(_MIRROR_BUTTON_ORDER, dtype=torch.long, device=device),
            "contexts": self.contexts_mat.to(device) if self.contexts_mat is not None else None,
        }
        self._dev_tables[device] = tables
        return tables

    def fetch_raw(
        self,
        batch: torch.Tensor,
        *,
        pad_to: int | None = None,
        pin: bool = False,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """Gather compact raw slices on CPU without per-row geometry or mirroring loops."""
        indices = batch.tolist()
        bsz = max(len(indices), pad_to or 0)
        raw_x = torch.zeros((bsz, self.length, self.raw_x_dim), dtype=torch.float32)
        raw_y = torch.zeros((bsz, self.length, self.out_full_dim), dtype=torch.float32)
        raw_prev = torch.zeros((bsz, self.length, self.prev_dim), dtype=torch.float32)
        valid = torch.zeros((bsz, self.length), dtype=torch.bool)
        base_ids = torch.zeros((bsz,), dtype=torch.long)
        ctx_ids = torch.zeros((bsz,), dtype=torch.long)
        mir_mask = torch.zeros((bsz,), dtype=torch.bool)

        move_split = self.raw_x_dim - 6
        for out_row, win_idx in enumerate(indices):
            base_idx, ctx_idx, start, span, is_mir = self.table[win_idx]
            end = int(start + span)
            if self.shard is not None:
                cx, cy_bool, cprev = self.shard.slice_window(base_idx, start, end)
                raw_x[out_row, :span] = cx
            else:
                if self.has_moves:
                    assert self.move_ids is not None and self.move_times is not None
                    raw_x[out_row, :span, :move_split] = self.xs[base_idx][start:end]
                    raw_x[out_row, :span, move_split : move_split + 4] = self.move_ids[base_idx][start:end]
                    raw_x[out_row, :span, move_split + 4 :] = self.move_times[base_idx][start:end]
                else:
                    raw_x[out_row, :span] = self.xs[base_idx][start:end]
                cy_bool = self.ys[base_idx][start:end]
                cprev = self.prevs[base_idx][start:end]
            raw_y[out_row, :span] = cy_bool
            raw_prev[out_row, :span] = torch.from_numpy(cprev)
            valid[out_row, :span] = True
            base_ids[out_row] = int(base_idx)
            ctx_ids[out_row] = int(ctx_idx)
            mir_mask[out_row] = bool(is_mir)

        if pin:
            raw_x = raw_x.pin_memory()
            raw_y = raw_y.pin_memory()
            raw_prev = raw_prev.pin_memory()
            valid = valid.pin_memory()
            base_ids = base_ids.pin_memory()
            ctx_ids = ctx_ids.pin_memory()
            mir_mask = mir_mask.pin_memory()
        return raw_x, raw_y, raw_prev, valid, base_ids, ctx_ids, mir_mask

    def transform_batch(
        self,
        raw_pack: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor],
        *,
        device: torch.device = torch.device("cpu"),
        non_blocking: bool = False,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Vectorized batch-level mirroring, ledge geometry, platform geometry, and context assembly."""
        raw_x, raw_y, raw_prev, valid, base_ids, ctx_ids, mir_mask = (
            t.to(device, non_blocking=non_blocking) if t.device != device else t
            for t in raw_pack
        )
        tables = self._tables_for(device)
        lrh = tables["lrh"]
        assert lrh is not None
        neg_cols = tables["neg_cols"]
        mirror_order = tables["mirror_order"]
        gameplay_mask = tables["gameplay_mask"]
        assert neg_cols is not None and mirror_order is not None and gameplay_mask is not None

        if bool(mir_mask.any()):
            mx = raw_x[mir_mask]
            l_plus_r = (lrh[base_ids[mir_mask], 0] + lrh[base_ids[mir_mask], 1]).unsqueeze(1)
            zero_dx = mx[:, :, _REL_DX] == 0
            mx[:, :, _ME_X] = l_plus_r - mx[:, :, _ME_X]
            mx[:, :, _OPP_X] = l_plus_r - mx[:, :, _OPP_X]
            mx[:, :, neg_cols] = -mx[:, :, neg_cols]
            fa = mx[:, :, _FACING_ALIGN]
            mx[:, :, _FACING_ALIGN] = torch.where(zero_dx, -fa, fa)
            raw_x[mir_mask] = mx
            if self.out_full_dim == len(BITS):
                raw_y[mir_mask] = raw_y[mir_mask].index_select(-1, mirror_order)
            if self.prev_dim == len(BITS):
                raw_prev[mir_mask] = raw_prev[mir_mask].index_select(-1, mirror_order)

        yb = raw_y.index_select(-1, gameplay_mask.nonzero().flatten()) if self.gameplay_only else raw_y

        parts: list[torch.Tensor] = [raw_x]
        if self.geometry:
            b_lrh = lrh[base_ids]
            left = b_lrh[:, 0:1]
            right = b_lrh[:, 1:2]
            height = b_lrh[:, 2:3]
            geo_cols: list[torch.Tensor] = []
            for x_col, y_col in ((_ME_X, _ME_Y), (_OPP_X, _OPP_Y)):
                px = raw_x[:, :, x_col]
                py = raw_x[:, :, y_col]
                dl = px - left
                dr = right - px
                dy = height - py
                outside = ((dl < 0) | (dr < 0)).to(raw_x.dtype)
                geo_cols.extend((dl, dr, dy, outside))
            parts.append(torch.stack(geo_cols, dim=-1))

        if self.platforms:
            plat_segs = tables["plat_segs"]
            has_plat = tables["has_plat"]
            assert plat_segs is not None and has_plat is not None
            b_segs = plat_segs[base_ids]
            b_has = has_plat[base_ids].unsqueeze(1)
            b_has_f = b_has.to(raw_x.dtype).expand(-1, self.length)
            xl = b_segs[:, None, :, 0].expand(-1, self.length, -1)
            xr = b_segs[:, None, :, 1].expand(-1, self.length, -1)
            yp = b_segs[:, None, :, 2].expand(-1, self.length, -1)
            plat_cols: list[torch.Tensor] = []
            for x_col, y_col in ((_ME_X, _ME_Y), (_OPP_X, _OPP_Y)):
                px = raw_x[:, :, x_col]
                py = raw_x[:, :, y_col]
                px_u = px.unsqueeze(-1)
                py_u = py.unsqueeze(-1)
                clamped = torch.minimum(torch.maximum(px_u, xl), xr)
                dist2 = (clamped - px_u).square() + (yp - py_u).square()
                best = dist2.argmin(dim=-1, keepdim=True)
                best_xl = torch.gather(xl, -1, best).squeeze(-1)
                best_xr = torch.gather(xr, -1, best).squeeze(-1)
                best_yp = torch.gather(yp, -1, best).squeeze(-1)
                dl = (px - best_xl) * b_has_f
                dr = (best_xr - px) * b_has_f
                dy = (best_yp - py) * b_has_f
                aligned = (((px - best_xl) >= 0) & ((best_xr - px) >= 0) & b_has).to(raw_x.dtype)
                plat_cols.extend((b_has_f, dl, dr, dy, aligned))
            parts.append(torch.stack(plat_cols, dim=-1))

        parts.append(raw_prev)
        ctx_mat = tables["contexts"]
        if ctx_mat is not None:
            parts.append(ctx_mat[ctx_ids].unsqueeze(1).expand(-1, self.length, -1))

        xb = torch.cat(parts, dim=-1) if len(parts) > 1 else parts[0]
        inv = ~valid.unsqueeze(-1)
        xb.masked_fill_(inv, 0.0)
        yb.masked_fill_(inv, 0.0)
        return xb, yb, valid

    def fetch(
        self,
        batch: torch.Tensor,
        *,
        pad_to: int | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        raw = self.fetch_raw(batch, pad_to=pad_to, pin=False)
        return self.transform_batch(raw, device=torch.device("cpu"))


def recurrent_batches(lengths: list[int], batch_size: int = 32):
    """Stream-pack ordered window indices across ``batch_size`` lanes (``lanes[r] == -1`` resets lane ``r``)."""
    if not lengths:
        return
    starts = np.cumsum([0, *lengths])
    order = torch.randperm(len(lengths)).tolist()
    active_seq = list(order[:batch_size])
    queue = deque(order[batch_size:])
    active_step = [0] * len(active_seq)
    lanes: list[int] | None = None

    while active_seq:
        yield (
            torch.tensor([int(starts[s]) + step for s, step in zip(active_seq, active_step)], dtype=torch.long),
            lanes,
        )
        next_seq: list[int] = []
        next_step: list[int] = []
        next_lanes: list[int] = []
        for prev_lane, (seq_id, step) in enumerate(zip(active_seq, active_step)):
            if step + 1 < lengths[seq_id]:
                next_seq.append(seq_id)
                next_step.append(step + 1)
                next_lanes.append(prev_lane)
            elif queue:
                next_seq.append(queue.popleft())
                next_step.append(0)
                next_lanes.append(-1)
        active_seq = next_seq
        active_step = next_step
        lanes = next_lanes
