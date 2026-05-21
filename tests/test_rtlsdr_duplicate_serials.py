"""RTL-SDR dongles ship with serial "00000001" by default; two
unflashed sticks collide. These tests verify the pyrtlsdr backend
disambiguates them with a #<idx> suffix and routes open() to the
right physical device.

Hardware not required: the pyrtlsdr module is monkey-patched.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

# Skip the whole module when pyrtlsdr isn't installed — the import
# path inside the backend is conditional.
pytest.importorskip("rtlsdr")


def _patch_pyrtl(serials: list[str], opened_indices: list[int]):
    """Build a context manager that fakes pyrtlsdr's class methods.

    `opened_indices` records every `device_index=` passed to RtlSdr().
    """
    fake_rtlsdr = MagicMock()
    fake_rtlsdr.get_device_serial_addresses = MagicMock(return_value=serials)

    def _ctor(**kwargs):
        idx = kwargs.get("device_index")
        if idx is not None:
            opened_indices.append(idx)
        return MagicMock()

    fake_rtlsdr.side_effect = _ctor
    # serial -> first matching index lookup; this is the function the
    # OLD code path leaned on and that mis-routes when serials collide.
    def _lookup(s):
        try:
            return serials.index(s)
        except ValueError:
            return -1
    fake_rtlsdr.get_device_index_by_serial = MagicMock(side_effect=_lookup)
    return patch("riotduck.sdr.rtlsdr.RtlSdr", fake_rtlsdr)


def test_discover_disambiguates_duplicate_serials():
    from riotduck.sdr.rtlsdr import PyRTLBackend
    opened: list[int] = []
    with _patch_pyrtl(["00000001", "00000001"], opened):
        infos = PyRTLBackend().discover()
    assert len(infos) == 2
    serials = sorted(i.serial for i in infos)
    assert serials == ["00000001#0", "00000001#1"]
    # Both rows carry the raw_serial + index metadata for downstream use.
    for info in infos:
        assert info.extra["raw_serial"] == "00000001"
        assert info.extra["index"] in (0, 1)


def test_discover_keeps_unique_serial_bare():
    from riotduck.sdr.rtlsdr import PyRTLBackend
    opened: list[int] = []
    with _patch_pyrtl(["abcd1234"], opened):
        infos = PyRTLBackend().discover()
    assert len(infos) == 1
    assert infos[0].serial == "abcd1234"     # NOT abcd1234#0


def test_open_routes_indexed_serial_to_correct_device():
    """The crux of the fix: opening serial '00000001#1' must call
    RtlSdr(device_index=1), not device_index=0."""
    from riotduck.sdr.rtlsdr import PyRTLBackend
    opened: list[int] = []
    with _patch_pyrtl(["00000001", "00000001"], opened):
        PyRTLBackend().open("00000001#1")
    assert opened == [1]


def test_open_serial_only_falls_through_to_lookup():
    """Bare serial (no #idx) falls back to the legacy lookup path,
    which is correct when serials are unique."""
    from riotduck.sdr.rtlsdr import PyRTLBackend
    opened: list[int] = []
    with _patch_pyrtl(["abcd1234"], opened):
        PyRTLBackend().open("abcd1234")
    assert opened == [0]


def test_discover_indexes_align_with_backend_enumeration():
    """The disambiguated serial's #<idx> must equal the pyrtlsdr
    enumeration position — otherwise open() routes to the wrong
    physical device."""
    from riotduck.sdr.rtlsdr import PyRTLBackend
    opened: list[int] = []
    with _patch_pyrtl(["dup", "dup", "dup"], opened):
        infos = PyRTLBackend().discover()
        # Open each by its disambiguated serial; the recorded indices
        # should be 0, 1, 2 in order.
        for info in infos:
            PyRTLBackend().open(info.serial)
    assert opened == [0, 1, 2]
