"""Native replay playback orchestration."""
from __future__ import annotations
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal
from ..data.replay import SSFRec
from .match import reply_state
from ..data.episode import Episode
from ..data.ssfrec import load_ssfrec
from ..protocol.bridge import BridgeError


def replay_ssfrec(env,
                  path: str,
                  collect: bool = True,
                  timeout: float = 30.0,
                  speed: Literal["realtime", "fast"] = "realtime",
                  batch_frames: int = 256) -> Episode:
    if speed not in {"realtime", "fast"}:
        raise ValueError("speed must be 'realtime' or 'fast'")
    if not isinstance(batch_frames, int) or isinstance(batch_frames, bool) or not 0 < batch_frames <= 4096:
        raise ValueError("batch_frames must be an integer from 1 through 4096")
    if speed == "fast" and not collect:
        raise ValueError("speed='fast' requires collect=True")
    replay_json = load_ssfrec(path);
    bridge = env._connect()
    if speed == "fast":
        return _replay_ssfrec_fast(env, bridge, replay_json, timeout, batch_frames)
    if collect:
        bridge.wait_reply(bridge.start_recording(), "ack", timeout=5.0)
    reply = bridge.wait_reply(bridge.load_replay(replay_json), "ack", timeout=timeout); frame_count = reply.get("frames", 0)
    if not collect:
        return Episode(frames=[], config=replay_json.get("matchSettings", {}))
    deadline = time.monotonic() + max(30.0, frame_count / 30.0 * 2 + 10.0)
    while True:
        state = bridge.latest_state()
        if state is not None and (state.get("frame", 0) >= frame_count or state.get("ended")):
            break
        if time.monotonic() > deadline:
            raise BridgeError(f"timed out waiting for replay to finish (frame {state and state.get('frame')}/{frame_count})")
        time.sleep(.25)
    bridge.wait_reply(bridge.stop_recording(), "ack", timeout=5.0)
    bridge.get_episode()
    event = bridge.wait_episode(timeout=30.0)
    return Episode(event["frames"], replay_json.get("matchSettings", {}), event.get("generation", 0))


@dataclass(frozen=True)
class ReplayPoint:
    """A completed tick, reconstructed from an unchanged native replay."""
    path: Path
    digest: str
    tick: int

    @classmethod
    def save(cls, path: Path, tick: int) -> ReplayPoint:
        path = path.resolve()
        replay = SSFRec.from_path(path)
        if len(replay.characters) != 2 or not all(p.human for p in replay.player_settings):
            raise ValueError("Expected a two-human replay")
        if type(tick) is not int or not 1 <= tick < replay.frame_count:
            raise ValueError("Expected a completed non-final replay tick")
        return cls(path, sha256(path.read_bytes()).hexdigest(), tick)

    def restore(self, env, ticks: int, player: int,
                policy: Callable[[dict], int | None]) -> Episode:
        """Replay to the point, then query policy once per tick. None follows the recording."""
        if sha256(self.path.read_bytes()).hexdigest() != self.digest:
            raise ValueError("Replay changed since save")
        raw = load_ssfrec(self.path)
        if type(ticks) is not int or ticks < 1 or self.tick + ticks > SSFRec.from_dict(raw).frame_count:
            raise ValueError("Branch must fit within the recorded timeline")
        if type(player) is not int or player not in (1, 2):
            raise ValueError("Expected player 1 or 2")
        return _replay_ssfrec_fast(env, env._connect(), raw, 120., 256,
                                   branch=(self.tick, ticks, player, policy))


def _replay_ssfrec_fast(env, bridge, replay_json: dict, timeout: float, batch_frames: int, *,
                        branch: tuple[int, int, int, Callable[[dict], int | None]] | None = None) -> Episode:
    """Collect a replay through bounded game-side synchronous batches."""
    recording = False
    paused = False
    try:
        bridge.wait_reply(bridge.start_recording(), "ack", timeout=5.0)
        recording = True
        # Ignore an old match's queued states before waiting for the replay to start.
        bridge.clear_pending_messages()
        load_reply = bridge.wait_reply(bridge.load_replay(replay_json, pause_on_start=True), "ack", timeout=timeout)
        frame_count = int(load_reply.get("frames", 0))
        deadline = time.monotonic() + timeout
        while bridge.wait_state(timeout=deadline - time.monotonic())["frame"] != 1:
            # A previous partial replay may still have emitted a tick during loading.
            if time.monotonic() >= deadline:
                raise BridgeError("Timed out waiting for the first replay tick")
        pause = bridge.wait_reply(bridge.pause(), "ack", timeout=5.0)
        paused = True
        if branch is not None:
            point, horizon, player, policy = branch
            state = reply_state(pause, "pause")
            frame = state["frame"]
            if frame > point:
                raise BridgeError("Replay started after the requested tick")
        while True:
            if branch is None:
                request = bridge.fast_replay_batch(batch_frames)
            elif frame < point:
                request = bridge.fast_replay_batch(min(batch_frames, point - frame))
            else:
                mask = policy(state)
                request = (bridge.fast_replay_batch(1) if mask is None
                           else bridge.replay_branch_step(player, mask))
            reply = bridge.wait_reply(request, "fast_replay_complete", timeout=timeout)
            advanced = int(reply.get("advanced", 0))
            done = bool(reply.get("done")) or int(reply.get("frame", 0)) >= frame_count
            if branch is not None:
                state = reply_state(reply, "fast_replay_batch")
                limit = min(batch_frames, point - frame) if frame < point else 1
                if not 0 < advanced <= limit or state["frame"] != frame + advanced:
                    raise BridgeError("Replay did not advance to the expected tick")
                frame = state["frame"]
                if done and frame <= point:
                    raise BridgeError("Replay ended before branching")
                done = done or frame == point + horizon
            if done:
                final_state = reply.get("state")
                if isinstance(final_state, dict):
                    env._last_state = final_state
                break
            if advanced <= 0:
                raise BridgeError("fast replay batch completed without advancing")

        bridge.wait_reply(bridge.stop_recording(), "ack", timeout=5.0)
        recording = False
        bridge.get_episode()
        event = bridge.wait_episode(timeout=timeout)
        if branch is not None and (len(event["frames"]) != frame or any(
                row["frame"] != i for i, row in enumerate(event["frames"], 1))):
            raise BridgeError("Incomplete replay branch recording")
        return Episode(event["frames"], replay_json.get("matchSettings", {}), event.get("generation", 0))
    finally:
        if recording:
            try:
                bridge.wait_reply(bridge.stop_recording(), "ack", timeout=5.0)
            except BridgeError:
                pass
        if paused:
            try:
                bridge.wait_reply(bridge.resume(), "ack", timeout=5.0)
            except BridgeError:
                pass
