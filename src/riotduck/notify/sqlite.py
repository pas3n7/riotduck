"""SQLite event store.

A NotificationSink that persists Detection / Identification /
AnalysisReport rows into a single SQLite database. Designed for
durable history that the JSONL sink doesn't give you: indexed
queries by detection id, range, time window, etc.

Schema (small, deliberately flat — every payload becomes one row;
opaque-blob fields like rtl_433's `decoded` dict are stored as JSON
text so we don't have to evolve the table per new decoder):

    detections (
        row_id INTEGER PRIMARY KEY,
        id TEXT NOT NULL,                    -- event id, shared by the
                                             -- event's appearance(s) and
                                             -- disappearance(s)
        type TEXT NOT NULL,                  -- 'appearance' | 'disappearance'
        ts REAL NOT NULL,
        range_name TEXT NOT NULL,
        device_serial TEXT NOT NULL,
        center_hz REAL NOT NULL,
        bw_hz REAL NOT NULL,
        power_dbfs REAL NOT NULL,
        snr_db REAL NOT NULL,
        first_seen_ts REAL NOT NULL,
        last_seen_ts REAL NOT NULL,
        iq_path TEXT,
        UNIQUE (id, type, ts)
    )

    One row per published detection, so an event that appears and then
    disappears has two rows. (Schema version 1 keyed rows on the event
    id, so the disappearance replaced the appearance row and its power,
    SNR and capture path; open_db() migrates such databases in place.)

    identifications (
        rowid INTEGER PRIMARY KEY,
        detection_id TEXT NOT NULL,
        source TEXT NOT NULL,
        device_class TEXT,
        decoded_json TEXT NOT NULL,          -- json.dumps of dict
        confidence REAL NOT NULL,
        ts REAL NOT NULL
    )

    analysis_reports (
        rowid INTEGER PRIMARY KEY,
        detection_id TEXT NOT NULL,
        modulation TEXT,
        symbol_rate_hz REAL,
        bw_3db_hz REAL,
        bw_6db_hz REAL,
        bw_20db_hz REAL,
        notes TEXT,
        artifacts_json TEXT NOT NULL,
        ts REAL NOT NULL
    )

Indexes on ts + range_name + detection_id keep the obvious queries fast.

Concurrency: SQLite serializes writes internally; the sink opens one
connection per process and wraps `deliver()` body in `asyncio.to_thread`.
The drain tasks call deliver concurrently across topics but pass through
the same thread executor + lock, so writes are well-ordered.

Retention: optional background sweeper deletes rows older than
`storage.retain_events_days` (default 90). Runs once at startup and
then every hour.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from loguru import logger

from riotduck.config import NotifySink
from riotduck.events import AnalysisReport, Detection, Identification
from riotduck.notify.base import NotificationSink

SCHEMA_VERSION = 2
_RETENTION_SWEEP_INTERVAL_S = 3600.0

_SCHEMA_SQL = [
    """
    CREATE TABLE IF NOT EXISTS detections (
        row_id INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL,
        type TEXT NOT NULL,
        ts REAL NOT NULL,
        range_name TEXT NOT NULL,
        device_serial TEXT NOT NULL,
        center_hz REAL NOT NULL,
        bw_hz REAL NOT NULL,
        power_dbfs REAL NOT NULL,
        snr_db REAL NOT NULL,
        first_seen_ts REAL NOT NULL,
        last_seen_ts REAL NOT NULL,
        iq_path TEXT,
        UNIQUE (id, type, ts)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS identifications (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        detection_id TEXT NOT NULL,
        source TEXT NOT NULL,
        device_class TEXT,
        decoded_json TEXT NOT NULL,
        confidence REAL NOT NULL,
        ts REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS analysis_reports (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        detection_id TEXT NOT NULL,
        modulation TEXT,
        symbol_rate_hz REAL,
        bw_3db_hz REAL,
        bw_6db_hz REAL,
        bw_20db_hz REAL,
        notes TEXT,
        artifacts_json TEXT NOT NULL,
        ts REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_detections_ts ON detections(ts)",
    "CREATE INDEX IF NOT EXISTS idx_detections_id ON detections(id)",
    "CREATE INDEX IF NOT EXISTS idx_detections_range ON detections(range_name)",
    "CREATE INDEX IF NOT EXISTS idx_ids_det ON identifications(detection_id)",
    "CREATE INDEX IF NOT EXISTS idx_ids_ts ON identifications(ts)",
    "CREATE INDEX IF NOT EXISTS idx_ar_det ON analysis_reports(detection_id)",
    "CREATE INDEX IF NOT EXISTS idx_ar_ts ON analysis_reports(ts)",
]


_DETECTION_COLUMNS = (
    "id, type, ts, range_name, device_serial, center_hz, bw_hz, "
    "power_dbfs, snr_db, first_seen_ts, last_seen_ts, iq_path"
)


def _migrate_detections_v1(conn: sqlite3.Connection) -> None:
    """Re-key a schema-1 detections table (id PRIMARY KEY) on row_id.

    Existing rows are copied unchanged; rows that schema 1 already
    overwrote cannot be recovered from the database itself.
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(detections)")]
    if not cols or "row_id" in cols:
        return
    n = conn.execute("SELECT count(*) FROM detections").fetchone()[0]
    logger.info("migrating detections table to one row per detection ({} rows)", n)
    with conn:
        conn.execute("ALTER TABLE detections RENAME TO detections_v1")
        conn.execute(_SCHEMA_SQL[0])
        conn.execute(
            f"INSERT INTO detections ({_DETECTION_COLUMNS}) "
            f"SELECT {_DETECTION_COLUMNS} FROM detections_v1 ORDER BY ts"
        )
        # Drops the v1 indexes with it, so the new ones can be created.
        conn.execute("DROP TABLE detections_v1")


def open_db(path: Path | str) -> sqlite3.Connection:
    """Open (and migrate) the events database. Returns a connection
    with WAL enabled and the schema initialized."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL gives readers (the query CLI) non-blocking access while the
    # sink is writing.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _migrate_detections_v1(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    for stmt in _SCHEMA_SQL:
        conn.execute(stmt)
    conn.commit()
    return conn


def _insert_detection(conn: sqlite3.Connection, d: Detection) -> None:
    # One row per detection. An event's appearance and disappearance
    # share its id but differ in type and ts, so both are kept; an exact
    # repeat of the same detection (same id, type, ts) is ignored.
    conn.execute(
        """
        INSERT OR IGNORE INTO detections
          (id, type, ts, range_name, device_serial, center_hz, bw_hz,
           power_dbfs, snr_db, first_seen_ts, last_seen_ts, iq_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (d.id, d.type, d.ts, d.range_name, d.device_serial,
         d.center_hz, d.bw_hz, d.power_dbfs, d.snr_db,
         d.first_seen_ts, d.last_seen_ts, d.iq_path),
    )
    conn.commit()


def _insert_identification(conn: sqlite3.Connection, i: Identification) -> None:
    conn.execute(
        """
        INSERT INTO identifications
          (detection_id, source, device_class, decoded_json, confidence, ts)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (i.detection_id, i.source, i.device_class,
         json.dumps(i.decoded, default=str), i.confidence, i.ts),
    )
    conn.commit()


def _insert_analysis_report(conn: sqlite3.Connection, r: AnalysisReport) -> None:
    conn.execute(
        """
        INSERT INTO analysis_reports
          (detection_id, modulation, symbol_rate_hz, bw_3db_hz, bw_6db_hz,
           bw_20db_hz, notes, artifacts_json, ts)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (r.detection_id, r.modulation, r.symbol_rate_hz,
         r.bw_3db_hz, r.bw_6db_hz, r.bw_20db_hz,
         r.notes, json.dumps(r.artifacts, default=str), r.ts),
    )
    conn.commit()


def sweep_retention(conn: sqlite3.Connection, days: float) -> dict[str, int]:
    """Delete rows older than `days`. Returns per-table counts."""
    if days <= 0:
        return {}
    cutoff = time.time() - days * 86400.0
    counts: dict[str, int] = {}
    for table in ("detections", "identifications", "analysis_reports"):
        cur = conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
        counts[table] = cur.rowcount
    conn.commit()
    return counts


class SqliteSink(NotificationSink):
    """Persist detection-pipeline events to a SQLite database."""

    name = "sqlite"

    def __init__(self, cfg: NotifySink) -> None:
        super().__init__(cfg)
        self.path = cfg.path or "riotduck.db"
        self.retention_days: float = 0.0     # 0 = disabled; runner sets it
        self._conn: sqlite3.Connection | None = None
        self._retention_task: asyncio.Task | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = open_db(self.path)
        return self._conn

    async def deliver(self, topic: str, payload: Any) -> None:
        if isinstance(payload, Detection):
            await asyncio.to_thread(_insert_detection, self._get_conn(), payload)
        elif isinstance(payload, Identification):
            await asyncio.to_thread(
                _insert_identification, self._get_conn(), payload
            )
        elif isinstance(payload, AnalysisReport):
            await asyncio.to_thread(
                _insert_analysis_report, self._get_conn(), payload
            )
        # Other payload types are silently ignored — this sink only
        # persists the three structured detection-pipeline events.

    async def run(self, bus) -> None:
        # Open eagerly so a misconfigured path errors at sink-start
        # rather than first-event time.
        self._get_conn()
        if self.retention_days > 0:
            self._retention_task = asyncio.create_task(
                self._retention_loop(), name="sqlite-retention"
            )
        try:
            await super().run(bus)
        finally:
            if self._retention_task is not None:
                self._retention_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._retention_task
            if self._conn is not None:
                with suppress(Exception):
                    self._conn.close()

    async def _retention_loop(self) -> None:
        # First sweep happens immediately so a long-stale db gets
        # pruned at startup, not an hour in.
        while True:
            try:
                counts = await asyncio.to_thread(
                    sweep_retention, self._get_conn(), self.retention_days
                )
                total = sum(counts.values())
                if total:
                    logger.info("sqlite retention swept {} rows: {}", total, counts)
            except Exception as e:
                logger.exception("sqlite retention sweep failed: {}", e)
            await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_S)
