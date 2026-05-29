"""Tests for the auto-curation CandidateTracker."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from riotduck.library import CandidateTracker, Library


def test_does_not_promote_below_threshold(tmp_path: Path):
    tracker = CandidateTracker(
        candidate_path=tmp_path / "candidates.yaml",
        min_observations=3,
    )
    for _ in range(2):
        promoted = tracker.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=time.time(),
        )
        assert promoted is None
    assert not (tmp_path / "candidates.yaml").exists()


def test_promotes_at_threshold(tmp_path: Path):
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=3)
    promoted = None
    for _ in range(3):
        promoted = tracker.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=time.time(),
        )
    assert promoted is not None
    assert path.exists()
    lib = Library.load(path)
    assert len(lib) == 1
    e = lib.entries[0]
    assert "auto-curated" in e.tags
    assert e.match.modulation == "OOK"
    assert abs(e.match.center_hz - 433.92e6) < 1.0
    assert e.match.bw_3db_hz == pytest.approx(2000.0)
    assert e.match.symbol_rate_hz == pytest.approx(5900.0)


def test_only_promotes_once_per_bucket(tmp_path: Path):
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=3)
    promoted_ids: list[str | None] = []
    for _ in range(10):
        promoted_ids.append(tracker.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=time.time(),
        ))
    # Exactly one of the 10 observations triggered the promotion.
    assert sum(p is not None for p in promoted_ids) == 1
    assert len(Library.load(path)) == 1


def test_distinct_centers_promoted_separately(tmp_path: Path):
    """Two different center frequencies → two candidates."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=2)
    for _ in range(2):
        tracker.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    for _ in range(2):
        tracker.observe(
            center_hz=915.0e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    lib = Library.load(path)
    assert len(lib.entries) == 2
    centers = sorted(e.match.center_hz for e in lib.entries)
    assert abs(centers[0] - 433.92e6) < 1.0
    assert abs(centers[1] - 915.0e6) < 1.0


def test_close_centers_share_a_bucket(tmp_path: Path):
    """Centers within the same 50 kHz bucket count as the same signal."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(
        candidate_path=path, min_observations=3,
        center_bucket_hz=50_000.0,
    )
    # All three within 50 kHz of each other.
    for c in (433.910e6, 433.920e6, 433.930e6):
        tracker.observe(
            center_hz=c, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    # Should have promoted exactly one candidate (the 3rd observation).
    assert len(Library.load(path)) == 1


def test_different_modulations_in_same_bucket_are_distinct(tmp_path: Path):
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=2)
    for _ in range(2):
        tracker.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    for _ in range(2):
        tracker.observe(
            center_hz=433.92e6, modulation="FSK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    lib = Library.load(path)
    assert len(lib.entries) == 2
    mods = sorted(e.match.modulation for e in lib.entries)
    assert mods == ["FSK", "OOK"]


def test_load_existing_ids_prevents_duplicate_promotion(tmp_path: Path):
    """A restart should NOT re-promote an entry already on disk."""
    path = tmp_path / "candidates.yaml"
    # First tracker promotes.
    t1 = CandidateTracker(candidate_path=path, min_observations=2)
    for _ in range(2):
        t1.observe(center_hz=433.92e6, modulation="OOK",
                   bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0)
    assert len(Library.load(path)) == 1

    # Second tracker (simulating restart) sees the same signal another 5 times.
    t2 = CandidateTracker(candidate_path=path, min_observations=2)
    promoted_ids: list[str | None] = []
    for _ in range(5):
        promoted_ids.append(t2.observe(
            center_hz=433.92e6, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        ))
    # No new promotion — already on disk.
    assert all(p is None for p in promoted_ids)
    assert len(Library.load(path)) == 1


def test_means_used_for_promoted_entry(tmp_path: Path):
    """The promoted entry's center should reflect the running average."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(
        candidate_path=path, min_observations=3,
        center_bucket_hz=200_000.0,    # generous bucket
    )
    # Three observations at slightly different centers.
    centers = [433.90e6, 433.92e6, 433.94e6]
    for c in centers:
        tracker.observe(
            center_hz=c, modulation="OOK",
            bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
        )
    e = Library.load(path).entries[0]
    expected_mean = sum(centers) / 3
    assert abs(e.match.center_hz - expected_mean) < 1.0


# ---------- AnalysisAgent integration ----------

import asyncio
from unittest.mock import patch

import numpy as np

