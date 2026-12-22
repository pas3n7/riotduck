"""Top-level runner that wires bus + manager + agents + sinks together.

In v1 the wiring policy is simple:

- For each discovered device with role in {scan, auto}, start a
  ScannerAgent assigned the configured ranges. By default each device
  sweeps every range; a device entry with `ranges:` sweeps only those
  (see `assign_ranges`).
- Notification sinks subscribe to the bus.
- Ctrl-C / SIGTERM triggers a clean shutdown.
"""

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress

from loguru import logger

from riotduck.agents.analysis_agent import AnalysisAgent
from riotduck.agents.capture_agent import CaptureAgent
from riotduck.agents.fingerprint_agent import FingerprintAgent
from riotduck.agents.orchestrator import Orchestrator
from riotduck.agents.scanner_agent import ScannerAgent
from riotduck.library import CandidateTracker, Library
from riotduck.bus import EventBus
from riotduck.config import Config, RangeConfig, RangeRef
from riotduck.dedup import EventTracker
from riotduck.notify import build_sinks
from riotduck.sdr.manager import DeviceManager, DeviceRecord


def _materialize_ranges(items: list[RangeConfig | RangeRef]) -> list[RangeConfig]:
    out: list[RangeConfig] = []
    for it in items:
        if isinstance(it, RangeConfig):
            out.append(it)
        else:
            raise RuntimeError(
                f"unresolved range reference {it.use!r}; use load_config()"
            )
    return out


def assign_ranges(
    devices: list[DeviceRecord], ranges: list[RangeConfig]
) -> dict[str, list[RangeConfig]]:
    """Map each scan device's serial to the ranges it should sweep.

    A device whose record has `ranges` set sweeps only those ranges; a
    device without it sweeps every range. A range that ends up with no
    device (its pinned device is missing, say) is added to every device
    so the band is still covered, at the cost of sharing sweep time.
    """
    by_name = {r.name: r for r in ranges}
    out: dict[str, list[RangeConfig]] = {}
    for rec in devices:
        names = rec.ranges if rec.ranges is not None else list(by_name)
        out[rec.info.serial] = [by_name[n] for n in names if n in by_name]
    covered = {r.name for assigned in out.values() for r in assigned}
    orphans = [r for r in ranges if r.name not in covered]
    if orphans and out:
        logger.warning(
            "no present device is assigned {}; sweeping on every scan device",
            [r.name for r in orphans],
        )
        for assigned in out.values():
            assigned.extend(orphans)
    return out


