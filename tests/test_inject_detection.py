"""Verify ScannerAgent.inject_synthetic_detection() drives the
normal dispatch pipeline. Stubs out the SDR session so no hardware
or capture happens — we just confirm the Detection lands on the bus."""
from __future__ import annotations

import asyncio

import pytest

from riotduck.agents.scanner_agent import ScannerAgent
from riotduck.bus import EventBus
from riotduck.config import DetectionConfig, RangeConfig
from riotduck.events import Detection, Topics
from riotduck.sdr.manager import DeviceManager


@pytest.mark.asyncio
async def test_inject_requires_session():
    """Before run() acquires a session, injection must be a no-op."""
    agent = ScannerAgent(
        bus=EventBus(), manager=DeviceManager(),
        device_serial="x", ranges=[
            RangeConfig(name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000)
        ],
        detect_cfg=DetectionConfig(),
    )
    ok = await agent.inject_synthetic_detection(center_hz=433.92e6)
    assert ok is False


@pytest.mark.asyncio
async def test_inject_publishes_detection():
    bus = EventBus()
    agent = ScannerAgent(
        bus=bus, manager=DeviceManager(),
        device_serial="x", ranges=[
            RangeConfig(name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000)
        ],
        detect_cfg=DetectionConfig(),
        capture_enabled=False,        # skip the capture step
    )
    # Stub the session so the agent thinks run() has been called.
    agent._session = object()

    received: list = []
    async def collect():
        async with bus.subscribe(Topics.DETECTION) as sub:
            while True:
                _, p = await sub.queue.get()
                received.append(p)

    task = asyncio.create_task(collect())
    try:
        await asyncio.sleep(0)
        ok = await agent.inject_synthetic_detection(center_hz=433.92e6)
        assert ok is True
        await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    dets = [p for p in received if isinstance(p, Detection)]
    assert len(dets) == 1
    assert dets[0].type == "appearance"
    assert dets[0].range_name == "ism_433"
    assert abs(dets[0].center_hz - 433.92e6) < 1.0
    assert dets[0].device_serial == "x"


@pytest.mark.asyncio
async def test_inject_respects_range_override():
    bus = EventBus()
    agent = ScannerAgent(
        bus=bus, manager=DeviceManager(),
        device_serial="x", ranges=[
            RangeConfig(name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000),
            RangeConfig(name="ism_915", f_start=902e6, f_end=928e6, bin_hz=4000),
        ],
        detect_cfg=DetectionConfig(),
        capture_enabled=False,
    )
    agent._session = object()

    received: list = []
    async def collect():
        async with bus.subscribe(Topics.DETECTION) as sub:
            while True:
                _, p = await sub.queue.get()
                received.append(p)

    task = asyncio.create_task(collect())
    try:
        await asyncio.sleep(0)
        await agent.inject_synthetic_detection(
            center_hz=915.0e6, range_name="ism_915",
        )
        await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert received and received[0].range_name == "ism_915"
