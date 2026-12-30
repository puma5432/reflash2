"""Offline supervised transfer probe for the Marth d18 ditto v3 export."""

import argparse
import math
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import onnx
from onnx import numpy_helper
import torch
from torch import nn

from ssf2_rl import bc


# The exporter uses positional constant names, not stable parameter names.
EXPORT = "f0db27bfebf39b0cafa63f89e6c5f0147957bd32d3e3f402eaa6a0701fccf170"


def policy(obs_dim: int = bc.OBS_DIM) -> bc.GRUPolicy:
    model = bc.GRUPolicy(embed_states=True, fixed_settings=True, geometry=True,
                         tx_like=True, hidden_size=512, layers=3, obs_dim=obs_dim)
    assert model.tx is not None
    for block in model.tx.blocks:
        block.ff = nn.Sequential(nn.LayerNorm(512, eps=0.), nn.Linear(512, 1024),
                                 nn.GELU(), nn.Linear(1024, 512))
    model.tx.blocks.requires_grad_(False)
    return model


@torch.no_grad()
def transfer(tx: bc.TransformerLike, path: Path) -> None:
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != EXPORT:
        raise ValueError("Expected the original marth_d18_ditto_v3.onnx export")
    graph = onnx.load_model_from_string(raw).graph
    tensors = {t.name.removesuffix("_fp16"): t for t in graph.initializer}

    def weight(index: int) -> torch.Tensor:
        return torch.tensor(numpy_helper.to_array(tensors[f"const_{index}"]), dtype=torch.float32)

    for i, block in enumerate(tx.blocks):
        # ONNX has separate input, forget, candidate and output gate matrices.
        gates = range(2 + 18*i, 14 + 18*i, 3)
        block.lstm.weight_ih_l0.copy_(torch.cat([weight(j).T for j in gates]))
        block.lstm.weight_hh_l0.copy_(torch.cat([weight(j+1).T for j in gates]))
        block.lstm.bias_ih_l0.zero_()
        block.lstm.bias_hh_l0.copy_(torch.cat([weight(j+2) for j in gates]))
        block.ff[0].weight.copy_(weight(328 + 2*i).flatten())
        block.ff[0].bias.copy_(weight(329 + 2*i).flatten())
        for layer, index in ((block.ff[1], 16 + 18*i), (block.ff[3], 18 + 18*i)):
            layer.weight.copy_(weight(index).T)
            layer.bias.copy_(weight(index+1))


def captures(archive: Path, indices: list[int]) -> list[bc.ReplayPairs]:
    result = []
    seen = set()
    with ZipFile(archive) as z, TemporaryDirectory() as tmp:
        replay_path = Path(tmp) / "match.ssfrec"
        cache = Path(tmp) / "capture.npz"
        for index in indices:
            name, = [n for n in z.namelist() if n.startswith(f"replays/{index}/")
                     and n.endswith(".ssfrec")]
            raw = z.read(name)
            digest = sha256(raw).hexdigest()
            if digest in seen:
                raise ValueError("Duplicate training or holdout game")
            seen.add(digest)
            replay_path.write_bytes(raw)
            replay = bc.SSFRec.from_path(replay_path)
            matches = bc.marth_match(replay, replay_path)
            if matches[0][1] != "marth":
                raise ValueError(f"Replay {index} is not a Marth mirror")
            cache.write_bytes(z.read(f"cache/v1-states-unclipped/{digest}.npz"))
            pairs = bc.load_capture(cache, replay, embed_states=True, unclipped=True)
            bc.controller_profile(pairs)
            x, y, previous, stage = pairs
            result.append((torch.cat((x, bc.ledge_features(x, stage)), -1), y, previous, stage))
    return result


def press_weights(previous: torch.Tensor, targets: torch.Tensor, weight: float) -> torch.Tensor:
    return torch.ones_like(targets).masked_fill(targets.bool() & ~previous.bool(), weight)


