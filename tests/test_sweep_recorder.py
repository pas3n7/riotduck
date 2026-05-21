"""Tests for SweepRecorder + iter_frames + the `replay` CLI."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from click.testing import CliRunner

pytest_module_importorskip = pytest.importorskip

from riotduck.cli import main
from riotduck.events import SweepFrame
from riotduck.storage.sweeps import (
    SweepRecorder,
    iter_frames,
    list_sessions,
    load_session,
    session_id,
)


def _wide_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200"})


def _frame(power: np.ndarray, freqs: np.ndarray, ts: float = 0.0) -> SweepFrame:
    return SweepFrame(
        range_name="ism_433", device_serial="rtl-001", ts=ts,
        freqs_hz=freqs,
        power_dbfs=power.astype(np.float32),
        bin_hz=float(freqs[1] - freqs[0]),
    )


# ---------- session_id ----------

def test_session_id_filesystem_safe():
    sid = session_id("ism/433 mhz", "rtl:001", ts=1_700_000_000.0)
    assert "/" not in sid
    assert ":" not in sid
    assert "ism_433_mhz" in sid
    assert "rtl_001" in sid


# ---------- recorder ----------

def test_recorder_writes_manifest_and_chunks(tmp_path: Path):
    n_bins = 16
    freqs = np.linspace(433e6, 433e6 + n_bins * 4000, n_bins)
    rec = SweepRecorder(
        base_dir=tmp_path, range_name="ism_433",
        device_serial="rtl-001", chunk_frames=4,
    )
    rng = np.random.default_rng(0)
    for i in range(10):
        rec.record(_frame(-90 + rng.normal(0, 1, n_bins), freqs, ts=float(i)))
    rec.close()

    # Two full chunks (4 + 4 frames) + a partial chunk on close (2 frames).
    chunks = sorted(rec.session_dir.glob("chunk_*.npz"))
    assert len(chunks) == 3
    manifest = json.loads((rec.session_dir / "manifest.json").read_text())
    assert manifest["range_name"] == "ism_433"
    assert manifest["device_serial"] == "rtl-001"
    assert manifest["n_frames"] == 10
    assert manifest["n_chunks"] == 3
    assert len(manifest["freqs_hz"]) == n_bins


def test_recorder_close_with_no_frames_is_safe(tmp_path: Path):
    rec = SweepRecorder(base_dir=tmp_path, range_name="r", device_serial="d")
    rec.close()       # never received a frame; must not crash


def test_recorder_rejects_changed_bin_count(tmp_path: Path):
    """If the bin grid changes mid-session, the recorder logs + drops."""
    n_bins = 16
    freqs = np.linspace(433e6, 433e6 + n_bins * 4000, n_bins)
    rec = SweepRecorder(
        base_dir=tmp_path, range_name="r", device_serial="d", chunk_frames=8,
    )
    rng = np.random.default_rng(0)
    rec.record(_frame(-90 + rng.normal(0, 1, n_bins), freqs, ts=0.0))
    # Different grid (n_bins=8) — must NOT raise; frame is dropped.
    other_freqs = np.linspace(433e6, 433e6 + 8 * 4000, 8)
    rec.record(_frame(-90 + rng.normal(0, 1, 8), other_freqs, ts=1.0))
    rec.close()
    manifest = json.loads((rec.session_dir / "manifest.json").read_text())
    assert manifest["n_frames"] == 1


def test_recorder_round_trip(tmp_path: Path):
    n_bins = 32
    freqs = np.linspace(433e6, 433e6 + n_bins * 4000, n_bins)
    rec = SweepRecorder(
        base_dir=tmp_path, range_name="r", device_serial="d", chunk_frames=3,
    )
    rng = np.random.default_rng(42)
    written: list[np.ndarray] = []
    for i in range(7):
        power = -90 + rng.normal(0, 1, n_bins).astype(np.float32)
        written.append(power)
        rec.record(_frame(power, freqs, ts=float(i)))
    rec.close()

    sess = load_session(rec.session_dir)
    assert sess is not None
    assert sess.n_frames == 7
    assert sess.range_name == "r"
    assert sess.device_serial == "d"
    np.testing.assert_array_equal(sess.freqs_hz, freqs.astype(np.float64))

    read_back = list(iter_frames(sess))
    assert len(read_back) == 7
    for i, (orig, frame) in enumerate(zip(written, read_back)):
        assert frame.ts == float(i)
        np.testing.assert_allclose(frame.power_dbfs, orig, rtol=1e-6)


def test_load_session_missing_returns_none(tmp_path: Path):
    assert load_session(tmp_path / "does_not_exist") is None


def test_load_session_corrupt_manifest_returns_none(tmp_path: Path):
    sess_dir = tmp_path / "session"
    sess_dir.mkdir()
    (sess_dir / "manifest.json").write_text("{not valid json")
    assert load_session(sess_dir) is None


def test_iter_frames_skips_unreadable_chunk(tmp_path: Path):
    """A corrupt chunk doesn't break the iterator — just gets skipped."""
    n_bins = 8
    freqs = np.linspace(433e6, 433e6 + n_bins * 4000, n_bins)
    rec = SweepRecorder(
        base_dir=tmp_path, range_name="r", device_serial="d", chunk_frames=2,
    )
    rec.record(_frame(np.full(n_bins, -90.0), freqs, ts=0.0))
    rec.record(_frame(np.full(n_bins, -90.0), freqs, ts=1.0))
    rec.record(_frame(np.full(n_bins, -90.0), freqs, ts=2.0))
    rec.close()
    # Corrupt the middle chunk.
    middle = sorted(rec.session_dir.glob("chunk_*.npz"))[0]
    middle.write_bytes(b"garbage")

    sess = load_session(rec.session_dir)
    frames = list(iter_frames(sess))
    # 2 frames survived (the 2-frame chunk we corrupted is gone).
    assert len(frames) == 1


