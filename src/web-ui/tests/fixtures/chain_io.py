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
POSITIONS = ",".join(f"AUX{i}" for i in range(CH))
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


def _port_names(node_name: str) -> set[str]:
    ids = set(node_ids(node_name))
    return {((o.get("info") or {}).get("props") or {}).get("port.name")
            for o in _pw_dump()
            if o.get("type") == "PipeWire:Interface:Port"
            and ((o.get("info") or {}).get("props") or {}).get("node.id") in ids}


def link_all(out_node: str, out_prefix: str, in_node: str, in_prefix: str) -> None:
    """pw-link out_node:<out_prefix>AUXi -> in_node:<in_prefix>AUXi, i = 0..7."""
    want_out = {f"{out_prefix}AUX{i}" for i in range(CH)}
    want_in = {f"{in_prefix}AUX{i}" for i in range(CH)}
    assert wait(lambda: want_out <= _port_names(out_node), TIMEOUT_S), (
        f"{out_node} ports {sorted(_port_names(out_node))}, want {sorted(want_out)}")
    assert wait(lambda: want_in <= _port_names(in_node), TIMEOUT_S), (
        f"{in_node} ports {sorted(_port_names(in_node))}, want {sorted(want_in)}")
    for i in range(CH):
        r = subprocess.run(["pw-link", f"{out_node}:{out_prefix}AUX{i}",
                            f"{in_node}:{in_prefix}AUX{i}"],
                           capture_output=True, text=True, timeout=5)
        assert r.returncode == 0, f"pw-link AUX{i}: {r.stderr}"


class Capture:
    """pw-record of the 8 convolver-out ports (a stream, so GM keeps the links)."""

    def __init__(self, name: str, fmt: str = "f32"):
        self.name, self.fmt = name, fmt
        self.path = Path(tempfile.mkdtemp(prefix=f"{name}-")) / "cap.wav"
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["pw-record", "-P", "{ node.name = " + self.name + " node.autoconnect = false }",
             "--format", self.fmt, "--rate", str(RATE), "--channels", str(CH),
             "--channel-map", POSITIONS, str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        link_all(CONVOLVER_OUT, "output_", self.name, "input_")
        time.sleep(0.3)
        return self

    def __exit__(self, *exc):
        self.stop()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        if self.proc:
            _, err = self.proc.communicate(timeout=5)
            self.err = err.decode(errors="replace")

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

    def __init__(self, name: str, value: float, seconds: float):
        self.name = name
        self.path = Path(tempfile.mkdtemp(prefix=f"{name}-")) / "src.wav"
        sf.write(str(self.path), np.full((int(RATE * seconds), CH), value, dtype=np.float32),
                 RATE, subtype="FLOAT")
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["pw-play", "-P", "{ node.name = " + self.name + " node.autoconnect = false }",
             "--channel-map", POSITIONS, str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        link_all(self.name, "output_", CONVOLVER, "playback_")
        return self

    def __exit__(self, *exc):
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.communicate(timeout=5)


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