from riotduck.agents.analysis_agent import AnalysisAgent
from riotduck.analysis.classifier import AnalysisResult
from riotduck.bus import EventBus
from riotduck.events import Detection, Identification, Topics


def _miss_ident(detection_id: str, cap_path: str, ts: float = 0.0) -> Identification:
    return Identification(
        detection_id=detection_id, source="rtl_433",
        device_class=None,
        decoded={"_capture": {
            "iq_path": cap_path,
            "samp_rate": 1e6,
            "center_hz": 433.92e6,
            "duration_s": 0.05,
        }},
        confidence=0.0, ts=ts,
    )


@pytest.mark.asyncio
async def test_analysis_agent_drives_candidate_tracker(tmp_path: Path):
    """Three rtl_433 miss events on the same signal → one promotion."""
    # Create a real (empty-but-valid) cf32 file so the agent's existence
    # check passes.
    cap_path = tmp_path / "x.cf32"
    np.zeros(2048, dtype=np.complex64).tofile(str(cap_path))

    cand_path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=cand_path, min_observations=3)

    # Fixed analyzer result so every call looks identical.
    fake_result = AnalysisResult(
        samp_rate=1e6, duration_s=0.05,
        modulation="OOK", modulation_confidence=0.9,
        bw_3db_hz=2000.0, bw_6db_hz=3000.0, bw_20db_hz=8000.0,
        symbol_rate_hz=5900.0, freq_offset_hz=0.0,
    )

    bus = EventBus()
    agent = AnalysisAgent(bus=bus, candidate_tracker=tracker)
    agent_task = asyncio.create_task(agent.run())

    def _det_for(i: int) -> "Detection":
        return Detection.new(
            type="appearance", ts=float(i), range_name="ism_433",
            device_serial="dev", center_hz=433.92e6, bw_hz=2000.0,
            power_dbfs=-40.0, snr_db=30.0, bins=[0],
            first_seen_ts=float(i), last_seen_ts=float(i),
        )

    try:
        await asyncio.sleep(0)
        with patch("riotduck.agents.analysis_agent._load_and_analyze",
                   return_value=fake_result):
            for i in range(3):
                # The scanner publishes BOTH topics per real press —
                # raw-publish before dedup, then Identification after
                # the FingerprintAgent ran rtl_433+URH.
                await bus.publish(Topics.INTERNAL_APPEARANCE_RAW, _det_for(i))
                await bus.publish(
                    Topics.IDENTIFICATION,
                    _miss_ident(f"det_{i:03d}", str(cap_path), ts=float(i)),
                )
                await asyncio.sleep(0.02)
    finally:
        agent_task.cancel()
        try:
            await agent_task
        except asyncio.CancelledError:
            pass

    assert cand_path.exists()
    lib = Library.load(cand_path)
    assert len(lib) == 1
    assert lib.entries[0].match.modulation == "OOK"


# ---------- raw-observation path (the cross-agent-dedup case) ----------

def test_observe_raw_without_features_does_not_promote(tmp_path: Path):
    """Raw observations alone shouldn't write a candidate — we need
    modulation/bandwidth/sps from the analyzer first."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=3)
    for _ in range(5):
        promoted = tracker.observe_raw(center_hz=433.92e6, ts=time.time())
        assert promoted is None
    assert not path.exists()


def test_one_features_obs_plus_raw_obs_promotes(tmp_path: Path):
    """The cross-agent-dedup case: analyzer runs once on a folded
    detection id, then subsequent presses arrive as raw appearances.
    The combined count should cross the threshold on press 3."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=3)
    # Press 1: raw publish first, then analyzer caches features.
    # In the real flow ScannerAgent publishes INTERNAL_APPEARANCE_RAW
    # before the FingerprintAgent runs rtl_433+URH; AnalysisAgent calls
    # record_features after.
    tracker.observe_raw(center_hz=433.92e6, ts=0.0)
    tracker.record_features(
        center_hz=433.92e6, modulation="OOK",
        bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
    )
    assert not path.exists()
    # Press 2: raw only — analyzer skipped by AnalysisAgent's _seen gate.
    p = tracker.observe_raw(center_hz=433.92e6, ts=1.0)
    assert p is None
    assert not path.exists()
    # Press 3: raw only — should now cross threshold and promote.
    p = tracker.observe_raw(center_hz=433.92e6, ts=2.0)
    assert p is not None
    assert path.exists()
    lib = Library.load(path)
    assert len(lib) == 1
    assert lib.entries[0].match.modulation == "OOK"


