"""Scanner agent: owns an SDR, sweeps a list of ranges, publishes frames.

When an appearance detection fires, the agent pauses sweeping, retunes
the same SDR to the detection's center frequency, records `capture_ms`
of I/Q to disk, sets `iq_path` on the detection event, and publishes
both `detection.appearance` and `capture.result`. The fingerprint
agent picks the capture result up from the bus.

This implements the spec §10 "single-SDR pause-for-analysis" behavior.
When the orchestrator/multi-SDR work lands (Phase 4), this inline
capture step will move into a dedicated CaptureAgent that the
orchestrator routes to a free SDR.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from loguru import logger

from riotduck.agents.base import Agent
from riotduck.baseline import BaselineEngine
from riotduck.bus import EventBus
from riotduck.capture import (
    capture_for_detection,
    capture_from_buffer,
    choose_capture_samp_rate,
)
from riotduck.config import (
    DetectionConfig,
    OrchestratorConfig,
    RangeConfig,
    StorageConfig,
)
from riotduck.dedup import EventTracker  # noqa: F401 — public re-export hint
from riotduck.events import Detection, Topics
from riotduck.scanner import Scanner, plan_sweep
from riotduck.sdr.base import DeviceLostError
from riotduck.sdr.manager import DeviceManager
from riotduck.storage.baselines import baseline_path, load_baseline, save_baseline
from riotduck.storage.sweeps import SweepRecorder

# A sweep can fail once for a transient reason; this many failures in a
# row means the device is gone (e.g. unplugged or re-enumerated after a
# USB hub change) and the agent gives up with DeviceLostError.
MAX_CONSECUTIVE_SWEEP_FAILURES = 5
# Delay before retrying a failed sweep doubles from the base up to the cap.
SWEEP_RETRY_BASE_S = 0.5
SWEEP_RETRY_MAX_S = 8.0


class ScannerAgent(Agent):
    def __init__(
        self,
        bus: EventBus,
        manager: DeviceManager,
        device_serial: str,
        ranges: list[RangeConfig],
        detect_cfg: DetectionConfig,
        orch_cfg: OrchestratorConfig | None = None,
        captures_dir: str = "captures",
        capture_enabled: bool = True,
        storage_cfg: StorageConfig | None = None,
        event_tracker: EventTracker | None = None,
        disable_retune_fallback: bool = False,
    ) -> None:
        super().__init__(bus)
        self.name = f"scanner[{device_serial}]"
        self.manager = manager
        self.device_serial = device_serial
        self.ranges = ranges
        self.detect_cfg = detect_cfg
        self.orch_cfg = orch_cfg or OrchestratorConfig()
        self.captures_dir = captures_dir
        self.capture_enabled = capture_enabled
        # When the runner has spawned a dedicated Orchestrator +
        # CaptureAgent pair, this scanner skips its retune-capture
        # fallback. The buffered-sweep fast path still runs locally —
        # those samples only exist on this device and are the cheapest
        # capture available — but a fast-path miss is now the
        # Orchestrator's problem to route to a free SDR.
        self.disable_retune_fallback = disable_retune_fallback
        self.storage_cfg = storage_cfg or StorageConfig()
        self._engines: dict[str, BaselineEngine] = {
            r.name: BaselineEngine(range_cfg=r, detect_cfg=detect_cfg) for r in ranges
        }
        self._range_by_name = {r.name: r for r in ranges}
        # Shared tracker (from the runner) when multiple ScannerAgents
        # are scanning overlapping ranges. Falls back to a local one for
        # standalone tests.
        self._tracker = event_tracker or EventTracker(
            re_observation_s=self.orch_cfg.re_observation_s,
            min_freq_tolerance_hz=detect_cfg.min_freq_tolerance_hz,
        )
        self._scanner: Scanner | None = None
        self._session = None             # exposed for synthetic-detection injection
        self._last_baseline_save_mono: float = 0.0
        self._recorders: dict[str, SweepRecorder] = {}
        # Per-device single-thread executor. The libusb darwin backend
        # asserts in libusb_unlock_event_waiters when two threads do
        # concurrent sync bulk transfers; running every libusb call for
        # this device on one dedicated thread sidesteps the bug while
        # keeping different devices independent. Created lazily in
        # run() so test-only construction stays free.
        self._executor: ThreadPoolExecutor | None = None
        if self.storage_cfg.record_sweeps:
            for r in ranges:
                self._recorders[r.name] = SweepRecorder(
                    base_dir=Path(self.storage_cfg.sweeps_dir),
                    range_name=r.name,
                    device_serial=device_serial,
                    chunk_frames=self.storage_cfg.sweep_chunk_frames,
                )

    async def _run_in_device_thread(self, fn, *args):
        """Submit `fn(*args)` to this agent's dedicated worker thread."""
        if self._executor is None:
            # Tests may call methods that hit this path without first
            # calling run(); fall back to asyncio.to_thread so the
            # behavior is unchanged outside the agent's run lifecycle.
            return await asyncio.to_thread(fn, *args)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    def _baseline_path_for(self, range_name: str) -> Path:
        return baseline_path(
            self.storage_cfg.baselines_dir, range_name, self.device_serial
        )

    def _restore_baselines(self) -> None:
        """Load .npz baselines for any range that has a fresh-enough one."""
        if not self.storage_cfg.baseline_persist:
            return
        for r in self.ranges:
            path = self._baseline_path_for(r.name)
            snap = load_baseline(path, max_age_s=self.storage_cfg.baseline_max_age_s)
            if snap is None:
                continue
            if self._engines[r.name].load_snapshot(snap):
                logger.info(
                    "{}: loaded baseline for {} from {}",
                    self.name, r.name, path,
                )
            else:
                logger.info(
                    "{}: baseline {} incompatible with current config; "
                    "starting fresh", self.name, path,
                )

    def _save_baselines(self) -> int:
        """Persist all initialized engines. Returns count saved."""
        if not self.storage_cfg.baseline_persist:
            return 0
        n = 0
        for name, engine in self._engines.items():
            try:
                if save_baseline(self._baseline_path_for(name), engine) is not None:
                    n += 1
            except Exception as e:
                logger.exception("{}: failed to save baseline {}: {}",
                                 self.name, name, e)
        return n

    async def run(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"sdr-{self.device_serial}",
        )
        session = self.manager.acquire(self.device_serial, holder=self.name)
        self._session = session
        try:
            scanner = Scanner(session)
            self._scanner = scanner
            plans = [
                plan_sweep(r, session.info.samp_rates or (2.4e6,))
                for r in self.ranges
            ]
            self._restore_baselines()
            self._last_baseline_save_mono = time.monotonic()
            logger.info(
                "{}: sweeping {} ranges, fft_size up to {}",
                self.name,
                len(plans),
                max((p.fft_size for p in plans), default=0),
            )

            failures = 0
            while not self.should_stop():
                for plan in plans:
                    if self.should_stop():
                        break
                    started = time.monotonic()
                    try:
                        frame = await self._run_in_device_thread(scanner.sweep, plan)
                        if frame.power_dbfs.size == 0:
                            # Every read came back empty: a reset or
                            # re-enumerated dongle can do this instead of
                            # raising.
                            raise RuntimeError(
                                f"no samples at any tune point of {plan.range_cfg.name}"
                            )
                    except Exception as e:
                        failures += 1
                        if failures == 1:
                            logger.exception(
                                "sweep failed for {}: {}", plan.range_cfg.name, e,
                            )
                        else:
                            # One traceback is enough; a dead device would
                            # otherwise repeat it for every sweep.
                            logger.warning(
                                "{}: sweep failed again for {} ({}/{}): {}",
                                self.name, plan.range_cfg.name, failures,
                                MAX_CONSECUTIVE_SWEEP_FAILURES, e,
                            )
                        if failures >= MAX_CONSECUTIVE_SWEEP_FAILURES:
                            raise DeviceLostError(
                                f"{self.device_serial}: {failures} consecutive "
                                f"sweep failures; last: {e}"
                            ) from e
                        await asyncio.sleep(min(
                            SWEEP_RETRY_BASE_S * 2 ** (failures - 1),
                            SWEEP_RETRY_MAX_S,
                        ))
                        continue
                    failures = 0

                    await self.bus.publish(Topics.SWEEP_FRAME, frame)

                    rec = self._recorders.get(plan.range_cfg.name)
                    if rec is not None:
                        await asyncio.to_thread(rec.record, frame)

                    engine = self._engines[plan.range_cfg.name]
                    detections = engine.ingest(frame)
                    await self._dispatch_detections(session, detections)

                    elapsed = time.monotonic() - started
                    slack = plan.range_cfg.repeat_s - elapsed
                    if slack > 0:
                        await asyncio.sleep(slack)
                    else:
                        await asyncio.sleep(0)

                # Periodic baseline persistence — checked outside the
                # plan loop so we don't I/O between every short sweep.
                if (
                    self.storage_cfg.baseline_persist
                    and self.storage_cfg.baseline_save_interval_s > 0
                    and time.monotonic() - self._last_baseline_save_mono
                    >= self.storage_cfg.baseline_save_interval_s
                ):
                    n = await asyncio.to_thread(self._save_baselines)
                    logger.debug("{}: persisted {} baseline(s)", self.name, n)
                    self._last_baseline_save_mono = time.monotonic()
        finally:
            try:
                await asyncio.to_thread(self._save_baselines)
            except Exception as e:
                logger.exception("{}: final baseline save failed: {}", self.name, e)
            for rec in self._recorders.values():
                try:
                    await asyncio.to_thread(rec.close)
                except Exception as e:
                    logger.exception("{}: failed to close sweep recorder: {}",
                                     self.name, e)
            self._session = None
            self.manager.release(self.device_serial, session)
            if self._executor is not None:
                # Single-thread executor: wait for any in-flight libusb
                # call to finish so we don't tear it down mid-transfer.
                self._executor.shutdown(wait=True)
                self._executor = None

    async def inject_synthetic_detection(
        self,
        *,
        center_hz: float,
        range_name: str | None = None,
        bw_hz: float = 8_000.0,
        snr_db: float = 30.0,
        power_dbfs: float = -30.0,
    ) -> bool:
        """Manually fire one Detection through this agent's pipeline.

        Used for end-to-end testing of the capture-on-detect flow
        without a live transmitter. Returns True if the agent was in
        a runnable state and the dispatch was attempted; False if the
        session hadn't been acquired yet (agent not started).

        The detection runs through the normal `_dispatch_detections`
        path, which means dedup, capture, fingerprint, and analysis
        all engage. Because the agent's `_scanner.find_capture_for_freq`
        won't have an in-memory tune that covers `center_hz` (we
        didn't sweep through it), the agent will fall back to the
        retune-capture branch — exactly the path that exercises
        "pause sweep, capture, resume."
        """
        import time as _t
        if self._session is None:
            logger.warning(
                "{}: inject_synthetic_detection called before run() acquired a session",
                self.name,
            )
            return False
        rng_name = range_name or (self.ranges[0].name if self.ranges else "")
        now = _t.time()
        det = Detection.new(
            type="appearance",
            ts=now,
            range_name=rng_name,
            device_serial=self.device_serial,
            center_hz=float(center_hz),
            bw_hz=float(bw_hz),
            power_dbfs=float(power_dbfs),
            snr_db=float(snr_db),
            bins=[0],
            first_seen_ts=now,
            last_seen_ts=now,
        )
        logger.info(
            "{}: injecting synthetic detection at {:.4f} MHz (range={}, id={})",
            self.name, center_hz / 1e6, rng_name, det.id[:8],
        )
        await self._dispatch_detections(self._session, [det])
        return True

    async def _dispatch_detections(self, session, detections: list[Detection]) -> None:
        for d in detections:
            to_publish = self._tracker.observe(d)
            if to_publish is None:
                # Re-observation within the window — silently folded.
                continue

            if to_publish.type == "appearance" and self.capture_enabled:
                try:
                    await self._capture_inline(session, to_publish)
                except Exception as e:
                    logger.exception("inline capture failed for {}: {}", to_publish.id, e)

            topic = (
                Topics.DETECTION_APPEARANCE
                if to_publish.type == "appearance"
                else Topics.DETECTION_DISAPPEARANCE
            )
            await self.bus.publish(topic, to_publish)
            await self.bus.publish(Topics.DETECTION, to_publish)
            # Per-burst signal for the auto-curation tracker. Fires
            # once per dedup-passing appearance (including re-emergences
            # after a disappearance), so a transmitter pressed N times
            # produces N observations even though the analyzer only
            # runs once per detection id.
            if to_publish.type == "appearance":
                await self.bus.publish(Topics.INTERNAL_APPEARANCE_RAW, to_publish)

    async def _capture_inline(self, session, detection: Detection) -> None:
        rng = self._range_by_name.get(detection.range_name)
        if rng is None:
            return

        # Preferred path: use the in-memory I/Q from the sweep that
        # produced this detection. The same samples that registered as
        # an FFT bin spike are guaranteed to contain the burst.
        if self._scanner is not None:
            tune = self._scanner.find_capture_for_freq(detection.center_hz)
            if tune is not None:
                # Pure file I/O — doesn't touch libusb. Use the default
                # executor so the device thread stays free for sweeps.
                cap = await asyncio.to_thread(
                    capture_from_buffer, tune, detection, self.captures_dir
                )
                if cap is not None:
                    detection.iq_path = cap.path
                    await self.bus.publish(Topics.CAPTURE_RESULT, cap)
                    return

        # Fallback: retune + re-read. Loses the burst on short
        # transmissions but is correct for steady emitters. Goes
        # through the device thread (touches libusb).
        #
        # When a dedicated CaptureAgent is wired in, this fallback is
        # disabled — instead, the Orchestrator publishes a
        # CaptureRequest that a CaptureAgent on another SDR services.
        # The detection is published with iq_path=None and the
        # FingerprintAgent waits for the CaptureResult on the bus.
        if self.disable_retune_fallback:
            logger.debug(
                "{}: buffered capture missed for {}; deferring to Orchestrator",
                self.name, detection.id[:8],
            )
            return
        samp_rate = choose_capture_samp_rate(
            detection,
            rng.samp_rate,
            session.info.samp_rates or (2.4e6,),
        )
        gain = {k: v for k, v in rng.gain.model_dump().items() if v is not None}
        cap = await self._run_in_device_thread(
            capture_for_detection,
            session,
            detection,
            self.captures_dir,
            self.orch_cfg.capture_ms,
            samp_rate,
            gain,
        )
        if cap is None:
            return
        detection.iq_path = cap.path
        await self.bus.publish(Topics.CAPTURE_RESULT, cap)
