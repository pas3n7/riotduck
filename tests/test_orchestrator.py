"""Tests for the Orchestrator + CaptureAgent split.

Orchestrator: routes capture jobs to the bus when ScannerAgent's
buffered fast path didn't produce an iq_path. CaptureAgent: services
those routed jobs against a dedicated `analyze`-role SDR.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import numpy as np
import pytest

from riotduck.agents.capture_agent import CaptureAgent
from riotduck.agents.orchestrator import Orchestrator
from riotduck.bus import EventBus
from riotduck.config import OrchestratorConfig, RangeConfig
from riotduck.events import (
    CaptureRequest,
    CaptureResult,
    Detection,
    Topics,
)
from riotduck.sdr.base import DeviceInfo, SDRSession
from riotduck.sdr.manager import DeviceManager, DeviceRecord


# ---------- Orchestrator ----------

def _det(**kw) -> Detection:
    base = dict(
        type="appearance", range_name="ism_433", device_serial="dev",
        center_hz=433.92e6, bw_hz=8000.0, power_dbfs=-40.0,
        snr_db=25.0, bins=[100], first_seen_ts=time.time(),
        last_seen_ts=time.time(),
    )
    base.update(kw)
    return Detection.new(**base)


@pytest.mark.asyncio
async def test_orchestrator_routes_when_iq_path_missing():
    """Detection without iq_path → orchestrator publishes a
    CaptureRequest with no device_hint."""
    bus = EventBus()
    orch = Orchestrator(bus=bus, orch_cfg=OrchestratorConfig(capture_ms=500))

    requests: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_REQUEST) as sub:
            while True:
                _, p = await sub.queue.get()
                requests.append(p)

    collector = asyncio.create_task(collect())
    orch_task = asyncio.create_task(orch.run())
    try:
        await asyncio.sleep(0)
        det = _det()
        # iq_path is None by default
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.03)
    finally:
        orch_task.cancel()
        collector.cancel()
        for t in (orch_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    reqs = [r for r in requests if isinstance(r, CaptureRequest)]
    assert len(reqs) == 1
    assert reqs[0].detection_id == det.id
    assert reqs[0].center_hz == det.center_hz
    assert reqs[0].device_hint is None       # any CaptureAgent may claim
    assert reqs[0].capture_ms == 500.0


@pytest.mark.asyncio
async def test_orchestrator_skips_when_iq_path_set():
    """Buffered fast path already produced the capture — no routing."""
    bus = EventBus()
    orch = Orchestrator(bus=bus)

    requests: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_REQUEST) as sub:
            while True:
                _, p = await sub.queue.get()
                requests.append(p)

    collector = asyncio.create_task(collect())
    orch_task = asyncio.create_task(orch.run())
    try:
        await asyncio.sleep(0)
        det = _det()
        det.iq_path = "captures/2026-05-28/abc.cf32"
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.03)
    finally:
        orch_task.cancel()
        collector.cancel()
        for t in (orch_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    assert requests == []


@pytest.mark.asyncio
async def test_orchestrator_dedupes_same_detection_id():
    """Cross-agent dedup re-emerges the same id after a disappearance;
    Orchestrator should not double-route."""
    bus = EventBus()
    orch = Orchestrator(bus=bus)

    requests: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_REQUEST) as sub:
            while True:
                _, p = await sub.queue.get()
                requests.append(p)

    collector = asyncio.create_task(collect())
    orch_task = asyncio.create_task(orch.run())
    try:
        await asyncio.sleep(0)
        det = _det()
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.02)
        # Re-publish with the same id (simulating dedup re-emergence).
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.02)
    finally:
        orch_task.cancel()
        collector.cancel()
        for t in (orch_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    assert len([r for r in requests if isinstance(r, CaptureRequest)]) == 1


# ---------- CaptureAgent ----------

class _FakeSession(SDRSession):
    def __init__(self, sr: float = 2.4e6) -> None:
        self._sr = sr
        self._info = DeviceInfo(
            serial="cap-001", type="rtlsdr", driver="fake",
            tuning_range_hz=(24e6, 1.7e9),
            samp_rates=(250e3, 1.024e6, 2.4e6),
            gain_stages=("tuner",),
        )
        self.center_calls: list[float] = []
        self.sr_calls: list[float] = []
        self.gain_calls: list[dict] = []
        self.read_sizes: list[int] = []

    @property
    def info(self) -> DeviceInfo:
        return self._info

    def set_center_hz(self, hz: float) -> None:
        self.center_calls.append(hz)

    def set_samp_rate(self, sps: float) -> float:
        self.sr_calls.append(sps)
        self._sr = sps
        return sps

    def set_gain(self, stages):
        self.gain_calls.append(dict(stages))

    def read_iq(self, n_samples: int) -> np.ndarray:
        self.read_sizes.append(n_samples)
        return np.zeros(n_samples, dtype=np.complex64)

    def close(self) -> None:
        pass


def _manager_with_fake(serial: str, session: _FakeSession) -> DeviceManager:
    """Stub a DeviceManager whose acquire/release return the given session."""
    mgr = DeviceManager()
    rec = DeviceRecord(info=session.info, backend=None)
    mgr._records = {serial: rec}        # type: ignore[attr-defined]
    mgr.acquire = lambda s, holder: session     # type: ignore[assignment]
    mgr.release = lambda s, sess=None: None     # type: ignore[assignment]
    return mgr


@pytest.mark.asyncio
async def test_capture_agent_services_request(tmp_path: Path):
    """CaptureRequest → CaptureAgent retunes + reads + publishes
    CaptureResult."""
    session = _FakeSession()
    mgr = _manager_with_fake("cap-001", session)
    rng = RangeConfig(
        name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000,
        samp_rate=2.4e6,
    )
    bus = EventBus()
    agent = CaptureAgent(
        bus=bus, manager=mgr, device_serial="cap-001",
        ranges=[rng], orch_cfg=OrchestratorConfig(capture_ms=10),
        captures_dir=str(tmp_path),
    )

    results: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_RESULT) as sub:
            while True:
                _, p = await sub.queue.get()
                results.append(p)

    collector = asyncio.create_task(collect())
    agent_task = asyncio.create_task(agent.run())
    try:
        await asyncio.sleep(0.05)        # let the agent acquire + subscribe
        await bus.publish(Topics.CAPTURE_REQUEST, CaptureRequest(
            detection_id="abc",
            range_name="ism_433",
            center_hz=433.92e6,
            bw_hz=8000.0,
            capture_ms=10.0,
        ))
        await asyncio.sleep(0.1)
    finally:
        agent_task.cancel()
        collector.cancel()
        for t in (agent_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    assert len(session.center_calls) == 1
    assert abs(session.center_calls[0] - 433.92e6) < 1.0
    caps = [r for r in results if isinstance(r, CaptureResult)]
    assert len(caps) == 1
    assert caps[0].detection_id == "abc"
    assert Path(caps[0].path).exists()


@pytest.mark.asyncio
async def test_capture_agent_respects_device_hint(tmp_path: Path):
    """A CaptureRequest with a device_hint that doesn't match THIS
    agent's serial should be ignored, so a different CaptureAgent can
    claim it."""
    session = _FakeSession()
    mgr = _manager_with_fake("cap-001", session)
    rng = RangeConfig(
        name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000,
        samp_rate=2.4e6,
    )
    bus = EventBus()
    agent = CaptureAgent(
        bus=bus, manager=mgr, device_serial="cap-001",
        ranges=[rng], captures_dir=str(tmp_path),
    )

    results: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_RESULT) as sub:
            while True:
                _, p = await sub.queue.get()
                results.append(p)

    collector = asyncio.create_task(collect())
    agent_task = asyncio.create_task(agent.run())
    try:
        await asyncio.sleep(0.05)
        await bus.publish(Topics.CAPTURE_REQUEST, CaptureRequest(
            detection_id="abc",
            range_name="ism_433",
            center_hz=433.92e6,
            bw_hz=8000.0,
            capture_ms=10.0,
            device_hint="cap-OTHER",     # pin to a different agent
        ))
        await asyncio.sleep(0.05)
    finally:
        agent_task.cancel()
        collector.cancel()
        for t in (agent_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    assert session.center_calls == []        # never claimed
    assert results == []


@pytest.mark.asyncio
async def test_scanner_skips_retune_fallback_when_disabled(tmp_path: Path):
    """ScannerAgent with disable_retune_fallback=True publishes the
    detection without iq_path, leaving Orchestrator to route."""
    from riotduck.agents.scanner_agent import ScannerAgent
    from riotduck.config import DetectionConfig

    session = _FakeSession()
    mgr = _manager_with_fake("scan-001", session)
    rng = RangeConfig(
        name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000,
        samp_rate=2.4e6,
    )
    bus = EventBus()
    scanner = ScannerAgent(
        bus=bus, manager=mgr, device_serial="scan-001",
        ranges=[rng], detect_cfg=DetectionConfig(),
        captures_dir=str(tmp_path),
        capture_enabled=True,
        disable_retune_fallback=True,
    )
    scanner._session = session              # mimic run() lifecycle

    appearances: list = []
    async def collect():
        async with bus.subscribe(Topics.DETECTION_APPEARANCE) as sub:
            while True:
                _, p = await sub.queue.get()
                appearances.append(p)

    collector = asyncio.create_task(collect())
    try:
        await asyncio.sleep(0)
        ok = await scanner.inject_synthetic_detection(
            center_hz=433.92e6, range_name="ism_433",
        )
        assert ok
        await asyncio.sleep(0.05)
    finally:
        collector.cancel()
        try:
            await collector
        except asyncio.CancelledError:
            pass

    # Detection went out, but the SDR was never tuned/read — the
    # retune fallback was skipped, leaving the Orchestrator to route.
    dets = [d for d in appearances if isinstance(d, Detection)]
    assert len(dets) == 1
    assert dets[0].iq_path is None          # capture deferred
    assert session.center_calls == []       # SDR never touched
    assert session.read_sizes == []


@pytest.mark.asyncio
async def test_orchestrator_plus_capture_agent_end_to_end(tmp_path: Path):
    """The full happy path: scanner-style detection missing iq_path
    → orchestrator routes → capture agent handles → CaptureResult."""
    session = _FakeSession()
    mgr = _manager_with_fake("cap-001", session)
    rng = RangeConfig(
        name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000,
        samp_rate=2.4e6,
    )
    bus = EventBus()
    orch = Orchestrator(bus=bus, orch_cfg=OrchestratorConfig(capture_ms=10))
    cap_agent = CaptureAgent(
        bus=bus, manager=mgr, device_serial="cap-001",
        ranges=[rng], orch_cfg=OrchestratorConfig(capture_ms=10),
        captures_dir=str(tmp_path),
    )

    results: list = []
    async def collect():
        async with bus.subscribe(Topics.CAPTURE_RESULT) as sub:
            while True:
                _, p = await sub.queue.get()
                results.append(p)

    collector = asyncio.create_task(collect())
    orch_task = asyncio.create_task(orch.run())
    cap_task = asyncio.create_task(cap_agent.run())
    try:
        await asyncio.sleep(0.05)
        det = _det()
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.1)
    finally:
        orch_task.cancel()
        cap_task.cancel()
        collector.cancel()
        for t in (orch_task, cap_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    caps = [r for r in results if isinstance(r, CaptureResult)]
    assert len(caps) == 1
    assert caps[0].detection_id == det.id
