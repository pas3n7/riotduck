"""Tests for the URH file-mode demod wrapper + FingerprintAgent fallthrough.

The wrapper subprocess-invokes URH's bundled Python, so we mock the
subprocess for unit tests and add one slow end-to-end test that
exercises the real URH if it's reachable.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from riotduck.agents.fingerprint_agent import FingerprintAgent
from riotduck.bus import EventBus
from riotduck.config import IdentificationConfig, IdToolConfig
from riotduck.events import CaptureResult, Identification, Topics
from riotduck.fingerprint.rtl_433 import Rtl433Result
from riotduck.fingerprint.urh import (
    UrhHit,
    UrhMessage,
    _find_urh_python,
    run_on_file,
)


# ---------- _find_urh_python ----------

def test_find_urh_python_missing(monkeypatch):
    monkeypatch.setattr("riotduck.fingerprint.urh.shutil.which", lambda _: None)
    assert _find_urh_python() is None


def test_find_urh_python_extracts_shebang(tmp_path: Path, monkeypatch):
    """Confirm the function reads the shebang to find URH's interpreter."""
    fake_interp = tmp_path / "fake_python"
    fake_interp.write_text("#!/bin/sh\necho fake\n")
    fake_interp.chmod(0o755)

    fake_urh = tmp_path / "fake_urh_cli"
    fake_urh.write_text(f"#!{fake_interp}\nprint('hi')\n")
    fake_urh.chmod(0o755)

    monkeypatch.setattr(
        "riotduck.fingerprint.urh.shutil.which", lambda _: str(fake_urh)
    )
    got = _find_urh_python()
    assert got == fake_interp


def test_find_urh_python_missing_interp(tmp_path: Path, monkeypatch):
    """Stale Homebrew leftover — shebang points to a nonexistent Python."""
    fake_urh = tmp_path / "stale_urh_cli"
    fake_urh.write_text("#!/usr/local/opt/python/bin/python3.7\n")
    fake_urh.chmod(0o755)
    monkeypatch.setattr(
        "riotduck.fingerprint.urh.shutil.which", lambda _: str(fake_urh)
    )
    assert _find_urh_python() is None


# ---------- run_on_file unit (mocked subprocess) ----------

