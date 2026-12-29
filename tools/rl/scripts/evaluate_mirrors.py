"""Paired one-stock Marth matches between two frozen checkpoints."""

import argparse
import csv
from collections import Counter
from contextlib import closing
from pathlib import Path

import torch

import behavioral_clone as bc


def schedule(pairs: int, seed: int):
    for pair in range(pairs):
        first = seed + 2 * pair
        yield pair, 1, first, first + 1
        yield pair, 2, first + 1, first


def match(players, stage: str, max_ticks: int) -> dict:
    with closing(bc.SSF2Env(players=players, agent_player=1, stage=stage, lives=1,
                            lockstep=True, lockstep_mode="synchronous", coalesce_inputs=True,
                            state_transport="binary-v3", step_timeout=20,
                            max_episode_frames=max_ticks)) as env:
        _, info = env.reset()
        if (info["me"]["id"], info["opp"]["id"]) != (1, 2):
            raise ValueError("Expected P1 and P2 in seat order")
        start = info["me"]["x"], info["opp"]["x"]
        damage = [0., 0.]
        for ticks in range(1, max_ticks + 1):
            _, _, done, capped, after = env.step()
            for seat, opponent in enumerate(("opp", "me")):
                damage[seat] += max(0., after[opponent]["damage"] - info[opponent]["damage"])
            info = after
            if done or capped:
                break
        a, b = info["me"]["stocks"], info["opp"]["stocks"]
        result = "timeout" if not done else "draw" if a == b else "p1" if a > b else "p2"
        return dict(result=result, ticks=ticks, p1_stocks=a, p2_stocks=b,
                    p1_damage_dealt=damage[0], p2_damage_dealt=damage[1],
                    p1_start_x=start[0], p2_start_x=start[1])


def evaluate(candidate: Path, parent: Path, output: Path, stage: str, pairs: int,
             seed: int, max_ticks: int) -> None:
    torch.set_num_threads(1)
    policies = []
    for path in (candidate, parent):
        saved = torch.load(path, map_location="cpu", weights_only=True)
        model, context, _ = bc.restore_model(saved, stage, "marth")
        policies.append((saved, model.eval().requires_grad_(False), context))
    results = Counter()
    with output.open("x", newline="") as stream:
        for pair, slot, p1_seed, p2_seed in schedule(pairs, seed):
            players = {}
            for seat, stream_seed in enumerate((p1_seed, p2_seed), 1):
                saved, model, context = policies[0 if seat == slot else 1]
                act, _, builder = bc.make_player(saved, model, context, stage, 1., stream_seed)
                players[seat] = bc.PolicyBot("marth", act, observation_builder=builder)
            row = dict(candidate=candidate.name, parent=parent.name, stage=stage,
                       pair=pair, candidate_slot=slot, p1_seed=p1_seed, p2_seed=p2_seed,
                       **match(players, stage, max_ticks))
            if pair == 0 and slot == 1:
                writer = csv.DictWriter(stream, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            stream.flush()
            result = row["result"]
            results[result] += 1
            if result in ("p1", "p2"):
                results["candidate" if result == f"p{slot}" else "parent"] += 1
            print(f"Pair {pair + 1}/{pairs}, candidate P{slot}: {result}, {row['ticks']} ticks", flush=True)
    print(dict(results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("parent", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--stage", default="waitingroom")
    parser.add_argument("--pairs", type=int, default=10)
    parser.add_argument("--seed", type=int, default=100)
    parser.add_argument("--max-ticks", type=int, default=3600)
    args = parser.parse_args()
    if args.pairs < 1 or args.max_ticks < 1 or args.seed < 0:
        parser.error("Expected positive pairs and ticks and nonnegative seed")
    try:
        evaluate(**vars(args))
    finally:
        bc.stop_game()