def ranked_hits(logits: torch.Tensor, previous: torch.Tensor, target: torch.Tensor,
                budget: int) -> int:
    scores = logits[~previous]
    if not 0 < budget <= scores.numel():
        raise ValueError("Press budget must fit the available released buttons")
    return int(target[~previous][scores.topk(budget).indices].sum())


def probe(source: Path, archive: Path, output: Path, indices: list[int], epochs: int,
          unfreeze_last: bool = False, press_weight: float = 1.,
          press_budget: int | None = None) -> None:
    if not math.isfinite(press_weight) or press_weight <= 0:
        raise ValueError("Press weight must be positive and finite")
    if len(indices) < 2 or epochs < 1 or output.exists():
        raise ValueError("Provide training and holdout games, positive epochs and a new output path")
    torch.set_num_threads(4)
    *train, test = captures(archive, indices)
    obs_dim = train[0][0].shape[1] - 2 - 8
    x, y, valid = bc.sequence_windows(train)
    y = y[..., bc.GAMEPLAY_COLUMNS]
    previous = x[..., -len(bc.BITS):][..., bc.GAMEPLAY_COLUMNS]
    weights = press_weights(previous, y, press_weight)
    inputs = bc.sequence_inputs(test).unsqueeze(0)
    target = test[1][:, bc.GAMEPLAY_COLUMNS]
    prev = torch.from_numpy(test[2][:, bc.GAMEPLAY_COLUMNS])
    print(f"Train: {int(valid.sum())} ticks; holdout: {len(target)} ticks, {test[3]}")
    print(f"Repeat previous mask: {(prev == target).all(-1).float().mean():.2%} exact")
    for base in ("random", "slippi"):
        torch.manual_seed(42)
        model = policy(obs_dim)
        assert model.tx is not None
        if base == "slippi":
            transfer(model.tx, source)
        if unfreeze_last:
            model.tx.blocks[-1].requires_grad_(True)
        optimizer = torch.optim.Adam([p for p in model.parameters() if p.requires_grad], lr=.001)
        for epoch in range(epochs):
            model.train()
            for batch in torch.randperm(len(x)).split(16):
                logits, _ = model(x[batch])
                mask = valid[batch]
                loss = nn.functional.binary_cross_entropy_with_logits(
                    logits[mask], y[batch][mask], weight=weights[batch][mask])
                optimizer.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(model.parameters(), 1., error_if_nonfinite=True)
                optimizer.step()
            model.eval()
            with torch.no_grad():
                logits = model(inputs)[0][0]
                bce = nn.functional.binary_cross_entropy_with_logits(logits, target)
                pred = logits >= 0
                metrics = bc.holdout_metrics(pred.numpy(), prev.numpy(), target.bool().numpy())
                if press_budget is not None:
                    metrics["holdout/ranked_hits"] = ranked_hits(logits, prev, target, press_budget)
                print(base, epoch + 1, f"BCE={bce.item():.5f}", metrics, flush=True)
        if base == "random":
            control = dict(holdout_bce=bce.item(), metrics=metrics)
        else:
            with output.open("xb") as f:
                torch.save(dict(weights=model.state_dict(), source_sha256=EXPORT,
                                train=indices[:-1], holdout=indices[-1], epochs=epochs,
                                unfreeze_last=unfreeze_last, random_control=control,
                                press_weight=press_weight, press_budget=press_budget,
                                holdout_bce=bce.item(), metrics=metrics), f)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--indices", nargs="+", type=int, default=list(range(94, 101)),
                        help="Marth mirror replay indices; last game is held out")
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--press-weight", type=float, default=1.,
                        help="Loss multiplier for off-to-on button transitions")
    parser.add_argument("--press-budget", type=int,
                        help="Count hits among this many highest-scoring released buttons per game")
    parser.add_argument("--unfreeze-last", action="store_true",
                        help="Train the final LSTM and feed-forward block in both models")
    args = parser.parse_args()
    probe(**vars(args))
