"""Tests for `riotduck baseline list/show/clear` and the helpers
behind them (list_baselines, find_baselines)."""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np
from click.testing import CliRunner

from riotduck.baseline import BaselineEngine
from riotduck.cli import main
from riotduck.config import DetectionConfig, RangeConfig
from riotduck.events import SweepFrame
from riotduck.storage.baselines import (
    baseline_path,
    find_baselines,
    list_baselines,
    save_baseline,
)


def _wide_runner() -> CliRunner:
    """Rich truncates table columns at the terminal width. The default
    CliRunner reports 80; widen it so tests can assert on full names."""
    return CliRunner(env={"COLUMNS": "200"})


def _frame(power: np.ndarray, freqs: np.ndarray, ts: float = 0.0) -> SweepFrame:
    return SweepFrame(
        range_name="t", device_serial="dev", ts=ts, freqs_hz=freqs,
        power_dbfs=power.astype(np.float32),
        bin_hz=float(freqs[1] - freqs[0]),
    )


def _make_saved_baseline(
    base_dir: Path, range_name: str, device_serial: str,
    n_bins: int = 32, frames: int = 40,
) -> Path:
    """Create + save a baseline; returns the .npz path."""
    bin_hz = 4000.0
    freqs = np.linspace(433.0e6, 433.0e6 + n_bins * bin_hz, n_bins)
    rng_cfg = RangeConfig(name=range_name, f_start=float(freqs[0]),
                          f_end=float(freqs[-1]), bin_hz=bin_hz)
    det = DetectionConfig(warmup_min=20, n_up=2, n_down=2, k_up=6, k_down=2,
                          window_size=64)
    eng = BaselineEngine(range_cfg=rng_cfg, detect_cfg=det)
    rng = np.random.default_rng(0)
    for ts in range(frames):
        noise = -90.0 + rng.normal(0, 1.0, size=n_bins)
        eng.ingest(_frame(noise, freqs, ts=float(ts)))
    path = baseline_path(base_dir, range_name, device_serial)
    save_baseline(path, eng)
    return path


# ---------- helpers ----------

def test_list_baselines_empty(tmp_path: Path):
    assert list_baselines(tmp_path) == []
    assert list_baselines(tmp_path / "does_not_exist") == []