def test_observe_raw_clusters_by_center_tolerance(tmp_path: Path):
    """Raw observations within `center_bucket_hz` of each other count
    toward the same cluster, matching the analyzer's bucket."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(
        candidate_path=path, min_observations=3, center_bucket_hz=50_000.0,
    )
    tracker.observe_raw(center_hz=433.92e6, ts=0.0)
    tracker.record_features(
        center_hz=433.92e6, modulation="OOK",
        bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
    )
    # Subsequent presses drift by ±10 kHz — same 50 kHz cluster.
    tracker.observe_raw(center_hz=433.915e6, ts=1.0)
    p = tracker.observe_raw(center_hz=433.925e6, ts=2.0)
    assert p is not None
    assert Library.load(path).get(p) is not None


def test_observe_raw_doesnt_re_promote(tmp_path: Path):
    """Once a bucket has been promoted, further raw observations
    should not re-emit."""
    path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=path, min_observations=2)
    tracker.observe_raw(center_hz=433.92e6, ts=0.0)
    tracker.record_features(
        center_hz=433.92e6, modulation="OOK",
        bw_3db_hz=2000.0, symbol_rate_hz=5900.0, ts=0.0,
    )
    first = tracker.observe_raw(center_hz=433.92e6, ts=1.0)
    assert first is not None
    # Now spam raw — no further promotions.
    for _ in range(10):
        assert tracker.observe_raw(center_hz=433.92e6, ts=2.0) is None
    assert len(Library.load(path)) == 1


@pytest.mark.asyncio
async def test_analysis_agent_promotes_via_raw_publish(tmp_path: Path):
    """End-to-end: ONE Identification miss (analyzer runs once) plus
    THREE INTERNAL_APPEARANCE_RAW events should promote, matching the
    live multi-SDR cross-agent-dedup behavior."""
    cap_path = tmp_path / "x.cf32"
    np.zeros(2048, dtype=np.complex64).tofile(str(cap_path))

    cand_path = tmp_path / "candidates.yaml"
    tracker = CandidateTracker(candidate_path=cand_path, min_observations=3)

    from riotduck.analysis.classifier import AnalysisResult
    fake_result = AnalysisResult(
        samp_rate=1e6, duration_s=0.05,
        modulation="OOK", modulation_confidence=0.9,
        bw_3db_hz=2000.0, bw_6db_hz=3000.0, bw_20db_hz=8000.0,
        symbol_rate_hz=5900.0, freq_offset_hz=0.0,
    )

    bus = EventBus()
    agent = AnalysisAgent(bus=bus, candidate_tracker=tracker)
    agent_task = asyncio.create_task(agent.run())
    try:
        await asyncio.sleep(0)
        # Press 1: rtl_433 miss publishes Identification + the
        # scanner publishes INTERNAL_APPEARANCE_RAW.
        det_id = "5fb2485e1fca4f539d2dba44accece62"
        det = Detection.new(
            type="appearance", ts=0.0, range_name="ism_433",
            device_serial="dev", center_hz=433.92e6, bw_hz=2000.0,
            power_dbfs=-40.0, snr_db=30.0, bins=[0],
            first_seen_ts=0.0, last_seen_ts=0.0,
        )
        det.id = det_id      # pin id to mimic cross-agent dedup folding
        with patch("riotduck.agents.analysis_agent._load_and_analyze",
                   return_value=fake_result):
            await bus.publish(Topics.INTERNAL_APPEARANCE_RAW, det)
            await bus.publish(
                Topics.IDENTIFICATION, _miss_ident(det_id, str(cap_path), ts=0.0)
            )
            await asyncio.sleep(0.05)

            # Press 2: same id → AnalysisAgent's _seen gate skips the
            # analyzer, but the raw publish still bumps the count.
            await bus.publish(Topics.INTERNAL_APPEARANCE_RAW, det)
            await asyncio.sleep(0.02)

            # Press 3: should cross the threshold.
            await bus.publish(Topics.INTERNAL_APPEARANCE_RAW, det)
            await asyncio.sleep(0.05)
    finally:
        agent_task.cancel()
        try:
            await agent_task
        except asyncio.CancelledError:
            pass

    assert cand_path.exists()
    lib = Library.load(cand_path)
    assert len(lib) == 1
    assert lib.entries[0].match.modulation == "OOK"
