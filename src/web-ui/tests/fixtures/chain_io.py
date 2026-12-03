"""Stream I/O at the convolver for the destructive tests (F-626, AD H1).

Both ends are STREAMS linked by hand, because on the local-demo stack:
- WirePlumber never links a playback stream (F-318 mugge-no-bypass), so
  `pw-play --target pi4audio-convolver` plays into nothing;
- GraphManager destroys every link it does not own that touches a node it
  knows (reconcile.rs phase 2), except links whose other end is a stream
  node (F-164). A null sink fed from pi4audio-convolver-out is not a stream:
  GM removes those links and the sink is never scheduled (CI 46376312734,
  "capture too short: 0 frames").
So the source is pw-play and the capture is pw-record, each with
node.autoconnect = false, linked port by port with pw-link.
"""

import os
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from fixtures.backend import _pw_dump

CONVOLVER = "pi4audio-convolver"          # Audio/Sink: playback_AUX0..7
CONVOLVER_OUT = "pi4audio-convolver-out"  # outputs: output_AUX0..7
CH = 8
RATE = 48000
TIMEOUT_S = 10.0


def wait(predicate, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.1)


def node_ids(name: str) -> list[int]:
    return [o["id"] for o in _pw_dump()
            if o.get("type") == "PipeWire:Interface:Node"
            and ((o.get("info") or {}).get("props") or {}).get("node.name") == name]


def _ports(node_name: str, direction: str) -> list[str]:
    """The node's port names of one direction ("in"/"out"), in port.id order."""
    ids = set(node_ids(node_name))
    ports = []
    for o in _pw_dump():
        if o.get("type") != "PipeWire:Interface:Port":
            continue
        info = o.get("info") or {}
        props = info.get("props") or {}
        if props.get("node.id") in ids and info.get("direction") in (direction, f"{direction}put"):
            ports.append((props.get("port.id", 0), props.get("port.name")))
    return [n for _, n in sorted(ports)]


def finish(proc) -> str:
    """Stop proc (if running) and return its stderr, read once (cached)."""
    if proc is None:
        return ""
    if not hasattr(proc, "err_text"):
        if proc.poll() is None:
            proc.terminate()
        try:
            _, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, err = proc.communicate(timeout=5)
        proc.err_text = (err or b"").decode(errors="replace")
    return proc.err_text


def _proc_diag(proc) -> str:
    if proc is None:
        return "no process"
    if proc.poll() is None:
        return "process running"
    return f"process exited rc={proc.returncode}, stderr: {finish(proc)[-1500:]!r}"


def _wait_ports(node_name: str, direction: str, n: int, proc=None) -> list[str]:
    got = wait(lambda: len(_ports(node_name, direction)) >= n
               or (proc is not None and proc.poll() is not None), TIMEOUT_S)
    ports = _ports(node_name, direction)
    assert len(ports) >= n, (
        f"{node_name}: {len(ports)} {direction} ports {ports}, want {n} "
        f"(node present: {bool(node_ids(node_name))}; {_proc_diag(proc)})")
    del got
    return ports[:n]


def link_all(out_node: str, in_node: str, proc=None) -> None:
    """Link the i-th output port of out_node to the i-th input port of
    in_node, i = 0..7, in port.id order (AUX0..AUX7 on the convolver)."""
    outs = _wait_ports(out_node, "out", CH, proc if out_node not in (CONVOLVER_OUT,) else None)
    ins = _wait_ports(in_node, "in", CH, proc if in_node not in (CONVOLVER,) else None)
    for o, i in zip(outs, ins):
        r = subprocess.run(["pw-link", f"{out_node}:{o}", f"{in_node}:{i}"],
                           capture_output=True, text=True, timeout=5)
        assert r.returncode == 0, f"pw-link {out_node}:{o} -> {in_node}:{i}: {r.stderr}"


def patched_root() -> str:
    """The patched PipeWire the stack runs (test-e2e exports PW_STORE =
    pipewire-patched, which carries the F-626 / F-632 patch)."""
    root = os.environ.get("PW_STORE", "")
    assert root, "PW_STORE is not set: cannot tell which PipeWire the capture uses"
    return os.path.realpath(root)


def client_libspa(pid: int) -> dict:
    """The capturing process's own binary and its mapped libspa-audioconvert
    (the f32 -> s32 conversion runs in the client's audioconvert)."""
    exe = os.path.realpath(f"/proc/{pid}/exe")
    conv = set()
    with open(f"/proc/{pid}/maps") as f:
        for line in f:
            path = line.split()[-1] if line.strip() else ""
            if path.endswith("libspa-audioconvert.so"):
                conv.add(os.path.realpath(path))
    return {"exe": exe, "audioconvert": sorted(conv)}


