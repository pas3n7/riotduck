"""Per-device range pinning: config validation and runner assignment."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from riotduck.config import Config, DeviceConfig, RangeConfig
from riotduck.runner import assign_ranges
from riotduck.sdr.base import DeviceInfo
from riotduck.sdr.manager import DeviceRecord

R433 = RangeConfig(name="ism_433", f_start=433.05e6, f_end=434.79e6)
R915 = RangeConfig(name="ism_902_928", f_start=902e6, f_end=928e6)


def _rec(serial: str, ranges: list[str] | None = None) -> DeviceRecord:
    info = DeviceInfo(serial=serial, type="rtlsdr", label=serial, driver="test")
    return DeviceRecord(info=info, ranges=ranges)


def _names(assigned):
    return {serial: [r.name for r in rs] for serial, rs in assigned.items()}


def test_default_every_device_sweeps_every_range():
    out = assign_ranges([_rec("a"), _rec("b")], [R433, R915])
    assert _names(out) == {"a": ["ism_433", "ism_902_928"],
                           "b": ["ism_433", "ism_902_928"]}


def test_pinned_devices_split_the_ranges():
    out = assign_ranges(
        [_rec("a", ["ism_433"]), _rec("b", ["ism_902_928"])], [R433, R915],
    )
    assert _names(out) == {"a": ["ism_433"], "b": ["ism_902_928"]}


def test_range_of_missing_device_falls_back_to_present_devices():
    # Device "b" (pinned to 902-928) is not plugged in: its range must
    # still be swept by whatever is present.
    out = assign_ranges([_rec("a", ["ism_433"])], [R433, R915])
    assert _names(out) == {"a": ["ism_433", "ism_902_928"]}


def test_unpinned_device_covers_ranges_without_fallback():
    out = assign_ranges([_rec("a", ["ism_433"]), _rec("b")], [R433, R915])
    assert _names(out) == {"a": ["ism_433"], "b": ["ism_433", "ism_902_928"]}


def test_no_devices_returns_empty_mapping():
    assert assign_ranges([], [R433, R915]) == {}


def test_config_rejects_unknown_range_name():
    with pytest.raises(ValidationError, match="unknown range"):
        Config(devices=[DeviceConfig(serial="a", ranges=["ism_2400"])],
               ranges=[R433, R915])


def test_config_rejects_empty_range_list():
    with pytest.raises(ValidationError, match="must not be empty"):
        DeviceConfig(serial="a", ranges=[])


def test_config_accepts_known_range_names():
    cfg = Config(devices=[DeviceConfig(serial="a", ranges=["ism_902_928"])],
                 ranges=[R433, R915])
    assert cfg.devices[0].ranges == ["ism_902_928"]


def test_manager_copies_ranges_from_device_config():
    from riotduck.sdr.manager import DeviceManager

    mgr = DeviceManager()
    mgr._records = {"a": _rec("a")}
    mgr.apply_device_configs([DeviceConfig(serial="a", ranges=["ism_433"])])
    assert mgr.list()[0].ranges == ["ism_433"]


def test_load_config_resolves_use_refs_before_checking_device_ranges(tmp_path):
    from riotduck.config import load_config

    p = tmp_path / "c.yaml"
    p.write_text(
        "devices:\n"
        "  - {serial: a, ranges: [ism_433]}\n"
        "  - {serial: b, ranges: [ism_902_928]}\n"
        "ranges:\n"
        "  - use: ism_433\n"
        "  - use: ism_902_928\n"
    )
    cfg = load_config(p)
    assert [d.ranges for d in cfg.devices] == [["ism_433"], ["ism_902_928"]]

    p.write_text(
        "devices:\n"
        "  - {serial: a, ranges: [ism_2400]}\n"
        "ranges:\n"
        "  - use: ism_433\n"
    )
    with pytest.raises(ValidationError, match="unknown range"):
        load_config(p)
