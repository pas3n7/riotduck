"""Orchestrator: decides where capture jobs run.

Today's policy is intentionally simple. The orchestrator subscribes to
`detection.appearance` and asks: did the ScannerAgent already capture
this burst via its buffered fast path? If so (`detection.iq_path` is
set), do nothing — the FingerprintAgent will pick it up. If not,
publish a `CaptureRequest` for a CaptureAgent to service.

The CaptureRequest carries no `device_hint` by default — any
CaptureAgent listening (typically a single dedicated `analyze`-role
device) may claim it. With zero CaptureAgents the request goes
unfulfilled; that's fine for single-SDR and all-`auto` setups where
ScannerAgent's inline retune-capture fallback still runs.

This is the v0.1.13 minimum-viable split. Phase-4 follow-ups (see spec
§10):

  - Dynamic role reassignment for `auto` devices: pause one when a
    detection fires, resume after capture, even when it was sweeping.
  - Per-detection priority (appearance > disappearance), backpressure.
  - Multi-CaptureAgent affinity (e.g. pick the agent on the band the
    detection lives in).

Today's design lets a 2-SDR scan + dedicated-capture deployment work
without touching ScannerAgent semantics.
"""

from __future__ import annotations

import asyncio

from loguru import logger

from riotduck.agents.base import Agent
from riotduck.bus import EventBus
from riotduck.config import OrchestratorConfig
from riotduck.events import CaptureRequest, Detection, Topics


class Orchestrator(Agent):
    name = "orchestrator"

    def __init__(
        self,
        bus: EventBus,
        orch_cfg: OrchestratorConfig | None = None,
    ) -> None:
        super().__init__(bus)
        self.orch_cfg = orch_cfg or OrchestratorConfig()
        self._dispatched: set[str] = set()

    async def run(self) -> None:
        async with self.bus.subscribe(Topics.DETECTION_APPEARANCE) as sub:
            while not self.should_stop():
                try:
                    topic, payload = await sub.queue.get()
                except asyncio.CancelledError:
                    return
                if not isinstance(payload, Detection):
                    continue
                try:
                    await self._handle(payload)
                except Exception as e:
                    logger.exception("orchestrator handler failed: {}", e)

    async def _handle(self, det: Detection) -> None:
        # Buffered fast path already produced the capture — nothing to do.
        if det.iq_path:
            return
        # Avoid dispatching twice for the same logical event (cross-agent
        # dedup means a re-emergence after a disappearance will republish
        # with the same id).
        if det.id in self._dispatched:
            return
        self._dispatched.add(det.id)

        req = CaptureRequest(
            detection_id=det.id,
            range_name=det.range_name,
            center_hz=det.center_hz,
            bw_hz=det.bw_hz,
            capture_ms=self.orch_cfg.capture_ms,
            device_hint=None,            # any CaptureAgent may claim
        )
        logger.info(
            "orchestrator: routing capture for det={} at {:.4f} MHz "
            "(no buffered iq_path)",
            det.id[:8], det.center_hz / 1e6,
        )
        await self.bus.publish(Topics.CAPTURE_REQUEST, req)
