"""Persistent baselines.

Each (range, device) pair gets its own `<range>__<device>.npz` file
under `storage.baselines_dir`. On startup the runner loads it if it's
younger than `baseline_max_age_s`; otherwise it's ignored and the
engine warms up from scratch.

Layout:

    <baselines_dir>/<range_name>__<device_serial>.npz

The double-underscore separator is unambiguous since neither range
names nor SoapySDR device serials contain `__` in practice.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from loguru import logger

if TYPE_CHECKING:
    from riotduck.baseline import BaselineEngine


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(s: str) -> str:
    """Coerce a name to a filesystem-safe slug."""
    return _SAFE.sub("_", s) or "unnamed"


def baseline_path(
    baselines_dir: Path | str, range_name: str, device_serial: str
) -> Path:
    """Compute the on-disk path for a (range, device) baseline."""
    base = Path(baselines_dir)
    return base / f"{_safe(range_name)}__{_safe(device_serial)}.npz"


@dataclass
class BaselineInfo:
    """Metadata about a saved baseline snapshot."""

    path: Path
    range_slug: str
    device_slug: str
    saved_ts: float | None     # unix time when the snapshot was written
    age_s: float | None
    n_bins: int
    ring_filled: int
    window_size: int
    f_start_hz: float | None
    f_end_hz: float | None
    size_bytes: int

    @property
    def is_fresh(self) -> bool:
        """Whether the file is structurally OK (has a timestamp)."""
        return self.saved_ts is not None

    def warmup_complete(self, warmup_min: int) -> bool:
        return self.ring_filled >= max(warmup_min, 1)


def _parse_snapshot_meta(path: Path) -> BaselineInfo | None:
    """Read just enough of a .npz to populate BaselineInfo. None on
    error so callers can skip unreadable files without aborting a
    directory scan."""
    name = path.stem        # filename minus .npz
    if "__" in name:
        range_slug, device_slug = name.split("__", 1)
    else:
        range_slug, device_slug = name, ""

    try:
        size_bytes = path.stat().st_size
        with np.load(str(path)) as data:
            freqs = np.asarray(data["freqs_hz"])
            ring = np.asarray(data["ring"])
            ring_filled = int(np.asarray(data["ring_filled"]).flatten()[0])
            ts_arr = data["ts"] if "ts" in data.files else None
    except (OSError, ValueError, EOFError, KeyError) as e:
        logger.warning("baseline file unreadable: {} ({})", path, e)
        return None

    saved_ts: float | None = None
    if ts_arr is not None and ts_arr.size > 0:
        saved_ts = float(np.asarray(ts_arr).flatten()[0])
    age = (time.time() - saved_ts) if saved_ts else None

    n_bins = int(freqs.size)
    window_size = int(ring.shape[0]) if ring.ndim >= 1 else 0
    f_start = float(freqs[0]) if n_bins else None
    f_end = float(freqs[-1]) if n_bins else None

    return BaselineInfo(
        path=path,
        range_slug=range_slug,
        device_slug=device_slug,
        saved_ts=saved_ts,
        age_s=age,
        n_bins=n_bins,
        ring_filled=ring_filled,
        window_size=window_size,
        f_start_hz=f_start,
        f_end_hz=f_end,
        size_bytes=size_bytes,
    )


def list_baselines(baselines_dir: Path | str) -> list[BaselineInfo]:
    """Scan `baselines_dir` for `*.npz` files and return their metadata."""
    base = Path(baselines_dir)
    if not base.exists():
        return []
    out: list[BaselineInfo] = []
    for p in sorted(base.glob("*.npz")):
        info = _parse_snapshot_meta(p)
        if info is not None:
            out.append(info)
    return out


def find_baselines(
    baselines_dir: Path | str,
    range_name: str | None = None,
    device_serial: str | None = None,
) -> list[BaselineInfo]:
    """Return baselines whose slug matches the given range / device.

    Uses the same `_safe()` mangling the writer applies so the caller
    can pass the unmodified `range_name` from config / device serial
    from `DeviceInfo`.
    """
    target_r = _safe(range_name) if range_name else None
    target_d = _safe(device_serial) if device_serial else None
    out: list[BaselineInfo] = []
    for info in list_baselines(baselines_dir):
        if target_r is not None and info.range_slug != target_r:
            continue
        if target_d is not None and info.device_slug != target_d:
            continue
        out.append(info)
    return out


def save_baseline(
    path: Path | str, engine: "BaselineEngine"
) -> Path | None:
    """Persist an engine's snapshot to disk. Returns None if the engine
    has never ingested a frame (nothing useful to save).
    """
    if not engine._initialized:
        return None
    snap = engine.snapshot()
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # `np.savez_compressed` writes atomically-ish via a temp file
    # internally on most platforms; for our purposes (one writer,
    # readable on next startup) that's fine.
    np.savez_compressed(str(p), **snap)
    return p


def load_baseline(
    path: Path | str, max_age_s: float | None = None
) -> dict[str, np.ndarray] | None:
    """Read a baseline snapshot. Returns None if the file is missing,
    corrupt, or older than `max_age_s` (when set).
    """
    p = Path(path)
    if not p.exists():
        return None
    try:
        with np.load(str(p)) as data:
            snap = {k: np.array(data[k]) for k in data.files}
    except (OSError, ValueError, EOFError) as e:
        logger.warning("baseline file unreadable: {} ({})", p, e)
        return None

    if max_age_s is not None and max_age_s > 0:
        ts = snap.get("ts")
        if ts is None or ts.size == 0:
            logger.warning("baseline file has no timestamp; ignoring: {}", p)
            return None
        age = time.time() - float(ts.flatten()[0])
        if age > max_age_s:
            logger.info(
                "baseline file too old ({:.0f}s > {:.0f}s); skipping: {}",
                age, max_age_s, p,
            )
            return None
    return snap
