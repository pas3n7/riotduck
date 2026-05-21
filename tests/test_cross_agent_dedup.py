"""Tests for cross-agent dedup via a shared EventTracker.

The behavior we're locking in: two ScannerAgents bound to different
devices but sweeping the same range can each independently produce a
Detection for the same physical signal. When they share an
EventTracker (as runner.run_scan() now wires them), exactly one of
those detections gets published; the second is folded as a
re-observation.
"""
from __future__ import annotations

import time

import pytest

from riotduck.dedup import EventTracker
from riotduck.events import Detection


def _det(
    type_: str = "appearance",
    center_hz: float = 433.92e6,
    device: str = "rtl-001",
    ts: float | None = None,
) -> Detection:
    return Detection.new(
        type=type_,
        range_name="ism_433",
        device_serial=device,
        center_hz=center_hz,
        bw_hz=8000.0,
        power_dbfs=-40.0,
        snr_db=30.0,
        bins=[100],
        first_seen_ts=ts if ts is not None else time.time(),
        last_seen_ts=ts if ts is not None else time.time(),
        ts=ts if ts is not None else time.time(),
    )


def test_two_devices_one_signal_publishes_once():
    """Two simulated ScannerAgents share a tracker. Both see the same
    burst → one publish, one suppression."""
    shared = EventTracker(re_observation_s=30.0)
    base_ts = 1000.0
    a = _det(device="rtl-001", ts=base_ts)
    b = _det(device="rtl-002", ts=base_ts + 0.05)    # 50 ms later
    pub_a = shared.observe(a)
    pub_b = shared.observe(b)
    assert pub_a is not None
    assert pub_b is None     # folded as re-observation


def test_per_device_trackers_publish_twice():
    """Regression baseline: SEPARATE trackers (the pre-fix behavior)
    DO produce two publishes for the same signal."""
    t1 = EventTracker(re_observation_s=30.0)
    t2 = EventTracker(re_observation_s=30.0)
    base_ts = 1000.0
    pub1 = t1.observe(_det(device="rtl-001", ts=base_ts))
    pub2 = t2.observe(_det(device="rtl-002", ts=base_ts + 0.05))
    assert pub1 is not None
    assert pub2 is not None    # each tracker thinks it's a fresh detection


def test_shared_tracker_preserves_event_id_across_devices():
    """When device #2 re-detects, its observation is folded — but if
    the original goes silent and comes back via either device, the
    operator should see the SAME event id (continuity)."""
    shared = EventTracker(re_observation_s=60.0)
    t0 = 1000.0
    first = shared.observe(_det(device="rtl-001", ts=t0))
    assert first is not None
    original_id = first.id

    # Disappearance from device 1.
    pub_disappear = shared.observe(_det(
        type_="disappearance", device="rtl-001", ts=t0 + 5,
    ))
    assert pub_disappear is not None
    assert pub_disappear.id == original_id

    # Appearance from device 2 (within re_observation_s) → reuses id.
    pub_back = shared.observe(_det(device="rtl-002", ts=t0 + 10))
    assert pub_back is not None
    assert pub_back.id == original_id


def test_shared_tracker_outside_window_starts_fresh_event():
    shared = EventTracker(re_observation_s=10.0)
    t0 = 1000.0
    first = shared.observe(_det(device="rtl-001", ts=t0))
    assert first is not None
    later = shared.observe(_det(device="rtl-002", ts=t0 + 100))
    assert later is not None
    assert later.id != first.id


def test_shared_tracker_distinct_centers_not_folded():
    shared = EventTracker(re_observation_s=30.0)
    t0 = 1000.0
    a = shared.observe(_det(device="rtl-001", center_hz=433.0e6, ts=t0))
    b = shared.observe(_det(device="rtl-002", center_hz=434.0e6, ts=t0 + 0.05))
    assert a is not None and b is not None
    assert a.id != b.id


def test_runner_wires_shared_tracker():
    """Verify ScannerAgent actually accepts and uses the shared tracker.

    We don't bring up the SDR/agent runtime here — just confirm the
    constructor wires the tracker through and that two agents share
    the same instance.
    """
    from riotduck.agents.scanner_agent import ScannerAgent
    from riotduck.config import DetectionConfig, RangeConfig
    from riotduck.sdr.manager import DeviceManager

    # Use object.__new__ to avoid the SDR-side setup that ScannerAgent
    # would otherwise want via DeviceManager. We only care about the
    # tracker plumbing.
    rng = RangeConfig(name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000)
    shared = EventTracker(re_observation_s=30.0)

    # Bus is required by Agent.__init__ — give a no-op stub.
    class _NoopBus:
        async def publish(self, *a, **k): ...
        def subscribe(self, *a, **k): ...

    a1 = ScannerAgent(
        bus=_NoopBus(), manager=DeviceManager(),
        device_serial="rtl-001", ranges=[rng],
        detect_cfg=DetectionConfig(),
        event_tracker=shared,
    )
    a2 = ScannerAgent(
        bus=_NoopBus(), manager=DeviceManager(),
        device_serial="rtl-002", ranges=[rng],
        detect_cfg=DetectionConfig(),
        event_tracker=shared,
    )
    assert a1._tracker is shared
    assert a2._tracker is shared
