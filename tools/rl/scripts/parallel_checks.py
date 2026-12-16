"""Benchmark reactive policies in independent macOS AIR research processes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, closing
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from xml.dom import minidom

from behavioral_clone import CPU, PolicyBot, SSF2Env, _load_player
from ssf2_rl.game.launcher import _resolve_air_sdk, _resolve_payload, port_open


def descriptor(source: Path, index: int, visible: bool) -> bytes:
    if index not in range(3):
        raise ValueError("Expected worker index 0, 1 or 2")
    with minidom.parse(str(source)) as doc:
        for name, value in (("id", f"com.mcleodgaming.ssf2{index + 2}"),
                            ("visible", str(visible).lower())):
            nodes = doc.getElementsByTagName(name)
            if len(nodes) != 1 or not nodes[0].firstChild:
                raise ValueError(f"Expected one AIR descriptor {name}")
            nodes[0].firstChild.nodeValue = value
        return doc.toxml(encoding="utf-8")


@contextmanager
def worker(index: int, visible: bool):
    port = 4660 + index
    if port_open(port=port):
        raise RuntimeError(f"Occupied worker port {port}")
    payload = _resolve_payload()
    adl = _resolve_air_sdk(None) / "bin" / "adl"
    with TemporaryDirectory() as directory:
        xml = Path(directory) / "application.xml"
        xml.write_bytes(descriptor(payload / "META-INF/AIR/application.xml", index, visible))
        process = subprocess.Popen([str(adl), str(xml), str(payload)], cwd=payload)
        try:
            deadline = monotonic() + 60
            while not port_open(port=port):
                if process.poll() is not None or monotonic() > deadline:
                    raise RuntimeError(f"AIR worker {port} failed to start; exit={process.poll()}")
                sleep(.2)
            yield port
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def advance(env: SSF2Env, ticks: int) -> int:
    for _ in range(ticks):
        _, _, done, capped, info = env.step()
        if done or capped:
            raise RuntimeError("Match ended during measurement")
    return info["frame"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--ticks", type=int, default=500)
    parser.add_argument("--visible", action="store_true")
    parser.add_argument("--separate-writes", action="store_true")
    args = parser.parse_args()
    if args.ticks < 1:
        parser.error("Expected positive ticks")
    with ExitStack() as stack:
        envs = []
        for index in range(args.workers):
            predict, stage, builder = _load_player(args.checkpoint, 1., index,
                                                   stage="battlefield", opponent="lloyd")
            port = stack.enter_context(worker(index, args.visible))
            env = stack.enter_context(closing(SSF2Env(
                port=port, auto_launch=False, stage=stage, lives=99, step_timeout=20,
                lockstep=True, lockstep_mode="synchronous", state_transport="binary-v3",
                coalesce_inputs=not args.separate_writes, max_episode_frames=args.ticks + 30,
                players={1: PolicyBot("marth", predict, observation_builder=builder),
                         2: CPU("lloyd", 3)})))
            env.reset()
            envs.append(env)
        starts = [advance(env, 25) for env in envs]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            start = monotonic()
            jobs = [pool.submit(advance, env, args.ticks) for env in envs]
            ends = [job.result() for job in jobs]
            elapsed = monotonic() - start
        if any(end - first != args.ticks for first, end in zip(starts, ends)):
            raise RuntimeError(f"Frame mismatch: {starts} -> {ends}")
        print(f"{args.workers} workers: {starts} -> {ends}; "
              f"{args.ticks * args.workers / elapsed:.1f} aggregate ticks/s")


if __name__ == "__main__":
    main()