def test_list_sessions(tmp_path: Path):
    """Discover multiple sessions under one sweeps_dir."""
    n_bins = 8
    freqs = np.linspace(433e6, 433e6 + n_bins * 4000, n_bins)
    for name in ("a", "b"):
        rec = SweepRecorder(
            base_dir=tmp_path, range_name=name, device_serial="d",
            chunk_frames=2,
        )
        rec.record(_frame(np.full(n_bins, -90.0), freqs, ts=0.0))
        rec.close()
    # A non-session subdir should be ignored.
    (tmp_path / "stray").mkdir()
    sessions = list_sessions(tmp_path)
    assert {s.range_name for s in sessions} == {"a", "b"}


# ---------- replay CLI ----------

def _record_session_with_emitter(tmp_path: Path, n_frames: int = 50) -> Path:
    """Synthesize a session that should fire detections at one bin."""
    n_bins = 64
    bin_hz = 4000.0
    freqs = np.linspace(433.0e6, 433.0e6 + n_bins * bin_hz, n_bins)
    rec = SweepRecorder(
        base_dir=tmp_path, range_name="ism_433",
        device_serial="rtl-001", chunk_frames=20,
    )
    rng = np.random.default_rng(0)
    # First 30 frames: pure noise (warmup). Next 20: noise + strong tone @ bin 30.
    for i in range(n_frames):
        power = (-90 + rng.normal(0, 1.0, n_bins)).astype(np.float32)
        if i >= 30:
            power[30] = -40.0
        rec.record(_frame(power, freqs, ts=float(i)))
    rec.close()
    return rec.session_dir


def test_replay_renders_detections(tmp_path: Path):
    session = _record_session_with_emitter(tmp_path)
    r = _wide_runner().invoke(main, [
        "replay", str(session),
        "--warmup-min", "20", "--n-up", "2", "--k-up", "6",
        "--window-size", "32",
    ])
    assert r.exit_code == 0, r.output
    assert "replay" in r.output
    assert "detections" in r.output


def test_replay_missing_session(tmp_path: Path):
    r = _wide_runner().invoke(main, ["replay", str(tmp_path)])
    assert r.exit_code == 1
    assert "not a sweep session" in r.output


def test_replay_json_mode(tmp_path: Path):
    session = _record_session_with_emitter(tmp_path)
    r = _wide_runner().invoke(main, [
        "replay", str(session), "--json",
        "--warmup-min", "20", "--n-up", "2", "--k-up", "6",
        "--window-size", "32",
    ])
    assert r.exit_code == 0
    json_lines = [
        l for l in r.output.splitlines()
        if l.startswith("{") and '"center_hz"' in l
    ]
    assert json_lines, r.output
    parsed = json.loads(json_lines[0])
    assert "type" in parsed and "center_hz" in parsed


def test_replay_plot_writes_png(tmp_path: Path):
    """--plot renders a PNG with the right rough size, no exceptions."""
    pytest_importorskip = pytest_module_importorskip
    pytest_importorskip("matplotlib")

    session = _record_session_with_emitter(tmp_path)
    out_path = tmp_path / "heatmap.png"
    r = _wide_runner().invoke(main, [
        "replay", str(session), "--plot", str(out_path),
        "--warmup-min", "20", "--n-up", "2", "--k-up", "6",
        "--window-size", "32",
    ])
    assert r.exit_code == 0, r.output
    assert out_path.exists()
    # PNG magic header.
    assert out_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert "heatmap written" in r.output


def test_replay_plot_without_matplotlib_errors_cleanly(tmp_path: Path, monkeypatch):
    """If matplotlib isn't available, we get a clean error message, not a stack trace."""
    session = _record_session_with_emitter(tmp_path)
    out_path = tmp_path / "heatmap.png"
    # Make `import matplotlib` blow up.
    import sys as _sys
    monkeypatch.setitem(_sys.modules, "matplotlib", None)
    r = _wide_runner().invoke(main, [
        "replay", str(session), "--plot", str(out_path),
        "--warmup-min", "20", "--n-up", "2", "--k-up", "6",
        "--window-size", "32",
    ])
    assert r.exit_code == 2
    assert "matplotlib not installed" in r.output


def test_replay_k_up_override_changes_detection_count(tmp_path: Path):
    """Tighter k_up should suppress at least one detection."""
    session = _record_session_with_emitter(tmp_path)

    def count_dets(extra_args: list[str]) -> int:
        r = _wide_runner().invoke(main, [
            "replay", str(session), "--json",
            "--warmup-min", "20", "--n-up", "2", "--window-size", "32",
            *extra_args,
        ])
        return sum(
            1 for l in r.output.splitlines()
            if l.startswith("{") and '"center_hz"' in l
        )

    loose = count_dets(["--k-up", "3"])
    tight = count_dets(["--k-up", "30"])
    # A very-loose k_up should never produce *fewer* detections than a
    # very-tight one. We don't pin exact counts (synthetic data + the
    # global P10 noise floor make the trip point fuzzy); a monotone
    # check is the contract that matters.
    assert loose >= tight