def test_list_baselines_parses_metadata(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_902_928", "rtl-001", n_bins=16)

    infos = list_baselines(tmp_path)
    assert len(infos) == 2
    by_range = {i.range_slug: i for i in infos}
    a = by_range["ism_433"]
    assert a.device_slug == "rtl-001"
    assert a.n_bins == 32
    assert a.window_size == 64
    assert a.ring_filled == 40    # we wrote 40 frames
    assert a.age_s is not None and a.age_s < 5.0    # just-saved
    assert a.is_fresh
    assert by_range["ism_902_928"].n_bins == 16


def test_list_baselines_skips_unreadable(tmp_path: Path):
    _make_saved_baseline(tmp_path, "good", "dev")
    (tmp_path / "broken__dev.npz").write_bytes(b"not an npz file")
    infos = list_baselines(tmp_path)
    # Broken file is logged + skipped, good file survives.
    assert len(infos) == 1
    assert infos[0].range_slug == "good"


def test_find_baselines_filters_by_range(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_433", "rtl-002")
    _make_saved_baseline(tmp_path, "ism_902_928", "rtl-001")

    only_433 = find_baselines(tmp_path, range_name="ism_433")
    assert {i.device_slug for i in only_433} == {"rtl-001", "rtl-002"}

    only_rtl1 = find_baselines(tmp_path, device_serial="rtl-001")
    assert {i.range_slug for i in only_rtl1} == {"ism_433", "ism_902_928"}

    both = find_baselines(tmp_path, range_name="ism_433", device_serial="rtl-002")
    assert len(both) == 1
    assert both[0].range_slug == "ism_433" and both[0].device_slug == "rtl-002"


def test_find_baselines_slugifies_user_input(tmp_path: Path):
    """A range name containing chars that get mangled (e.g. '/') should
    still match by slug."""
    _make_saved_baseline(tmp_path, "ism/433 mhz", "dev")
    # On disk the file is `ism_433_mhz__dev.npz`. The user passes the
    # original name; find_baselines must mangle it the same way.
    got = find_baselines(tmp_path, range_name="ism/433 mhz")
    assert len(got) == 1


# ---------- CLI: list ----------

def test_baseline_list_empty(tmp_path: Path):
    r = _wide_runner().invoke(main, ["baseline", "list", "--path", str(tmp_path)])
    assert r.exit_code == 0
    assert "no baselines saved" in r.output


def test_baseline_list_renders_table(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_902_928", "rtl-001")
    r = _wide_runner().invoke(main, ["baseline", "list", "--path", str(tmp_path)])
    assert r.exit_code == 0, r.output
    assert "ism_433" in r.output
    assert "ism_902_928" in r.output
    assert "rtl-001" in r.output


# ---------- CLI: show ----------

def test_baseline_show_missing(tmp_path: Path):
    r = _wide_runner().invoke(main,
        ["baseline", "show", "no_such", "--path", str(tmp_path)])
    assert r.exit_code == 1
    assert "no baseline" in r.output


def test_baseline_show_details(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    r = _wide_runner().invoke(main,
        ["baseline", "show", "ism_433", "--path", str(tmp_path)])
    assert r.exit_code == 0, r.output
    assert "ism_433" in r.output
    assert "rtl-001" in r.output
    assert "bins:" in r.output
    assert "window filled:" in r.output


def test_baseline_show_disambiguates_multiple_devices(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_433", "rtl-002")
    # Without --device: should print the list of candidates and exit 1.
    r = _wide_runner().invoke(main,
        ["baseline", "show", "ism_433", "--path", str(tmp_path)])
    assert r.exit_code == 1
    assert "specify --device" in r.output
    assert "rtl-001" in r.output and "rtl-002" in r.output

    # With --device: shows exactly that one.
    r2 = _wide_runner().invoke(main, [
        "baseline", "show", "ism_433",
        "--device", "rtl-002", "--path", str(tmp_path),
    ])
    assert r2.exit_code == 0
    assert "rtl-002" in r2.output


# ---------- CLI: clear ----------

def test_baseline_clear_requires_all_or_filter(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    r = _wide_runner().invoke(main, ["baseline", "clear", "--path", str(tmp_path)])
    assert r.exit_code == 2
    assert "refusing to clear all" in r.output
    # Nothing was deleted.
    assert list_baselines(tmp_path)


def test_baseline_clear_all(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_902_928", "rtl-001")
    r = _wide_runner().invoke(main,
        ["baseline", "clear", "--all", "--path", str(tmp_path)])
    assert r.exit_code == 0
    assert list_baselines(tmp_path) == []


def test_baseline_clear_by_range(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    _make_saved_baseline(tmp_path, "ism_902_928", "rtl-001")
    r = _wide_runner().invoke(main, [
        "baseline", "clear", "--range", "ism_433", "--path", str(tmp_path),
    ])
    assert r.exit_code == 0
    remaining = {i.range_slug for i in list_baselines(tmp_path)}
    assert remaining == {"ism_902_928"}


def test_baseline_clear_dry_run_keeps_files(tmp_path: Path):
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    r = _wide_runner().invoke(main, [
        "baseline", "clear", "--all", "--dry-run", "--path", str(tmp_path),
    ])
    assert r.exit_code == 0
    assert "would delete" in r.output
    assert list_baselines(tmp_path)


def test_baseline_list_marks_stale(tmp_path: Path):
    """Backdate a snapshot's ts and confirm 'list' marks it stale."""
    _make_saved_baseline(tmp_path, "ism_433", "rtl-001")
    npz = list(tmp_path.glob("*.npz"))[0]
    with np.load(str(npz)) as data:
        contents = {k: np.array(data[k]) for k in data.files}
    contents["ts"] = np.array([time.time() - 99_999.0])
    np.savez_compressed(str(npz), **contents)
    # With default max_age (24h), this should be stale.
    r = _wide_runner().invoke(main, ["baseline", "list", "--path", str(tmp_path)])
    assert r.exit_code == 0
    assert "stale" in r.output
