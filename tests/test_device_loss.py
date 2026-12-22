"""A lost SDR ends the run with a status a service manager can act on."""
from __future__ import annotations

import asyncio

import pytest
from click.testing import CliRunner

import riotduck.agents.scanner_agent as scanner_agent_mod
import riotduck.runner as runner_mod
from riotduck.agents.scanner_agent import ScannerAgent
from riotduck.bus import EventBus
from riotduck.config import (
    Config,
    DetectionConfig,
    DeviceConfig,
    IdentificationConfig,
    NotifySink,
    RangeConfig,
    StorageConfig,
)
from riotduck.scanner import Scanner
from riotduck.sdr.base import DeviceLostError
from riotduck.sdr.fake import FakeBackend
from riotduck.sdr.manager import DeviceManager

R433 = RangeConfig(name="ism_433", f_start=433.05e6, f_end=434.79e6, repeat_s=0.0)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(scanner_agent_mod, "SWEEP_RETRY_BASE_S", 0.0)
    monkeypatch.setattr(runner_mod, "FAILURE_EXIT_GRACE_S", 60.0)


@pytest.fixture
def fake_one(monkeypatch):
    """One synthetic SDR and nothing else, even on a host with real ones."""
    monkeypatch.setenv("RIOTDUCK_FAKE_DEVICES", "1")
    monkeypatch.delenv("RIOTDUCK_FAKE_PROFILE", raising=False)
    monkeypatch.setattr(
        DeviceManager, "_build_backends", staticmethod(lambda: [FakeBackend()]),
    )


def _broken_sweep(fail_times: int | None):
    """Sweep that raises `fail_times` times (None = always), then works."""
    real = Scanner.sweep
    calls = {"n": 0}

    def sweep(self, plan):
        calls["n"] += 1
        if fail_times is None or calls["n"] <= fail_times:
            raise RuntimeError("setSampleRate failed")
        return real(self, plan)

    return sweep, calls


def _agent(tmp_path) -> ScannerAgent:
    mgr = DeviceManager()
    mgr.discover()
    return ScannerAgent(
        bus=EventBus(), manager=mgr, device_serial="fake-0001", ranges=[R433],
        detect_cfg=DetectionConfig(), capture_enabled=False,
        storage_cfg=StorageConfig(
            baselines_dir=str(tmp_path / "b"), baseline_persist=False,
        ),
    )


@pytest.mark.asyncio
async def test_persistent_sweep_failure_raises_device_lost(
    fake_one, monkeypatch, tmp_path, caplog,
):
    sweep, calls = _broken_sweep(None)
    monkeypatch.setattr(Scanner, "sweep", sweep)
    agent = _agent(tmp_path)
    with pytest.raises(DeviceLostError, match="5 consecutive"):
        await asyncio.wait_for(agent.run(), timeout=10)
    assert calls["n"] == scanner_agent_mod.MAX_CONSECUTIVE_SWEEP_FAILURES
    # The device is released so a later open can succeed.
    assert agent.manager.list()[0].held_by is None


@pytest.mark.asyncio
async def test_transient_failures_reset_after_a_good_sweep(
    fake_one, monkeypatch, tmp_path,
):
    sweep, calls = _broken_sweep(scanner_agent_mod.MAX_CONSECUTIVE_SWEEP_FAILURES - 1)
    monkeypatch.setattr(Scanner, "sweep", sweep)
    agent = _agent(tmp_path)
    task = asyncio.create_task(agent.run())
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if calls["n"] > scanner_agent_mod.MAX_CONSECUTIVE_SWEEP_FAILURES + 3:
                break
        assert not task.done(), "agent gave up after only transient failures"
    finally:
        agent._stop.set()
        await asyncio.wait_for(task, timeout=10)


def _config(tmp_path, devices=()) -> Config:
    return Config(
        devices=list(devices),
        ranges=[R433],
        identification=IdentificationConfig.model_validate(
            {"rtl_433": {"enabled": False}, "urh": {"enabled": False}}
        ),
        notify=[NotifySink(sink="jsonl", path=str(tmp_path / "e.jsonl"))],
        storage=StorageConfig(
            baselines_dir=str(tmp_path / "b"), baseline_persist=False,
        ),
    )


@pytest.mark.asyncio
async def test_run_scan_exits_when_a_scanner_dies(fake_one, monkeypatch, tmp_path):
    sweep, _ = _broken_sweep(None)
    monkeypatch.setattr(Scanner, "sweep", sweep)
    rc = await asyncio.wait_for(runner_mod.run_scan(_config(tmp_path)), timeout=20)
    assert rc == runner_mod.EXIT_SCANNER_FAILED


@pytest.mark.asyncio
async def test_run_scan_exits_when_no_device_found(monkeypatch, tmp_path):
    monkeypatch.setattr(DeviceManager, "discover", lambda self: [])
    rc = await runner_mod.run_scan(_config(tmp_path))
    assert rc == runner_mod.EXIT_NO_DEVICES


@pytest.mark.asyncio
async def test_run_scan_exits_when_missing_device_returns(
    fake_one, monkeypatch, tmp_path,
):
    monkeypatch.setattr(runner_mod, "DEVICE_WATCH_INTERVAL_S", 0.05)
    monkeypatch.setattr(
        DeviceManager, "probe_serials", lambda self: {"fake-0001", "spare"},
    )
    cfg = _config(tmp_path, devices=[DeviceConfig(serial="spare")])
    rc = await asyncio.wait_for(runner_mod.run_scan(cfg), timeout=20)
    assert rc == runner_mod.EXIT_DEVICE_RETURNED


def test_probe_serials_does_not_change_records(fake_one):
    mgr = DeviceManager()
    mgr.discover()
    rec = mgr.list()[0]
    rec.held_by = "scanner[fake-0001]"
    assert mgr.probe_serials() == {"fake-0001"}
    assert mgr.list()[0] is rec and rec.held_by == "scanner[fake-0001]"


def test_scan_command_passes_status_to_the_shell(monkeypatch, tmp_path):
    from riotduck import cli

    async def fake_run_scan(cfg, **kw):
        return runner_mod.EXIT_SCANNER_FAILED

    monkeypatch.setattr(cli, "run_scan", fake_run_scan)
    cfg = tmp_path / "c.yaml"
    cfg.write_text("ranges:\n  - use: ism_433\n")
    result = CliRunner().invoke(cli.main, ["--config", str(cfg), "scan"])
    assert result.exit_code == runner_mod.EXIT_SCANNER_FAILED


@pytest.mark.asyncio
async def test_empty_sweeps_count_as_failures(fake_one, monkeypatch, tmp_path):
    # A reset dongle can return zero-length reads instead of raising;
    # Scanner.sweep then hands back an empty frame.
    import numpy as np

    from riotduck.events import SweepFrame

    calls = {"n": 0}

    def empty_sweep(self, plan):
        calls["n"] += 1
        return SweepFrame(
            range_name=plan.range_cfg.name, device_serial="fake-0001",
            freqs_hz=np.empty(0), power_dbfs=np.empty(0),
            bin_hz=plan.range_cfg.bin_hz,
        )

    monkeypatch.setattr(Scanner, "sweep", empty_sweep)
    agent = _agent(tmp_path)
    with pytest.raises(DeviceLostError, match="no samples"):
        await asyncio.wait_for(agent.run(), timeout=10)
    assert calls["n"] == scanner_agent_mod.MAX_CONSECUTIVE_SWEEP_FAILURES
