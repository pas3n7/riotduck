"""SoapySDR backends must cope with Python bindings that differ from
the ones the code was written against. With python3-soapysdr 0.8.1
(Debian 13), Device.enumerate() returns SoapySDRKwargs entries without
.get(), and Device() rejects a plain dict with "make() no match".

Hardware not required: SoapySDR is monkey-patched.
"""
from __future__ import annotations

import importlib
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("SoapySDR")


class _KwargsNoGet:
    """Mimics SoapySDRKwargs: dict()-convertible, but has no .get()."""

    def __init__(self, d: dict[str, str]) -> None:
        self._d = d

    def keys(self):
        return self._d.keys()

    def items(self):
        return self._d.items()

    def __getitem__(self, k):
        return self._d[k]

    def __contains__(self, k):
        return k in self._d


@pytest.mark.parametrize(
    ("module", "backend", "driver"),
    [
        ("riotduck.sdr.rtlsdr", "SoapyRTLBackend", "rtlsdr"),
        ("riotduck.sdr.hackrf", "HackRFBackend", "hackrf"),
    ],
)
def test_discover_handles_kwargs_without_get(module, backend, driver):
    mod = importlib.import_module(module)
    entry = _KwargsNoGet({
        "driver": driver,
        "label": f"{driver} :: 0000000000000001",
        "serial": "0000000000000001",
    })
    with patch.object(mod.SoapySDR.Device, "enumerate", return_value=[entry]):
        infos = getattr(mod, backend)().discover()
    assert len(infos) == 1
    assert infos[0].serial == "0000000000000001"
    assert infos[0].label == f"{driver} :: 0000000000000001"
    assert infos[0].extra["soapy_args"]["driver"] == driver


@pytest.mark.parametrize(
    ("module", "backend", "driver"),
    [
        ("riotduck.sdr.rtlsdr", "SoapyRTLBackend", "rtlsdr"),
        ("riotduck.sdr.hackrf", "HackRFBackend", "hackrf"),
    ],
)
def test_open_passes_soapysdr_kwargs(module, backend, driver):
    mod = importlib.import_module(module)
    seen = []

    def _fake_device(args):
        seen.append(args)
        return MagicMock()

    with patch.object(mod.SoapySDR, "Device", side_effect=_fake_device):
        getattr(mod, backend)().open("0000000000000001")
    assert len(seen) == 1
    assert isinstance(seen[0], mod.SoapySDR.SoapySDRKwargs)
    assert dict(seen[0]) == {"driver": driver, "serial": "0000000000000001"}