def test_run_on_file_returns_empty_when_urh_unreachable(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("riotduck.fingerprint.urh._find_urh_python", lambda _=None: None)
    hits = run_on_file(tmp_path / "x.cf32", 1e6)
    assert hits == []


def test_run_on_file_parses_runner_json(monkeypatch, tmp_path: Path):
    """Build the runner's expected JSON, mock subprocess, assert parse."""
    fake_python = tmp_path / "python"
    fake_python.write_text("")
    monkeypatch.setattr(
        "riotduck.fingerprint.urh._find_urh_python", lambda _=None: fake_python
    )
    payload = {
        "ok": True, "modulation": "ASK", "samples_per_symbol": 500,
        "center": 0.18, "noise_threshold": 0.0, "tolerance": 1,
        "messages": [
            {"bits": "10101010", "hex": "aa", "len": 8},
            {"bits": "11110000", "hex": "f0", "len": 8},
        ],
    }
    class FakeProc:
        stdout = json.dumps(payload)
        stderr = ""
    monkeypatch.setattr(
        "riotduck.fingerprint.urh.subprocess.run", lambda *a, **k: FakeProc()
    )
    hits = run_on_file(tmp_path / "x.cf32", 1e6)
    assert len(hits) == 1
    h = hits[0]
    assert h.modulation == "ASK"
    assert h.samples_per_symbol == 500
    assert len(h.messages) == 2
    assert h.messages[0].hex == "aa"
    assert h.confidence > 0
    assert "2 message" in h.notes


def test_run_on_file_handles_runner_error(monkeypatch, tmp_path: Path):
    fake_python = tmp_path / "python"
    fake_python.write_text("")
    monkeypatch.setattr(
        "riotduck.fingerprint.urh._find_urh_python", lambda _=None: fake_python
    )
    class FakeProc:
        stdout = json.dumps({"ok": False, "error": "ImportError: ..."})
        stderr = ""
    monkeypatch.setattr(
        "riotduck.fingerprint.urh.subprocess.run", lambda *a, **k: FakeProc()
    )
    assert run_on_file(tmp_path / "x.cf32", 1e6) == []


def test_run_on_file_handles_subprocess_timeout(monkeypatch, tmp_path: Path):
    import subprocess as sp
    fake_python = tmp_path / "python"
    fake_python.write_text("")
    monkeypatch.setattr(
        "riotduck.fingerprint.urh._find_urh_python", lambda _=None: fake_python
    )
    def raises(*a, **k):
        raise sp.TimeoutExpired(cmd=a[0], timeout=1.0)
    monkeypatch.setattr("riotduck.fingerprint.urh.subprocess.run", raises)
    assert run_on_file(tmp_path / "x.cf32", 1e6) == []


# ---------- FingerprintAgent fallthrough behavior ----------

@pytest.mark.asyncio
async def test_agent_runs_urh_when_rtl_433_misses(tmp_path: Path):
    """rtl_433 returns no hits → URH is invoked. Two Identifications
    arrive on the bus: a "no rtl_433 match" and the URH demod."""
    bus = EventBus()
    id_cfg = IdentificationConfig(
        rtl_433=IdToolConfig(enabled=True),
        urh=IdToolConfig(enabled=True),
    )
    agent = FingerprintAgent(bus=bus, id_cfg=id_cfg)

    received: list = []
    async def collect():
        async with bus.subscribe(Topics.IDENTIFICATION) as sub:
            while True:
                _, p = await sub.queue.get()
                received.append(p)

    collector = asyncio.create_task(collect())
    agent_task = asyncio.create_task(agent.run())
    try:
        await asyncio.sleep(0)
        cap = CaptureResult(
            detection_id="abc", path=str(tmp_path / "x.cf32"),
            samp_rate=1e6, center_hz=433.92e6, duration_s=0.1,
        )

        urh_hit = UrhHit(
            modulation="ASK", samples_per_symbol=500,
            center=0.18, noise_threshold=0.0,
            messages=[UrhMessage(bits="1010", hex="0a", bit_count=4)],
            confidence=0.5, notes="1 message(s)",
        )

        with patch("riotduck.agents.fingerprint_agent.run_on_file",
                   return_value=Rtl433Result(returncode=0, hits=[])), \
             patch("riotduck.agents.fingerprint_agent.urh_run_on_file",
                   return_value=[urh_hit]):
            await bus.publish(Topics.CAPTURE_RESULT, cap)
            await asyncio.sleep(0.05)
    finally:
        agent_task.cancel()
        collector.cancel()
        for t in (agent_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    # Expect: rtl_433 no-match Ident + URH Ident.
    by_source = {i.source: i for i in received if isinstance(i, Identification)}
    assert "rtl_433" in by_source and by_source["rtl_433"].device_class is None
    assert "urh" in by_source
    assert by_source["urh"].decoded["modulation"] == "ASK"
    assert by_source["urh"].decoded["n_messages"] == 1


@pytest.mark.asyncio
async def test_agent_skips_urh_when_rtl_433_hits(tmp_path: Path):
    """rtl_433 returned a named hit → URH must NOT be invoked."""
    from riotduck.fingerprint.rtl_433 import Rtl433Hit
    bus = EventBus()
    id_cfg = IdentificationConfig(
        rtl_433=IdToolConfig(enabled=True),
        urh=IdToolConfig(enabled=True),
    )
    agent = FingerprintAgent(bus=bus, id_cfg=id_cfg)

    received: list = []
    async def collect():
        async with bus.subscribe(Topics.IDENTIFICATION) as sub:
            while True:
                _, p = await sub.queue.get()
                received.append(p)

    collector = asyncio.create_task(collect())
    agent_task = asyncio.create_task(agent.run())
    urh_called = [False]
    def fake_urh(*a, **k):
        urh_called[0] = True
        return []
    try:
        await asyncio.sleep(0)
        cap = CaptureResult(
            detection_id="z1", path=str(tmp_path / "x.cf32"),
            samp_rate=1e6, center_hz=433.92e6, duration_s=0.1,
        )
        with patch("riotduck.agents.fingerprint_agent.run_on_file",
                   return_value=Rtl433Result(
                       returncode=0,
                       hits=[Rtl433Hit(model="Acurite-Tower", decoded={"id": 7})],
                   )), \
             patch("riotduck.agents.fingerprint_agent.urh_run_on_file",
                   side_effect=fake_urh):
            await bus.publish(Topics.CAPTURE_RESULT, cap)
            await asyncio.sleep(0.05)
    finally:
        agent_task.cancel()
        collector.cancel()
        for t in (agent_task, collector):
            try:
                await t
            except asyncio.CancelledError:
                pass

    assert urh_called[0] is False
    sources = [i.source for i in received if isinstance(i, Identification)]
    assert sources.count("urh") == 0
    assert sources.count("rtl_433") == 1


# ---------- end-to-end against the real URH (skipped if unreachable) ----------

@pytest.mark.skipif(
    _find_urh_python() is None,
    reason="URH not reachable on this host; integration test skipped",
)
def test_real_urh_decodes_synthesized_ook(tmp_path: Path):
    """If URH is installed and reachable, synthesize a clean OOK
    burst and confirm URH demodulates at least one message."""
    sr = 1_000_000
    sym_rate = 2000
    n_sym = 64
    sps = sr // sym_rate
    t = np.arange(n_sym * sps) / sr
    rng = np.random.default_rng(0)
    bits = rng.integers(0, 2, n_sym)
    mask = np.repeat(bits, sps).astype(np.float32)
    iq = (0.5 * mask * np.exp(2j * np.pi * 80e3 * t)).astype(np.complex64)
    quiet = (rng.standard_normal(sr // 10) + 1j * rng.standard_normal(sr // 10)) * 1e-3
    iq = np.concatenate([quiet.astype(np.complex64), iq, quiet.astype(np.complex64)])

    path = tmp_path / "ook.cf32"
    iq.tofile(str(path))

    hits = run_on_file(path, sr)
    assert hits, "URH produced no hits on a clean OOK burst"
    h = hits[0]
    assert h.modulation in ("ASK", "FSK")     # URH labels OOK as ASK
    assert h.samples_per_symbol is not None
    # Allow URH some slop on sps — it picked 500 in our manual run, but
    # different URH versions might choose 250 / 1000. Accept anything
    # within a factor of 4 of the truth.
    truth_sps = sr // sym_rate
    assert truth_sps / 4 <= h.samples_per_symbol <= truth_sps * 4
    assert len(h.messages) >= 1
