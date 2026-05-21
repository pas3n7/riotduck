"""Persist sweep frames for offline replay.

Detection tuning is painful when every change requires another live
scan. The recorder writes each SweepFrame to disk during a normal
run; the replay CLI re-feeds the saved frames through a
BaselineEngine with possibly-different detection params and emits
the detections that *would* have fired.

Layout — one directory per scan session, one per (range, device):

    <sweeps_dir>/<range>__<device>__<YYYY-MM-DDTHH-MM-SS>/
        manifest.json            # constant per-session metadata
        chunk_0000.npz           # ts (1D f64), power_dbfs (2D f32: N x n_bins)
        chunk_0001.npz
        ...

Chunked .npz keeps recovery simple: a crash loses at most one
chunk's worth of frames (default 1000), and numpy's standard
tooling reads each file without custom parsing. `freqs_hz` and
other constants live in `manifest.json` so each chunk only stores
the per-frame data.

The recorder is intentionally synchronous + buffered: ScannerAgent
calls `record()` from a thread (via asyncio.to_thread) and the
flush hits disk in the same thread when the buffer fills. No
inter-thread queue, no background flusher to manage on shutdown.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import numpy as np
from loguru import logger

from riotduck.events import SweepFrame

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
DEFAULT_CHUNK_FRAMES = 1000

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(s: str) -> str:
    return _SAFE.sub("_", s) or "unnamed"


def session_id(range_name: str, device_serial: str, ts: float | None = None) -> str:
    """Build a self-describing, filesystem-safe session directory name."""
    when = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    stamp = when.strftime("%Y-%m-%dT%H-%M-%S")
    return f"{_safe(range_name)}__{_safe(device_serial)}__{stamp}"


@dataclass
class SweepRecorder:
    """Buffer SweepFrames in memory, flush chunks to disk.

    Lifecycle:
        rec = SweepRecorder(base_dir, "ism_433", "rtl-001")
        rec.start(freqs_hz=frame.freqs_hz, bin_hz=frame.bin_hz)
        for frame in ...:
            rec.record(frame)
        rec.close()       # flushes any partial chunk

    `start()` is split from `__init__` because the first SweepFrame
    is what tells us the frequency grid; we want the manifest written
    before any chunk lands so a reader can always interpret the data.
    """

    base_dir: Path
    range_name: str
    device_serial: str
    chunk_frames: int = DEFAULT_CHUNK_FRAMES
    session_dir: Path = field(init=False)
    n_chunks_written: int = 0
    n_frames_total: int = 0
    _started: bool = False
    _ts_buf: list[float] = field(default_factory=list)
    _power_buf: list[np.ndarray] = field(default_factory=list)
    _freqs_hz: np.ndarray | None = None
    _bin_hz: float = 0.0
    _started_ts: float = 0.0

    def __post_init__(self) -> None:
        sid = session_id(self.range_name, self.device_serial)
        self.session_dir = Path(self.base_dir) / sid

    def start(self, *, freqs_hz: np.ndarray, bin_hz: float) -> None:
        """Set the frequency grid + write the manifest. Idempotent."""
        if self._started:
            return
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self._freqs_hz = np.asarray(freqs_hz, dtype=np.float64)
        self._bin_hz = float(bin_hz)
        self._started_ts = time.time()
        self._write_manifest()
        self._started = True

    def record(self, frame: SweepFrame) -> None:
        if not self._started:
            self.start(freqs_hz=frame.freqs_hz, bin_hz=frame.bin_hz)
        # Shape guard: if a range's bin grid changes mid-session (e.g.,
        # the user edited the config and signal-HUP'd), refuse to mix.
        # Caller can rotate to a new session.
        if frame.power_dbfs.size != (self._freqs_hz.size if self._freqs_hz is not None else 0):
            logger.warning(
                "sweep recorder: bin count changed ({} -> {}); dropping frame",
                self._freqs_hz.size if self._freqs_hz is not None else 0,
                frame.power_dbfs.size,
            )
            return
        self._ts_buf.append(float(frame.ts))
        self._power_buf.append(np.asarray(frame.power_dbfs, dtype=np.float32))
        if len(self._ts_buf) >= self.chunk_frames:
            self._flush()

    def close(self) -> None:
        if self._ts_buf:
            self._flush()
        if self._started:
            self._write_manifest()      # refresh n_frames_total + n_chunks

    def _flush(self) -> None:
        if not self._ts_buf:
            return
        chunk_path = self.session_dir / f"chunk_{self.n_chunks_written:04d}.npz"
        ts_arr = np.asarray(self._ts_buf, dtype=np.float64)
        power_arr = np.stack(self._power_buf).astype(np.float32, copy=False)
        np.savez_compressed(str(chunk_path), ts=ts_arr, power_dbfs=power_arr)
        self.n_chunks_written += 1
        self.n_frames_total += len(self._ts_buf)
        self._ts_buf.clear()
        self._power_buf.clear()

    def _write_manifest(self) -> None:
        if self._freqs_hz is None:
            return
        manifest = {
            "schema_version": MANIFEST_VERSION,
            "range_name": self.range_name,
            "device_serial": self.device_serial,
            "freqs_hz": self._freqs_hz.tolist(),
            "bin_hz": self._bin_hz,
            "started_ts": self._started_ts,
            "chunk_frames": self.chunk_frames,
            "n_chunks": self.n_chunks_written,
            "n_frames": self.n_frames_total,
        }
        with (self.session_dir / MANIFEST_NAME).open("w") as f:
            json.dump(manifest, f, indent=2)


# ---------- reading ----------

@dataclass
class SweepSession:
    """Loaded metadata for a recorded sweep session."""

    path: Path
    range_name: str
    device_serial: str
    freqs_hz: np.ndarray
    bin_hz: float
    started_ts: float
    n_chunks: int
    n_frames: int
    chunk_frames: int


def load_session(session_dir: Path | str) -> SweepSession | None:
    """Read the manifest at `session_dir`. Returns None if absent."""
    d = Path(session_dir)
    manifest_path = d / MANIFEST_NAME
    if not manifest_path.exists():
        return None
    try:
        with manifest_path.open() as f:
            m = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("sweep session manifest unreadable: {} ({})", manifest_path, e)
        return None
    return SweepSession(
        path=d,
        range_name=m["range_name"],
        device_serial=m["device_serial"],
        freqs_hz=np.asarray(m["freqs_hz"], dtype=np.float64),
        bin_hz=float(m["bin_hz"]),
        started_ts=float(m.get("started_ts", 0.0)),
        n_chunks=int(m.get("n_chunks", 0)),
        n_frames=int(m.get("n_frames", 0)),
        chunk_frames=int(m.get("chunk_frames", DEFAULT_CHUNK_FRAMES)),
    )


def iter_frames(session: SweepSession) -> Iterator[SweepFrame]:
    """Yield SweepFrame objects in chronological order across all chunks."""
    chunks = sorted(session.path.glob("chunk_*.npz"))
    for chunk_path in chunks:
        try:
            with np.load(str(chunk_path)) as data:
                ts = np.asarray(data["ts"])
                power = np.asarray(data["power_dbfs"])
        except (OSError, KeyError, ValueError) as e:
            logger.warning("sweep chunk skipped: {} ({})", chunk_path, e)
            continue
        for i in range(ts.size):
            yield SweepFrame(
                range_name=session.range_name,
                device_serial=session.device_serial,
                ts=float(ts[i]),
                freqs_hz=session.freqs_hz,
                power_dbfs=power[i].astype(np.float32, copy=False),
                bin_hz=session.bin_hz,
            )


def list_sessions(sweeps_dir: Path | str) -> list[SweepSession]:
    """Scan `sweeps_dir` for subdirectories that look like sessions."""
    base = Path(sweeps_dir)
    if not base.exists():
        return []
    out: list[SweepSession] = []
    for sub in sorted(base.iterdir()):
        if not sub.is_dir():
            continue
        sess = load_session(sub)
        if sess is not None:
            out.append(sess)
    return out
