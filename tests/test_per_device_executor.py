"""Verify ScannerAgent pins SDR I/O to a single dedicated thread.

The macOS libusb darwin backend asserts in libusb_unlock_event_waiters
when two threads do concurrent sync bulk transfers. Pinning each
device's libusb calls to one worker thread keeps each device's
transfers serial while letting two devices run concurrently on
separate threads.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from riotduck.agents.scanner_agent import ScannerAgent
from riotduck.bus import EventBus
from riotduck.config import DetectionConfig, RangeConfig
from riotduck.sdr.manager import DeviceManager


def _agent(serial: str = "x") -> ScannerAgent:
    return ScannerAgent(
        bus=EventBus(), manager=DeviceManager(),
        device_serial=serial, ranges=[
            RangeConfig(name="ism_433", f_start=433e6, f_end=434e6, bin_hz=4000),
        ],
        detect_cfg=DetectionConfig(),
    )


@pytest.mark.asyncio
async def test_run_in_device_thread_uses_single_thread():
    """Many calls into a single agent → all run on the SAME OS thread."""
    from concurrent.futures import ThreadPoolExecutor
    agent = _agent("dev-a")
    agent._executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="sdr-test",
    )
    try:
        threads: list[int] = []
        for _ in range(8):
            tid = await agent._run_in_device_thread(threading.get_ident)
            threads.append(tid)
        assert len(set(threads)) == 1, f"expected 1 thread, saw {set(threads)}"
    finally:
        agent._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_two_agents_use_distinct_threads():
    """Different agents' calls → distinct OS threads. This is the
    property we need so two libusb device handles don't reenter."""
    from concurrent.futures import ThreadPoolExecutor
    a = _agent("dev-a")
    b = _agent("dev-b")
    a._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sdr-a")
    b._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sdr-b")
    try:
        ta = await a._run_in_device_thread(threading.get_ident)
        tb = await b._run_in_device_thread(threading.get_ident)
        assert ta != tb
    finally:
        a._executor.shutdown(wait=True)
        b._executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_run_in_device_thread_falls_back_when_no_executor():
    """Without an executor (test-only path), the helper uses the
    default asyncio thread pool so unit tests don't need to mount
    an executor of their own."""
    agent = _agent("dev-a")
    assert agent._executor is None
    # Should not raise — just dispatches via asyncio.to_thread.
    result = await agent._run_in_device_thread(lambda: 42)
    assert result == 42
