"""Profile synchronous ticks and compare repeated native replay captures."""

import argparse
from contextlib import closing
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from ssf2_rl import CPU, PolicyBot, SSF2Env, SSFRec, stop_game


def compare_frames(reference: list[dict], actual: list[dict], expected: int) -> None:
    if expected < 1:
        raise ValueError("Empty replay")
    for tick in range(1, expected + 1):
        for label, frames in (("reference", reference), ("repeat", actual)):
            if tick > len(frames):
                raise ValueError(f"tick {tick}: {label} truncated")
            row = frames[tick - 1]
            if row["frame"] != tick or sorted(c["id"] for c in row["chars"]) != [1, 2]:
                raise ValueError(f"tick {tick}: invalid {label} frame or player IDs")
        left, right = reference[tick - 1], actual[tick - 1]
        for key in ("paused", "ended"):
            if left[key] != right[key]:
                raise ValueError(f"tick {tick}: {key} {left[key]} != {right[key]}")
        players = {c["id"]: c for c in right["chars"]}
        for a in left["chars"]:
            b = players[a["id"]]
            for key in sorted(a.keys() | b.keys()):
                if key not in a or key not in b or a[key] != b[key]:
                    raise ValueError(f"tick {tick}: P{a['id']} {key}: "
                                     f"{a.get(key, '<missing>')!r} != {b.get(key, '<missing>')!r}")
    if len(reference) != expected or len(actual) != expected:
        raise ValueError(f"tick {expected + 1}: unexpected extra frames")


def replay_check(path: Path, batches: list[int]) -> None:
    replay = SSFRec.from_path(path)
    if len(replay.characters) != 2:
        raise ValueError("Expected a two-player replay")
    reference = None
    with closing(SSF2Env(step_timeout=20, game_version=replay.version, visible=False)) as env:
        for batch in batches:
            start = perf_counter()
            frames = env.replay_ssfrec(str(path), speed="fast", timeout=120,
                                       batch_frames=batch).frames
            seconds = perf_counter() - start
            baseline = reference is None
            if reference is None:
                reference = frames
            compare_frames(reference, frames, replay.frame_count)
            print(f"{path.name}: batch={batch} frames={len(frames)} "
                  f"{len(frames)/seconds:.1f} ticks/s including setup and download; "
                  f"{'reference' if baseline else 'exact match'}", flush=True)


def benchmark(checkpoint: Path, ticks: int, transport: str) -> None:
    from behavioral_clone import _load_player

    predict, stage, builder = _load_player(checkpoint, 1., 0, stage="battlefield", opponent="lloyd")
    inference = []

    def policy(obs):
        start = perf_counter()
        mask = predict(obs)
        inference.append(perf_counter() - start)
        return mask

    players = {1: PolicyBot("marth", policy, observation_builder=builder), 2: CPU("lloyd", 3)}
    with closing(SSF2Env(players=players, stage=stage, lives=99, step_timeout=20,
                         max_episode_frames=ticks + 30, state_transport=transport,
                         lockstep=True, lockstep_mode="synchronous")) as env:
        env.reset()
        bridge = env._connect()

        def request(command: str) -> dict:
            return bridge.wait_reply(bridge._send_request(command), "ack", 10.)

        for _ in range(25):
            env.step()
        probes = []
        for _ in range(50):
            start = perf_counter()
            request("profile_probe")
            probes.append(perf_counter() - start)
        inference.clear()
        steps = []
        request("profile_start")
        try:
            for _ in range(ticks):
                start = perf_counter()
                _, _, done, capped, _ = env.step()
                steps.append(perf_counter() - start)
                if done or capped:
                    raise RuntimeError("Match ended during benchmark")
        finally:
            stats = request("profile_stop")
        if stats["ticks"] != ticks or len(inference) != ticks:
            raise RuntimeError(f"Expected {ticks} samples; got {stats['ticks']} ticks, "
                               f"{len(inference)} policy calls")
        total = mean(steps) * 1000
        engine = stats["engine_ms"] / ticks
        model = mean(inference) * 1000
        print(f"{transport} n={ticks}: {1000/total:.1f} ticks/s; ms/tick: "
              f"total={total:.3f} engine={engine:.3f} policy={model:.3f} "
              f"other={total-engine-model:.3f}; separate no-step RTT ms: "
              f"mean={mean(probes)*1000:.3f} median={median(probes)*1000:.3f}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--ticks", type=int, default=500)
    parser.add_argument("--batches", type=int, nargs="+", default=[256, 256, 64])
    parser.add_argument("--replay", type=Path, action="append", default=[])
    args = parser.parse_args()
    if not args.checkpoint and not args.replay:
        parser.error("provide --checkpoint and/or --replay")
    if args.ticks < 1 or len(args.batches) < 2 or not all(1 <= n <= 4096 for n in args.batches):
        parser.error("expected positive ticks and at least two batch sizes in 1..4096")
    try:
        if args.checkpoint:
            for transport in ("json", "binary-v3"):
                benchmark(args.checkpoint, args.ticks, transport)
            if args.replay:
                # A resumed live match can emit a state before replay initialization.
                stop_game()
        for path in args.replay:
            replay_check(path, args.batches)
    finally:
        stop_game()


if __name__ == "__main__":
    main()
