"""Tests for the SQLite event-store sink + `riotduck events` CLI."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from riotduck.bus import EventBus
from riotduck.cli import main
from riotduck.config import NotifySink
from riotduck.events import (
    AnalysisReport,
    Detection,
    Identification,
    Topics,
)
from riotduck.notify.sqlite import (
    SqliteSink,
    open_db,
    sweep_retention,
)


def _wide_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200"})


def _det(**kw) -> Detection:
    base = dict(
        type="appearance", range_name="t", device_serial="dev",
        center_hz=433.92e6, bw_hz=8000.0, power_dbfs=-40.0,
        snr_db=25.0, bins=[100], first_seen_ts=time.time(),
        last_seen_ts=time.time(),
    )
    base.update(kw)
    return Detection.new(**base)


# ---------- schema + helpers ----------

def test_open_db_creates_tables(tmp_path: Path):
    db = tmp_path / "events.db"
    conn = open_db(db)
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {"detections", "identifications", "analysis_reports"} <= tables
        # WAL mode + user_version applied.
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        conn.close()


def test_open_db_is_idempotent(tmp_path: Path):
    db = tmp_path / "events.db"
    c1 = open_db(db); c1.close()
    c2 = open_db(db); c2.close()    # would error if CREATE TABLE missed IF NOT EXISTS


def test_sweep_retention_deletes_old_rows(tmp_path: Path):
    conn = open_db(tmp_path / "events.db")
    try:
        old_ts = time.time() - 100 * 86400
        new_ts = time.time()
        for ts in (old_ts, new_ts):
            d = _det()
            d.ts = ts
            d.first_seen_ts = ts
            d.last_seen_ts = ts
            from riotduck.notify.sqlite import _insert_detection
            _insert_detection(conn, d)
        counts = sweep_retention(conn, days=30)
        assert counts["detections"] == 1
        remaining = list(conn.execute("SELECT ts FROM detections"))
        assert len(remaining) == 1
        assert abs(remaining[0][0] - new_ts) < 1.0
    finally:
        conn.close()


def test_sweep_retention_disabled_when_days_zero(tmp_path: Path):
    conn = open_db(tmp_path / "events.db")
    try:
        # Even with old rows, days=0 → no-op.
        from riotduck.notify.sqlite import _insert_detection
        d = _det()
        d.ts = time.time() - 1e9
        _insert_detection(conn, d)
        assert sweep_retention(conn, days=0) == {}
        assert conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0] == 1
    finally:
        conn.close()


# ---------- sink behavior ----------

@pytest.mark.asyncio
async def test_sink_persists_detection(tmp_path: Path):
    db = tmp_path / "events.db"
    sink = SqliteSink(NotifySink(sink="sqlite", path=str(db)))
    bus = EventBus()
    task = asyncio.create_task(sink.run(bus))
    try:
        await asyncio.sleep(0)
        det = _det()
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    conn = sqlite3.connect(str(db))
    rows = list(conn.execute("SELECT * FROM detections"))
    conn.close()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_sink_persists_identification_and_analysis(tmp_path: Path):
    db = tmp_path / "events.db"
    sink = SqliteSink(NotifySink(sink="sqlite", path=str(db)))
    bus = EventBus()
    task = asyncio.create_task(sink.run(bus))
    try:
        await asyncio.sleep(0)
        det = _det()
        ident = Identification(
            detection_id=det.id, source="rtl_433",
            device_class="Acurite-Tower",
            decoded={"id": 7, "temp_C": 22.4},
            confidence=0.9,
        )
        ar = AnalysisReport(
            detection_id=det.id, modulation="OOK",
            symbol_rate_hz=2000.0, bw_3db_hz=8000.0,
            bw_6db_hz=10000.0, bw_20db_hz=15000.0,
            notes="test",
        )
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await bus.publish(Topics.IDENTIFICATION, ident)
        await bus.publish(Topics.ANALYSIS_REPORT, ar)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    dets = list(conn.execute("SELECT * FROM detections"))
    ids = list(conn.execute("SELECT * FROM identifications"))
    ars = list(conn.execute("SELECT * FROM analysis_reports"))
    conn.close()
    assert len(dets) == 1
    assert len(ids) == 1 and ids[0]["device_class"] == "Acurite-Tower"
    assert "temp_C" in ids[0]["decoded_json"]
    assert len(ars) == 1 and ars[0]["modulation"] == "OOK"


@pytest.mark.asyncio
async def test_sink_dedupes_detection_id(tmp_path: Path):
    """Re-publishing the same Detection row (e.g., disappearance after
    appearance with same id) should upsert, not duplicate."""
    db = tmp_path / "events.db"
    sink = SqliteSink(NotifySink(sink="sqlite", path=str(db)))
    bus = EventBus()
    task = asyncio.create_task(sink.run(bus))
    try:
        await asyncio.sleep(0)
        det = _det()
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.02)
        det2 = _det()
        det2.id = det.id      # same id, e.g., disappearance later
        det2.type = "disappearance"
        await bus.publish(Topics.DETECTION_DISAPPEARANCE, det2)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    conn = sqlite3.connect(str(db))
    rows = list(conn.execute("SELECT type FROM detections"))
    conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "disappearance"


# ---------- CLI: events list / show ----------

def _seed_db(path: Path, n_detections: int = 3) -> list[str]:
    """Populate a fresh DB with N detections + identifications/analysis."""
    from riotduck.notify.sqlite import (
        _insert_analysis_report,
        _insert_detection,
        _insert_identification,
    )
    conn = open_db(path)
    ids: list[str] = []
    try:
        for i in range(n_detections):
            d = _det()
            d.ts = time.time() - i * 60
            d.snr_db = 20.0 + i * 5
            d.range_name = "ism_433" if i % 2 == 0 else "ism_902_928"
            _insert_detection(conn, d)
            ids.append(d.id)
            _insert_identification(conn, Identification(
                detection_id=d.id, source="rtl_433",
                device_class="ACME-Sensor" if i == 0 else None,
                decoded={"x": i}, confidence=0.9 if i == 0 else 0.0,
            ))
            _insert_analysis_report(conn, AnalysisReport(
                detection_id=d.id, modulation="OOK",
                symbol_rate_hz=2000.0, bw_3db_hz=8000.0,
                bw_6db_hz=10000.0, bw_20db_hz=15000.0,
            ))
    finally:
        conn.close()
    return ids


def test_events_list_missing_db(tmp_path: Path):
    r = _wide_runner().invoke(main, [
        "events", "list", "--db", str(tmp_path / "nope.db"),
    ])
    assert r.exit_code == 1
    assert "not found" in r.output


def test_events_list_renders(tmp_path: Path):
    db = tmp_path / "events.db"
    _seed_db(db, n_detections=3)
    r = _wide_runner().invoke(main, ["events", "list", "--db", str(db)])
    assert r.exit_code == 0, r.output
    assert "ism_433" in r.output
    assert "ACME-Sensor" in r.output     # the one with a real ID


def test_events_list_filters_by_range_and_snr(tmp_path: Path):
    db = tmp_path / "events.db"
    _seed_db(db, n_detections=4)
    r = _wide_runner().invoke(main, [
        "events", "list", "--db", str(db), "--range", "ism_433",
    ])
    assert r.exit_code == 0
    assert "ism_902_928" not in r.output
    # SNR filter: detections were 20, 25, 30, 35 dB.
    r2 = _wide_runner().invoke(main, [
        "events", "list", "--db", str(db), "--min-snr", "28",
    ])
    assert r2.exit_code == 0
    # Should keep only the 30 and 35 dB ones (2 rows).
    assert "detections (2)" in r2.output


def test_events_show_by_prefix(tmp_path: Path):
    db = tmp_path / "events.db"
    ids = _seed_db(db, n_detections=2)
    r = _wide_runner().invoke(main, [
        "events", "show", ids[0][:8], "--db", str(db),
    ])
    assert r.exit_code == 0, r.output
    assert ids[0] in r.output
    assert "identifications" in r.output
    assert "analysis reports" in r.output


def test_events_show_missing(tmp_path: Path):
    db = tmp_path / "events.db"
    _seed_db(db, n_detections=1)
    r = _wide_runner().invoke(main, [
        "events", "show", "ffffffff", "--db", str(db),
    ])
    assert r.exit_code == 1
    assert "no detection matching" in r.output


def test_events_show_renders_urh_messages(tmp_path: Path):
    """A URH identification with messages should render a hex/bits table
    instead of dumping the raw JSON."""
    from riotduck.notify.sqlite import (
        _insert_detection,
        _insert_identification,
    )
    db = tmp_path / "events.db"
    conn = open_db(db)
    try:
        d = _det()
        _insert_detection(conn, d)
        urh_decoded = {
            "modulation": "ASK",
            "samples_per_symbol": 500,
            "center": 0.18,
            "noise_threshold": 0.0,
            "n_messages": 2,
            "messages": [
                {"bits": "10101010" * 4, "hex": "aa" * 4, "len": 32},
                {"bits": "11110000" * 4, "hex": "f0" * 4, "len": 32},
            ],
            "notes": "2 message(s)",
        }
        _insert_identification(conn, Identification(
            detection_id=d.id, source="urh",
            device_class=None, decoded=urh_decoded, confidence=0.5,
        ))
    finally:
        conn.close()

    r = _wide_runner().invoke(main,
        ["events", "show", d.id[:8], "--db", str(db)])
    assert r.exit_code == 0, r.output
    # Header line.
    assert "mod=ASK" in r.output and "sps=500" in r.output
    # Both hex previews appear.
    assert "aa" in r.output and "f0" in r.output
    # The raw JSON blob is NOT dumped verbatim — the default k=v
    # fallback would emit `messages=[{...}]` literally.
    assert "messages=[{" not in r.output
