"""A device with role "ignore" is discovered but never opened."""
from __future__ import annotations

import asyncio

import pytest

import riotduck.runner as runner_mod
from riotduck.config import (
    Config,
    DeviceConfig,
    IdentificationConfig,
    NotifySink,
    RangeConfig,
    StorageConfig,
)
from riotduck.sdr.base import DeviceInfo
from riotduck.sdr.fake import FakeBackend
from riotduck.sdr.manager import DeviceManager, DeviceRecord

R433 = RangeConfig(name="ism_433", f_start=433.05e6, f_end=434.79e6)


def _rec(serial: str, role: str) -> DeviceRecord:
    return DeviceRecord(
        info=DeviceInfo(serial=serial, type="rtlsdr", label=serial), role=role,
    )


def test_config_accepts_role_ignore():
    assert DeviceConfig(serial="a", role="ignore").role == "ignore"


def test_usable_devices_drops_ignored():
    recs = [_rec("a", "ignore"), _rec("b", "auto"), _rec("c", "scan")]
    assert [r.info.serial for r in runner_mod.usable_devices(recs)] == ["b", "c"]


@pytest.fixture
def fake_two(monkeypatch):
    monkeypatch.setenv("RIOTDUCK_FAKE_DEVICES", "2")
    monkeypatch.delenv("RIOTDUCK_FAKE_PROFILE", raising=False)
    monkeypatch.setattr(
        DeviceManager, "_build_backends", staticmethod(lambda: [FakeBackend()]),
    )


def _config(tmp_path, devices) -> Config:
    return Config(
        devices=devices,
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
async def test_run_scan_never_opens_an_ignored_device(fake_two, monkeypatch, tmp_path):
    opened: list[str] = []
    real_open = FakeBackend.open

    def spy_open(self, serial):
        opened.append(serial)
        return real_open(self, serial)

    monkeypatch.setattr(FakeBackend, "open", spy_open)
    cfg = _config(tmp_path, [DeviceConfig(serial="fake-0002", role="ignore")])
    task = asyncio.create_task(runner_mod.run_scan(cfg))
    try:
        for _ in range(100):
            await asyncio.sleep(0.02)
            if opened:
                break
        await asyncio.sleep(0.1)
        assert opened == ["fake-0001"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_run_scan_stops_when_every_device_is_ignored(fake_two, tmp_path):
    cfg = _config(tmp_path, [DeviceConfig(serial="fake-0001", role="ignore"),
                             DeviceConfig(serial="fake-0002", role="ignore")])
    await asyncio.wait_for(runner_mod.run_scan(cfg), timeout=10)
