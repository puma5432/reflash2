"""macOS launcher for the instrumented SSF2 AIR payload."""
from __future__ import annotations
from contextlib import contextmanager
import os, re, signal, socket, subprocess, threading, time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator, Optional
from xml.dom import minidom

DEFAULT_PORT = 4567
WORKER_PORTS = (4660, 4661, 4662, DEFAULT_PORT)
_PORT_APP_IDS = {
    DEFAULT_PORT: "com.mcleodgaming.ssf2",
    4660: "com.mcleodgaming.ssf22",
    4661: "com.mcleodgaming.ssf23",
    4662: "com.mcleodgaming.ssf24",
}
_REPO_ROOT = Path(__file__).resolve().parents[3]
_VERSION_RE = re.compile(r"<versionNumber>\s*(\d{3})\.(\d)(\d)(\d)\.(\d{3})\s*</versionNumber>")
_lock = threading.Lock()
_spawned: Optional[subprocess.Popen] = None
_spawned_version: Optional[str] = None
_spawned_temp: Optional[TemporaryDirectory[str]] = None
_log_path: Optional[Path] = None

class LaunchError(RuntimeError): pass

def repo_root() -> Path: return _REPO_ROOT

def descriptor_version(app_xml: Path) -> Optional[str]:
    """Parse an AIR descriptor's <versionNumber> using SSF2 Version.getVersion() rules."""
    try:
        text = app_xml.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    major, minor, build, rev_hi, rev_lo = match.groups()
    return f"{int(major)}.{int(minor)}.{int(build)}.{int(rev_hi + rev_lo)}"

def payload_version(payload_dir: Path) -> Optional[str]:
    """Resolve the logical game_version of a staged AIR payload directory."""
    marker = payload_dir / "payload_version.txt"
    try:
        if marker.is_file():
            value = marker.read_text(encoding="utf-8").strip()
            if value:
                return value
    except OSError:
        pass
    return descriptor_version(payload_dir / "META-INF" / "AIR" / "application.xml")

def has_payload(game_version: str) -> bool:
    """Return True when an instrumented AIR payload is staged for ``game_version``."""
    for candidate in (_REPO_ROOT / ".macos" / "payloads" / game_version, _REPO_ROOT / ".macos" / "payload"):
        if payload_version(candidate) == game_version:
            return True
    return False

def port_open(host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = .5) -> bool:
    try:
        with socket.create_connection((host, port), timeout): return True
    except OSError: return False

def _resolve_air_sdk(air_sdk_home: Optional[str]) -> Path:
    candidates = ([air_sdk_home] if air_sdk_home else []) + ([os.environ["AIR_SDK_HOME"]] if os.environ.get("AIR_SDK_HOME") else [])
    for candidate in candidates:
        if (Path(candidate).expanduser() / "bin" / "adl").exists():
            return Path(candidate).expanduser()
    for candidate in sorted((Path.home() / "Developer").glob("AIRSDK*"), key=lambda path: path.name, reverse=True):
        if (candidate / "bin" / "adl").exists():
            return candidate
    raise LaunchError("No AIR SDK found. Install Harman AIR and set AIR_SDK_HOME.")

def _resolve_payload(game_version: Optional[str] = None) -> Path:
    if game_version is not None:
        versioned = _REPO_ROOT / ".macos" / "payloads" / game_version
        if payload_version(versioned) == game_version and (versioned / "SSF2.swf").exists():
            return versioned
    payload = _REPO_ROOT / ".macos" / "payload"
    app_xml = payload / "META-INF" / "AIR" / "application.xml"
    if app_xml.exists():
        if game_version is None or payload_version(payload) == game_version:
            return payload
    elif game_version is None or descriptor_version(_REPO_ROOT / "build" / "META-INF" / "AIR" / "application.xml") == game_version:
        prep = _REPO_ROOT / "tools" / "macos" / "prepare_macos_launch_payload.sh"
        if not prep.exists():
            raise LaunchError(f"Launch payload not found at {payload} and preparation script is missing ({prep}).")
        proc = subprocess.run(["bash", str(prep)], cwd=_REPO_ROOT, capture_output=True, text=True)
        if proc.returncode or not app_xml.exists():
            raise LaunchError(f"Payload preparation failed (exit {proc.returncode}).\n{(proc.stderr or proc.stdout or '').strip()[-2000:]}")
        if game_version is None or payload_version(payload) == game_version:
            return payload
    hint = ""
    if game_version == "1.3.1.2":
        hint = " Run `bash tools/rl/scripts/build_research_swf.sh --1312 <Resources>` first."
    elif game_version == "hayven-1.6":
        hint = " Run `bash tools/rl/scripts/build_research_swf.sh --hayven <ProjectHayvenDir>` first."
    raise LaunchError(f"No instrumented SSF2 {game_version} payload found at {_REPO_ROOT / '.macos' / 'payloads' / str(game_version)}.{hint}")

