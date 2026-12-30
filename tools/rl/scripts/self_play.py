"""On-policy controller fine-tuning from one-stock AIR mirror matches."""

import argparse
from contextlib import closing
import math
from pathlib import Path

import torch
from torch.nn import functional as F

from ssf2_rl import bc


def reward(before: dict, after: dict) -> float:
    def cost(slot: str) -> float:
        a, b = before[slot], after[slot]
        return max(0., b["damage"] - a["damage"]) / 100 + a["stocks"] - b["stocks"]
    return cost("opp") - cost("me")


def returns(rewards: list[float], gamma: float) -> torch.Tensor:
    future = 0.
    values = []
    for r in reversed(rewards):
        future = r + gamma * future
        values.append(future)
    p1 = torch.tensor(values[::-1], dtype=torch.float32)
    return torch.stack((p1, -p1))


Trajectory = list[tuple[torch.Tensor, torch.Tensor]]


def update(model: bc.GRUPolicy, optimizer: torch.optim.Optimizer,
           traces: list[Trajectory], rewards: list[float], gamma: float) -> dict:
    if len(traces) != 2 or not rewards or any(len(t) != len(rewards) for t in traces):
        raise ValueError("Expected one decision per player per tick")
    gains = returns(rewards, gamma)
    if not gains.any():
        return {"loss": 0., "grad_norm": 0., "updated": 0}
    # Replay both complete histories under the unchanged sampling weights.
    inputs, actions = (torch.stack([torch.stack([pair[i] for pair in t]) for t in traces])
                       for i in (0, 1))
    optimizer.zero_grad(set_to_none=True)
    base, _ = model(inputs)
    logits = model.dependencies(base, actions) if model.dependencies is not None else base
    nll = F.binary_cross_entropy_with_logits(logits, actions, reduction="none").sum(-1)
    loss = (nll * gains).mean()
    loss.backward()
    norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1., error_if_nonfinite=True)
    optimizer.step()
    return {"loss": loss.item(), "grad_norm": norm.item(), "updated": 1}


def train(source: Path, output: Path, games: int, max_ticks: int, lr: float,
          gamma: float, seed: int, project: str | None, stage: str = "battlefield",
          fighter: str | None = None) -> None:
    if output.exists():
        raise FileExistsError(f"Choose a new output path: {output}")
    if games < 1 or max_ticks < 1 or not 0 <= gamma <= 1 or not math.isfinite(lr) or lr <= 0:
        raise ValueError("Expected positive games, ticks and learning rate, and gamma in [0,1]")
    torch.set_num_threads(1)
    saved = torch.load(source, map_location="cpu", weights_only=True)
    resolved_fighter = fighter or bc.checkpoint_fighters(saved)[0]
    model, context, stage = bc.restore_model(saved, stage, resolved_fighter, resolved_fighter)
    if not isinstance(model, bc.GRUPolicy) or not model.fixed_settings:
        raise ValueError("Self-play requires a fixed-settings GRU or TransformerLike policy")
    model.requires_grad_(False)
    model.head.requires_grad_(True)
    if model.dependencies is not None:
        model.dependencies.requires_grad_(True)
    optimizer = torch.optim.Adam([p for p in model.parameters() if p.requires_grad], lr=lr)
    config = dict(algorithm="head-reinforce", architecture=saved["architecture"], games=games, max_ticks=max_ticks,
                  lr=lr, gamma=gamma, seed=seed, stage=stage, fighter=resolved_fighter, opponent=resolved_fighter)
    output.parent.mkdir(parents=True, exist_ok=True)
    total_ticks = updates = 0
    with bc.tracking_run(project, config) as run:
        for game in range(games):
            traces: list[Trajectory] = [[], []]
            players = {}
            for i, trace in enumerate(traces):
                act, _, builder = bc.make_player(saved, model, context, stage, 1.,
                                                 seed + 2 * game + i, trajectory=trace)
                players[i + 1] = bc.PolicyBot(resolved_fighter, act, observation_builder=builder)
            rewards = []
            with closing(bc.SSF2Env(players=players, stage=stage, lives=1, lockstep=True,
                                    lockstep_mode="synchronous", coalesce_inputs=True,
                                    state_transport="binary-v3", step_timeout=20,
                                    max_episode_frames=max_ticks)) as env:
                _, info = env.reset()
                while True:
                    _, _, done, capped, next_info = env.step()
                    rewards.append(reward(info, next_info))
                    info = next_info
                    if done or capped:
                        break
            metrics = update(model, optimizer, traces, rewards, gamma)
            updates += metrics["updated"]
            total_ticks += len(rewards)
            metrics.update(game=game + 1, ticks=len(rewards), total_ticks=total_ticks,
                           p1_reward=sum(rewards), stock_diff=info["me"]["stocks"] - info["opp"]["stocks"],
                           timeout=int(capped and not done))
            print(metrics, flush=True)
            if run is not None:
                run.log(metrics)
        if not updates:
            raise RuntimeError("No reward signal; increase --max-ticks or --games")
        result = {**saved, "weights": model.state_dict(),
                  "self_play": dict(config, updates=updates, ticks=total_ticks, parent=source.name)}
        result.pop("holdout_bce", None)
        with output.open("xb") as stream:
            torch.save(result, stream)
        print(f"Saved {output}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--games", type=int, default=10)
    parser.add_argument("--stage", default="battlefield")
    parser.add_argument("--fighter", help="character ID (default: checkpoint fighter)")
    parser.add_argument("--max-ticks", type=int, default=3600)
    parser.add_argument("--lr", type=float, default=1e-5)
    parser.add_argument("--gamma", type=float, default=.99)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--wandb-project")
    args = parser.parse_args()
    try:
        train(args.source, args.output, args.games, args.max_ticks, args.lr,
              args.gamma, args.seed, args.wandb_project, args.stage, fighter=args.fighter)
    finally:
        bc.stop_game()


if __name__ == "__main__":
    main()
