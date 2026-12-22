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
    SCHEMA_VERSION,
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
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
async def test_sink_keeps_appearance_when_event_disappears(tmp_path: Path):
    """An event's disappearance shares the appearance's id; both rows
    must survive, and the appearance keeps its power, SNR and capture."""
    db = tmp_path / "events.db"
    sink = SqliteSink(NotifySink(sink="sqlite", path=str(db)))
    bus = EventBus()
    task = asyncio.create_task(sink.run(bus))
    try:
        await asyncio.sleep(0)
        det = _det(power_dbfs=-40.0, snr_db=25.0)
        det.iq_path = "captures/x.cf32"
        await bus.publish(Topics.DETECTION_APPEARANCE, det)
        await asyncio.sleep(0.02)
        det2 = _det(power_dbfs=-79.0, snr_db=0.5)
        det2.id = det.id      # the tracker reuses the event id
        det2.type = "disappearance"
        det2.ts = det.ts + 30
        await bus.publish(Topics.DETECTION_DISAPPEARANCE, det2)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    conn = sqlite3.connect(str(db))
    rows = list(conn.execute(
        "SELECT id, type, power_dbfs, snr_db, iq_path FROM detections ORDER BY ts"
    ))
    conn.close()
    assert rows == [
        (det.id, "appearance", -40.0, 25.0, "captures/x.cf32"),
        (det.id, "disappearance", -79.0, 0.5, None),
    ]


def test_insert_detection_ignores_exact_repeat(tmp_path: Path):
    from riotduck.notify.sqlite import _insert_detection
    conn = open_db(tmp_path / "events.db")
    try:
        d = _det()
        _insert_detection(conn, d)
        _insert_detection(conn, d)
        assert conn.execute("SELECT count(*) FROM detections").fetchone()[0] == 1
    finally:
        conn.close()


def test_open_db_migrates_schema_1_detections(tmp_path: Path):
    """A schema-1 table (id PRIMARY KEY) is re-keyed with its rows kept."""
    db = tmp_path / "events.db"
    conn = sqlite3.connect(str(db))
    conn.execute("""
        CREATE TABLE detections (
            id TEXT PRIMARY KEY, type TEXT NOT NULL, ts REAL NOT NULL,
            range_name TEXT NOT NULL, device_serial TEXT NOT NULL,
            center_hz REAL NOT NULL, bw_hz REAL NOT NULL,
            power_dbfs REAL NOT NULL, snr_db REAL NOT NULL,
            first_seen_ts REAL NOT NULL, last_seen_ts REAL NOT NULL,
            iq_path TEXT)""")
    conn.execute("CREATE INDEX idx_detections_ts ON detections(ts)")
    conn.execute(
        "INSERT INTO detections VALUES "
        "('e1','disappearance',2.0,'r','dev',433.9e6,8e3,-79.0,0.5,1.0,2.0,NULL)"
    )
    conn.commit()
    conn.close()

    conn = open_db(db)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(detections)")]
        assert cols[0] == "row_id"
        rows = list(conn.execute("SELECT id, type, snr_db FROM detections"))
        assert [tuple(r) for r in rows] == [("e1", "disappearance", 0.5)]
        # The same event can now gain a second row.
        from riotduck.notify.sqlite import _insert_detection
        d = _det()
        d.id, d.ts = "e1", 3.0
        _insert_detection(conn, d)
        assert conn.execute(
            "SELECT count(*) FROM detections WHERE id='e1'").fetchone()[0] == 2
        idx = {r[1] for r in conn.execute("PRAGMA index_list(detections)")}
        assert {"idx_detections_ts", "idx_detections_id"} <= idx
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        conn.close()
    # Opening again is a no-op.
    open_db(db).close()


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


def test_events_show_event_with_appearance_and_disappearance(tmp_path: Path):
    from riotduck.notify.sqlite import _insert_detection
    db = tmp_path / "events.db"
    conn = open_db(db)
    try:
        d = _det(snr_db=25.0)
        _insert_detection(conn, d)
        gone = _det(snr_db=0.5)
        gone.id, gone.type, gone.ts = d.id, "disappearance", d.ts + 30
        _insert_detection(conn, gone)
    finally:
        conn.close()
    r = _wide_runner().invoke(main, ["events", "show", d.id[:8], "--db", str(db)])
    assert r.exit_code == 0, r.output
    assert "ambiguous" not in r.output
    assert "25.0 dB" in r.output          # the appearance's measurements
    assert "history:" in r.output and "disappearance" in r.output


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