def _write_descriptor(source: Path, destination: Path, *, app_id: Optional[str] = None, visible: Optional[bool] = None) -> Path:
    with minidom.parse(str(source)) as doc:
        for tag, value in (("id", app_id), ("visible", None if visible is None else str(visible).lower())):
            if value is None:
                continue
            nodes = doc.getElementsByTagName(tag)
            if len(nodes) != 1 or not nodes[0].firstChild:
                raise LaunchError(f"Expected one AIR descriptor <{tag}> in {source}")
            nodes[0].firstChild.nodeValue = value
        destination.write_bytes(doc.toxml(encoding="utf-8"))
    return destination

def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=5)

def _stop_unlocked() -> None:
    global _spawned, _spawned_version, _spawned_temp
    if _spawned is not None:
        _terminate_process(_spawned)
        _spawned = None
    _spawned_version = None
    if _spawned_temp is not None:
        _spawned_temp.cleanup()
        _spawned_temp = None

def ensure_game_running(host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = 90., air_sdk_home: Optional[str] = None, verbose: bool = True, *, game_version: Optional[str] = None, visible: Optional[bool] = None) -> bool:
    global _spawned, _spawned_version, _spawned_temp, _log_path
    with _lock:
        if _spawned is not None and _spawned.poll() is not None:
            _stop_unlocked()
        if _spawned is not None and game_version is not None and _spawned_version != game_version:
            _stop_unlocked()
            close_deadline = time.monotonic() + 5.0
            while port_open(host, port) and time.monotonic() < close_deadline:
                time.sleep(0.1)
        if port_open(host, port):
            return True
        sdk, payload = _resolve_air_sdk(air_sdk_home), _resolve_payload(game_version)
        app_xml = payload / "META-INF" / "AIR" / "application.xml"
        resolved_version = payload_version(payload) or game_version
        if visible is not None or port != DEFAULT_PORT:
            if port not in _PORT_APP_IDS:
                raise LaunchError(f"Unsupported SSF2 bridge port {port}; expected one of {sorted(_PORT_APP_IDS)}")
            _spawned_temp = TemporaryDirectory()
            app_xml = _write_descriptor(
                app_xml,
                Path(_spawned_temp.name) / "application.xml",
                app_id=_PORT_APP_IDS[port] if port != DEFAULT_PORT else None,
                visible=visible,
            )
        log_dir = _REPO_ROOT / ".macos"
        log_dir.mkdir(exist_ok=True)
        _log_path = log_dir / (f"adl-{game_version}.log" if game_version else "adl.log")
        if verbose:
            label = f"SSF2 {resolved_version}" if resolved_version else "SSF2"
            print(f"[ssf2_rl] Launching {label} via {sdk / 'bin' / 'adl'} (log: {_log_path}) ...")
        with open(_log_path, "ab") as log:
            _spawned = subprocess.Popen([str(sdk / "bin" / "adl"), "-nodebug", str(app_xml), str(payload)], cwd=payload, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        _spawned_version = resolved_version
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(host, port):
            return False
        if _spawned is not None and _spawned.poll() is not None:
            raise LaunchError(f"Game process exited early (code {_spawned.returncode}). See {_log_path}.")
        time.sleep(.5)
    raise LaunchError(f"Timed out after {timeout:.0f}s waiting for the bridge on {host}:{port}. See {_log_path}.")

@contextmanager
def launch_worker(port: int, *, game_version: Optional[str] = None, visible: bool = False, timeout: float = 90., air_sdk_home: Optional[str] = None) -> Iterator[int]:
    """Launch an isolated AIR worker process bound to ``127.0.0.1:port``."""
    if port not in _PORT_APP_IDS:
        raise LaunchError(f"Unsupported SSF2 worker port {port}; expected one of {sorted(_PORT_APP_IDS)}")
    if port_open("127.0.0.1", port):
        raise LaunchError(f"Bridge worker port {port} is already in use")
    sdk, payload = _resolve_air_sdk(air_sdk_home), _resolve_payload(game_version)
    log_dir = _REPO_ROOT / ".macos"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"adl-worker-{port}.log"
    with TemporaryDirectory() as temp_dir:
        app_xml = _write_descriptor(
            payload / "META-INF" / "AIR" / "application.xml",
            Path(temp_dir) / "application.xml",
            app_id=_PORT_APP_IDS[port],
            visible=visible,
        )
        with open(log_path, "ab") as log:
            proc = subprocess.Popen([str(sdk / "bin" / "adl"), "-nodebug", str(app_xml), str(payload)], cwd=payload, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + timeout
            while not port_open("127.0.0.1", port):
                if proc.poll() is not None:
                    raise LaunchError(f"Worker on port {port} exited early (code {proc.returncode}). See {log_path}.")
                if time.monotonic() >= deadline:
                    raise LaunchError(f"Timed out waiting for worker bridge on 127.0.0.1:{port}. See {log_path}.")
                time.sleep(0.2)
            yield port
        finally:
            _terminate_process(proc)

def stop_game() -> None:
    with _lock:
        _stop_unlocked()

def game_log_path() -> Optional[Path]: return _log_path