class Capture:
    """pw-record of the 8 convolver-out ports (a stream, so GM keeps the links)."""

    def __init__(self, name: str, fmt: str = "f32"):
        self.name, self.fmt = name, fmt
        # .aiff: pw-cat 1.6.2 (format_from_filename) forces SF_ENDIAN_CPU on
        # every container but OGG/FLAC/MPEG/AIFF, and libsndfile refuses that
        # for WAVEX (any WAV with > 2 channels) and W64: "Format not
        # recognised" (CI 46403021798 .wav, 46413563347 .w64). AIFF gets
        # SF_ENDIAN_FILE there and in 1.6.12, and holds 8 x s32 / f32.
        self.path = Path(tempfile.mkdtemp(prefix=f"{name}-")) / "cap.aiff"
        self.proc = None
        self.err = ""

    def __enter__(self):
        self.proc = subprocess.Popen(
            # --target 0: pw-cat clears PW_STREAM_FLAG_AUTOCONNECT (the props
            # alone may be overridden by the flag); nothing links it but us.
            ["pw-record", "--target", "0",
             "-P", f"node.name={self.name},node.autoconnect=false,node.dont-fallback=true",
             "--format", self.fmt, "--rate", str(RATE), "--channels", str(CH), str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        link_all(CONVOLVER_OUT, self.name, self.proc)
        time.sleep(0.3)
        # AE: the capture must convert on the SAME patched libspa as the
        # daemon, or an unpatched client proves nothing. Fail otherwise.
        root = patched_root()
        got = wait(lambda: client_libspa(self.proc.pid)["audioconvert"] or None, TIMEOUT_S) and \
            client_libspa(self.proc.pid)
        self.libspa = got or client_libspa(self.proc.pid)
        print(f"F-626 capture {self.name}: pw-record {self.libspa['exe']}, "
              f"audioconvert {self.libspa['audioconvert']}, patched root {root}")
        assert self.libspa["audioconvert"], (
            f"{self.name}: pw-record has no libspa-audioconvert mapped: {self.libspa}")
        assert all(p.startswith(root + "/") for p in self.libspa["audioconvert"]), (
            f"{self.name}: the capture converts on an UNPATCHED libspa-audioconvert "
            f"{self.libspa['audioconvert']}, not under the patched {root}")
        assert self.libspa["exe"].startswith(root + "/"), (
            f"{self.name}: pw-record {self.libspa['exe']} is not from the patched {root}")
        return self

    def __exit__(self, *exc):
        self.stop()

    def stop(self) -> None:
        self.err = finish(self.proc)

    def read(self, min_frames: int) -> np.ndarray:
        self.stop()
        diag = (f"pw-record rc={self.proc.returncode}, stderr: {self.err[-1500:]!r}; "
                f"file {self.path.stat().st_size if self.path.exists() else 'missing'} bytes")
        assert self.path.exists(), f"no capture file: {diag}"
        dtype = "float32" if self.fmt == "f32" else "int32"
        data, sr = sf.read(str(self.path), dtype=dtype, always_2d=True)
        assert sr == RATE and data.shape[1] == CH, (sr, data.shape, diag)
        assert len(data) >= min_frames, f"capture too short: {len(data)} frames; {diag}"
        return data


class Source:
    """pw-play of an 8-channel f32 signal into the convolver's 8 inputs."""

    def __init__(self, name: str, value: float, seconds: float, data=None):
        """value on every sample for `seconds`, or `data` (frames x 8) as is."""
        self.name = name
        self.path = Path(tempfile.mkdtemp(prefix=f"{name}-")) / "src.wav"
        if data is None:
            data = np.full((int(RATE * seconds), CH), value, dtype=np.float32)
        sf.write(str(self.path), np.asarray(data, dtype=np.float32), RATE, subtype="FLOAT")
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["pw-play", "--target", "0",
             "-P", f"node.name={self.name},node.autoconnect=false,node.dont-fallback=true",
             str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        link_all(self.name, CONVOLVER, self.proc)
        return self

    def __exit__(self, *exc):
        finish(self.proc)


SPEAKER_NODES = ("left_hp", "right_hp", "sub1_lp", "sub2_lp")   # AUX0..AUX3


def clamp_max() -> dict[int, float]:
    """The live backstop clamp limits (|Max|, linear FS) per speaker channel,
    from the convolver's Props (GM writes them at Open Gate, F-348)."""
    props: dict = {}
    for o in _pw_dump():
        info = o.get("info") or {}
        if (info.get("props") or {}).get("node.name") != CONVOLVER:
            continue
        for p in (info.get("params") or {}).get("Props", []):
            params = (p.get("params") or []) if isinstance(p, dict) else []
            for i in range(0, len(params) - 1, 2):
                if isinstance(params[i], str):
                    props[params[i]] = params[i + 1]
    out = {}
    for ch, node in enumerate(SPEAKER_NODES):
        v = props.get(f"clamp_{node}:Max")
        assert isinstance(v, (int, float)), f"no clamp_{node}:Max in the convolver Props"
        out[ch] = abs(float(v))
    return out