async def run_scan(
    config: Config,
    *,
    inject_detection_hz: float | None = None,
    inject_after_s: float = 10.0,
    inject_range: str | None = None,
) -> None:
    bus = EventBus()
    manager = DeviceManager()
    records = manager.discover()
    if not records:
        logger.error("no SDR devices discovered; aborting")
        return
    manager.apply_device_configs(config.devices)

    ranges = _materialize_ranges(config.ranges)
    if not ranges:
        logger.error("no ranges configured; nothing to scan")
        return

    # Partition devices by role.
    all_devices = manager.list()
    analyze_devices = [r for r in all_devices if r.role == "analyze"]
    scan_devices = [r for r in all_devices if r.role in ("scan", "auto")]
    if not scan_devices and not analyze_devices:
        logger.warning("no role-tagged devices; using all discovered as scan")
        scan_devices = all_devices
    elif not scan_devices:
        logger.warning("no scan/auto devices; running capture-only mode")

    capture_enabled = (
        config.identification.rtl_433.enabled or config.identification.urh.enabled
    )

    # When a dedicated CaptureAgent is running, ScannerAgents skip
    # their inline retune-capture fallback and defer to the
    # Orchestrator instead.
    has_capture_agents = bool(analyze_devices)

    # One EventTracker shared across all ScannerAgents so two SDRs
    # sweeping the same range fold matching detections into one event.
    assigned_ranges = assign_ranges(scan_devices, ranges)
    for rec in scan_devices:
        logger.info(
            "device {} sweeps {}",
            rec.info.serial, [r.name for r in assigned_ranges[rec.info.serial]],
        )

    shared_tracker = EventTracker(
        re_observation_s=config.orchestrator.re_observation_s,
        min_freq_tolerance_hz=config.detection.min_freq_tolerance_hz,
    )
    scanner_agents: list[ScannerAgent] = [
        ScannerAgent(
            bus=bus,
            manager=manager,
            device_serial=rec.info.serial,
            ranges=assigned_ranges[rec.info.serial],
            detect_cfg=config.detection,
            orch_cfg=config.orchestrator,
            captures_dir=config.storage.captures_dir,
            capture_enabled=capture_enabled,
            disable_retune_fallback=has_capture_agents,
            storage_cfg=config.storage,
            event_tracker=shared_tracker,
        )
        for rec in scan_devices
    ]

    fingerprint_agent: FingerprintAgent | None = None
    analysis_agent: AnalysisAgent | None = None
    if capture_enabled:
        fingerprint_agent = FingerprintAgent(bus=bus, id_cfg=config.identification)
        library = Library.empty()
        if config.library.enabled:
            library = Library.load(config.library.path)
            logger.info("loaded fingerprint library: {} entry(ies) from {}",
                        len(library), config.library.path)
        candidate_tracker: CandidateTracker | None = None
        if config.library.auto_curate:
            candidate_tracker = CandidateTracker(
                candidate_path=config.library.candidate_path,
                min_observations=config.library.candidate_min_observations,
                center_bucket_hz=config.library.candidate_center_bucket_hz,
                sps_bucket_pct=config.library.candidate_sps_bucket_pct,
            )
            logger.info(
                "library auto-curation: ≥{} observations → {}",
                config.library.candidate_min_observations,
                config.library.candidate_path,
            )
        analysis_agent = AnalysisAgent(
            bus=bus,
            library=library,
            suggest_new=config.library.suggest_new,
            candidate_tracker=candidate_tracker,
        )

    capture_agents: list[CaptureAgent] = [
        CaptureAgent(
            bus=bus,
            manager=manager,
            device_serial=rec.info.serial,
            ranges=ranges,
            orch_cfg=config.orchestrator,
            captures_dir=config.storage.captures_dir,
        )
        for rec in analyze_devices
    ]
    orchestrator: Orchestrator | None = None
    if capture_agents:
        orchestrator = Orchestrator(bus=bus, orch_cfg=config.orchestrator)
        logger.info(
            "orchestrator: routing captures to {} analyze device(s)",
            len(capture_agents),
        )

    sinks = build_sinks(config.notify)
    # Apply storage-derived runtime knobs the NotifySink schema doesn't
    # carry (retention lives under storage.retain_events_days).
    for s in sinks:
        if s.name == "sqlite":
            s.retention_days = float(config.storage.retain_events_days)
    sink_tasks = [asyncio.create_task(s.run(bus), name=f"sink:{s.name}") for s in sinks]

    agents: list = list(scanner_agents)
    # Start CaptureAgents BEFORE the Orchestrator so they're already
    # listening on capture.request when the first detection fires.
    agents.extend(capture_agents)
    if orchestrator is not None:
        agents.append(orchestrator)
    if fingerprint_agent is not None:
        agents.append(fingerprint_agent)
    if analysis_agent is not None:
        agents.append(analysis_agent)
    for a in agents:
        await a.start()

    inject_task: asyncio.Task | None = None
    if inject_detection_hz is not None and scanner_agents:
        async def _inject_after_delay() -> None:
            try:
                logger.info(
                    "fake-detection injector armed: {:.4f} MHz in {:.0f}s on {}",
                    inject_detection_hz / 1e6, inject_after_s,
                    scanner_agents[0].name,
                )
                await asyncio.sleep(inject_after_s)
                await scanner_agents[0].inject_synthetic_detection(
                    center_hz=inject_detection_hz, range_name=inject_range,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("inject_synthetic_detection failed: {}", e)
        inject_task = asyncio.create_task(_inject_after_delay(), name="inject")

    stop = asyncio.Event()

    def _signal_handler():
        logger.info("shutdown signal received")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, _signal_handler)

    logger.info(
        "scanning {} ranges across {} device(s); fingerprint={} analysis={}",
        len(ranges),
        len(scanner_agents),
        fingerprint_agent is not None,
        analysis_agent is not None,
    )
    try:
        await stop.wait()
    finally:
        if inject_task is not None:
            inject_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await inject_task
        for a in agents:
            await a.stop()
        for t in sink_tasks:
            t.cancel()
        for t in sink_tasks:
            with suppress(asyncio.CancelledError, Exception):
                await t
