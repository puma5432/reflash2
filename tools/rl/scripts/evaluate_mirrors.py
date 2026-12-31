"""Paired one-stock policy matches between two frozen checkpoints."""

import argparse
import csv
from collections import Counter
from contextlib import closing
from pathlib import Path

import torch

from ssf2_rl import bc


def schedule(pairs: int, seed: int):
    for pair in range(pairs):
        first = seed + 2 * pair
        yield pair, 1, first, first + 1
        yield pair, 2, first + 1, first


def match(players, stage: str, max_ticks: int, *, visible: bool = False, game_version: str | None = None) -> dict:
    with closing(bc.SSF2Env(players=players, agent_player=1, stage=stage, lives=1,
                            lockstep=True, lockstep_mode="render" if visible else "synchronous",
                            coalesce_inputs=not visible, state_transport="binary-v3", step_timeout=20,
                            max_episode_frames=max_ticks, visible=visible,
                            game_version=game_version)) as env:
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


def _resolve_fighter(saved: object, requested: str | None) -> str:
    if requested is not None:
        return requested
    return bc.checkpoint_fighters(saved)[0] if isinstance(saved, dict) else "marth"


def evaluate(candidate: str | Path, parent: str | Path, output: Path, stage: str, pairs: int,
             seed: int, max_ticks: int, *, candidate_fighter: str | None = None,
             parent_fighter: str | None = None, visible: bool = False,
             game_version: str | None = None) -> None:
    torch.set_num_threads(1)
    cand_path, cand_rec = bc.resolve_checkpoint(candidate)
    par_path, par_rec = bc.resolve_checkpoint(parent)
    loaded = [torch.load(path, map_location="cpu", weights_only=True) for path in (cand_path, par_path)]
    fighters = [_resolve_fighter(loaded[0], candidate_fighter),
                _resolve_fighter(loaded[1], parent_fighter)]
    records = [cand_rec, par_rec]
    labels = [cand_rec.id if cand_rec else cand_path.name, par_rec.id if par_rec else par_path.name]
    policies = []
    for index, saved in enumerate(loaded):
        fighter, opponent = fighters[index], fighters[1 - index]
        restore_kw = {"game_version": game_version} if game_version is not None else {}
        if (fighter, opponent) == ("marth", "marth") and not restore_kw:
            model, context, _ = bc.restore_model(saved, stage, opponent)
        else:
            model, context, _ = bc.restore_model(saved, stage, opponent, fighter, **restore_kw)
        policies.append((saved, model.eval().requires_grad_(False), context, fighter, records[index], labels[index]))
    results = Counter()
    wrote_row = False
    try:
        with output.open("x", newline="") as stream:
            for pair, slot, p1_seed, p2_seed in schedule(pairs, seed):
                players = {}
                for seat, stream_seed in enumerate((p1_seed, p2_seed), 1):
                    idx = 0 if seat == slot else 1
                    saved, model, context, fighter, rec, lbl = policies[idx]
                    player_kw = {"game_version": game_version} if game_version is not None else {}
                    act, _, builder = bc.make_player(
                        saved, model, context, stage, 1., stream_seed, **player_kw
                    )
                    bot_tag = rec.tag if rec is not None else ("CAND" if idx == 0 else "BASE")
                    bot_costume = rec.costume if rec is not None else idx
                    players[seat] = bc.PolicyBot(
                        fighter,
                        act,
                        name=lbl,
                        observation_builder=builder,
                        costume=bot_costume,
                        tag=bot_tag,
                        auto_costume=True,
                    )
                match_kw: dict = {}
                if visible:
                    match_kw["visible"] = True
                if game_version is not None:
                    match_kw["game_version"] = game_version
                row = dict(candidate=labels[0], parent=labels[1], stage=stage,
                           pair=pair, candidate_slot=slot, p1_seed=p1_seed, p2_seed=p2_seed,
                           **match(players, stage, max_ticks, **match_kw))
                if pair == 0 and slot == 1:
                    writer = csv.DictWriter(stream, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
                wrote_row = True
                result = row["result"]
                results[result] += 1
                if result in ("p1", "p2"):
                    results["candidate" if result == f"p{slot}" else "parent"] += 1
                print(f"Pair {pair + 1}/{pairs}, candidate P{slot}: {result}, {row['ticks']} ticks", flush=True)
    except Exception:
        if not wrote_row:
            output.unlink(missing_ok=True)
        raise
    print(dict(results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", help="candidate registry ID (e.g. marth-bc004) or .pt path")
    parser.add_argument("parent", help="baseline registry ID (e.g. marth-bc003) or .pt path")
    parser.add_argument("output", type=Path)
    parser.add_argument("--stage", default="waitingroom")
    parser.add_argument("--candidate-fighter", help="candidate character ID (default: checkpoint fighter)")
    parser.add_argument("--parent-fighter", help="parent character ID (default: checkpoint fighter)")
    parser.add_argument("--game-version", help="optional game build version (e.g. 1.4.0.1 or hayven-1.6)")
    parser.add_argument("--visible", action="store_true", help="render matches visibly with bot skins and tags")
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
