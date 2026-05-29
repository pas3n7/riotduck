"""CaptureAgent: owns an `analyze`-role SDR, services retune-capture
jobs published by the Orchestrator.

The pre-detection ring buffer inside ScannerAgent already provides a
"fast path" capture when the detection's frequency falls inside the
sweep that produced it. That covers ~all real-world cases on a busy
SDR. The CaptureAgent handles the residual cases (buffered capture
unavailable) by acquiring a *different* device, retuning, and reading
without ever pausing the scanner agents.

Wiring (see runner.py):

    role: scan      → ScannerAgent
    role: analyze   → CaptureAgent (no scanner)
    role: auto      → ScannerAgent (current behavior, inline capture)

When at least one `analyze`-role device exists, the runner also spawns
an Orchestrator that routes capture requests to the bus. ScannerAgents
on `scan` / `auto` devices then *skip* their inline retune-capture
fallback (the Orchestrator + CaptureAgent pair handles it); the
buffered fast path is unaffected.

libusb safety: like ScannerAgent, this agent pins all SDR calls to a
single dedicated worker thread so the macOS libusb darwin backend's
event-waiter assertion doesn't fire under concurrent transfers from
multiple agents.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from loguru import logger

from riotduck.agents.base import Agent
from riotduck.bus import EventBus
from riotduck.capture import capture_for_detection, choose_capture_samp_rate
from riotduck.config import OrchestratorConfig, RangeConfig
from riotduck.events import (
    CaptureRequest,
    CaptureResult,
    Detection,
    Topics,
)
from riotduck.sdr.manager import DeviceManager


class CaptureAgent(Agent):
    """Captures on demand against a dedicated SDR (no sweep loop)."""

    def __init__(
        self,
        bus: EventBus,
        manager: DeviceManager,
        device_serial: str,
        ranges: list[RangeConfig],
        orch_cfg: OrchestratorConfig | None = None,
        captures_dir: str = "captures",
    ) -> None:
        super().__init__(bus)
        self.name = f"capture[{device_serial}]"
        self.manager = manager
        self.device_serial = device_serial
        self.ranges = ranges
        self.orch_cfg = orch_cfg or OrchestratorConfig()
        self.captures_dir = captures_dir
        self._range_by_name = {r.name: r for r in ranges}
        self._session = None
        self._executor: ThreadPoolExecutor | None = None

    async def _run_in_device_thread(self, fn, *args):
        if self._executor is None:
            return await asyncio.to_thread(fn, *args)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def run(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"sdr-cap-{self.device_serial}",
        )
        session = self.manager.acquire(self.device_serial, holder=self.name)
        self._session = session
        logger.info("{}: acquired SDR, ready for capture jobs", self.name)
        try:
            async with self.bus.subscribe(Topics.CAPTURE_REQUEST) as sub:
                while not self.should_stop():
                    try:
                        topic, payload = await sub.queue.get()
                    except asyncio.CancelledError:
                        return
                    if not isinstance(payload, CaptureRequest):
                        continue
                    if (payload.device_hint is not None
                            and payload.device_hint != self.device_serial):
                        # Operator pinned the request to a specific device
                        # and that device isn't us — leave it for whoever
                        # owns that serial.
                        continue
                    try:
                        await self._handle(payload)
                    except Exception as e:
                        logger.exception(
                            "{}: capture handler failed for {}: {}",
                            self.name, payload.detection_id[:8], e,
                        )
        finally:
            self._session = None
            self.manager.release(self.device_serial, session)
            if self._executor is not None:
                self._executor.shutdown(wait=True)
                self._executor = None

    async def _handle(self, req: CaptureRequest) -> None:
        # Synthesize a Detection-shaped object for capture_for_detection.
        # The originating ScannerAgent's Detection isn't on this bus topic;
        # the CaptureRequest carries enough info to drive the capture.
        det = Detection.new(
            type="appearance",
            range_name=req.range_name,
            device_serial=self.device_serial,
            center_hz=req.center_hz,
            bw_hz=req.bw_hz,
            power_dbfs=0.0,
            snr_db=0.0,
            bins=[0],
            first_seen_ts=0.0,
            last_seen_ts=0.0,
        )
        det.id = req.detection_id        # preserve the originating event's id

        rng = self._range_by_name.get(req.range_name)
        samp_rates = self._session.info.samp_rates or (2.4e6,)
        samp_rate = choose_capture_samp_rate(
            det, rng.samp_rate if rng else None, samp_rates,
        )
        gain = {}
        if rng is not None:
            gain = {
                k: v for k, v in rng.gain.model_dump().items() if v is not None
            }
        logger.info(
            "{}: capturing for det={} at {:.4f} MHz",
            self.name, req.detection_id[:8], req.center_hz / 1e6,
        )
        cap: CaptureResult | None = await self._run_in_device_thread(
            capture_for_detection,
            self._session,
            det,
            self.captures_dir,
            req.capture_ms,
            samp_rate,
            gain,
        )
        if cap is None:
            logger.warning(
                "{}: capture returned no data for det={}",
                self.name, req.detection_id[:8],
            )
            return
        await self.bus.publish(Topics.CAPTURE_RESULT, cap)
