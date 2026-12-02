"""SQLite persistence with a crash-safe deduplication and alert ledger.

Key guarantees
--------------
* ``item_hash`` is unique; ``first_seen`` never changes.
* Observations always refresh ``last_seen`` and ``last_price``.
* A pending alert is persisted *before* the network send, so a process crash
  or provider outage cannot lose it. Retries are at-least-once.
* ``alert_sent`` is 0 while an alert obligation is undelivered, 1 afterwards.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from models import AlertReason, NormalizedItem
from utils import utc_now_iso

SCHEMA_VERSION = 1
_PRICE_EPSILON = 0.005

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    item_hash         TEXT NOT NULL UNIQUE,
    target_name       TEXT NOT NULL,
    canonical_url     TEXT NOT NULL,
    title             TEXT NOT NULL,
    normalized_title  TEXT NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'USD',
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    last_price        REAL,
    last_alert_price  REAL,
    alert_sent        INTEGER NOT NULL DEFAULT 0,
    alert_count       INTEGER NOT NULL DEFAULT 0,
    alert_attempts    INTEGER NOT NULL DEFAULT 0,
    pending_alert     TEXT,
    pending_price     REAL,
    last_alert_at     TEXT,
    last_error        TEXT,
    metadata_json     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_items_target ON items(target_name);
CREATE INDEX IF NOT EXISTS idx_items_pending ON items(pending_alert);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    item_hash   TEXT NOT NULL,
    target_name TEXT NOT NULL,
    title       TEXT NOT NULL,
    reason      TEXT NOT NULL,
    old_price   REAL,
    new_price   REAL,
    channels    TEXT NOT NULL,
    sent_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_item ON alerts(item_hash);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target_name   TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL DEFAULT 'running',
    items_seen    INTEGER NOT NULL DEFAULT 0,
    items_new     INTEGER NOT NULL DEFAULT 0,
    alerts_sent   INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_target ON runs(target_name, started_at);

CREATE TABLE IF NOT EXISTS health_alerts (
    key           TEXT PRIMARY KEY,
    last_sent_at  TEXT NOT NULL,
    last_epoch    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Observation:
    item_hash: str
    reason: AlertReason | None
    previous_price: float | None
    first_seen: str
    is_new: bool
    alert_sent: bool


class Storage:
    """Thread-safe SQLite repository.

    SQLite operations are intentionally short and synchronous; the event loop
    only blocks for microseconds while a row is read or written.
    """

    def __init__(self, database_path: str | Path = "scraper.db") -> None:
        self.database_path = str(database_path)
        self._lock = threading.RLock()
        if self.database_path != ":memory:":
            Path(self.database_path).expanduser().resolve().parent.mkdir(
                parents=True, exist_ok=True
            )
        self._conn = sqlite3.connect(
            self.database_path,
            timeout=10,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Items and deduplication
    # ------------------------------------------------------------------

    def observe(self, item: NormalizedItem) -> Observation:
        """Record an observation and decide whether an alert is owed.

        The decision is made against the *previous* stored price, then the
        latest price is persisted. Pending alerts from a failed send survive
        and are returned again on the next observation.
        """
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM items WHERE item_hash = ?", (item.item_hash,)
                ).fetchone()

                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO items (
                            item_hash, target_name, canonical_url, title,
                            normalized_title, currency, first_seen, last_seen,
                            last_price, alert_sent, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (
                            item.item_hash,
                            item.target_name,
                            item.canonical_url,
                            item.title,
                            item.normalized_title,
                            item.currency,
                            now,
                            now,
                            item.price,
                            json.dumps(item.raw, sort_keys=True),
                        ),
                    )
                    self._conn.execute("COMMIT")
                    return Observation(
                        item_hash=item.item_hash,
                        reason=AlertReason.NEW,
                        previous_price=None,
                        first_seen=now,
                        is_new=True,
                        alert_sent=False,
                    )

                previous_price = row["last_price"]
                pending = row["pending_alert"]
                if pending:
                    reason = AlertReason(pending)
                    if reason is AlertReason.PRICE_DROP and row["last_alert_price"] is not None:
                        # The last price was already refreshed when the failed
                        # attempt was observed; report the last alerted price.
                        previous_price = row["last_alert_price"]
                elif (
                    item.price is not None
                    and previous_price is not None
                    and item.price < previous_price - _PRICE_EPSILON
                ):
                    reason = (
                        AlertReason.NEW
                        if row["last_alert_price"] is None
                        else AlertReason.PRICE_DROP
                    )
                elif row["alert_sent"] == 0 and row["last_alert_price"] is None:
                    # First observation was suppressed by filters, or the
                    # process died before queueing the alert.
                    reason = AlertReason.NEW
                else:
                    reason = None

                self._conn.execute(
                    """
                    UPDATE items
                       SET last_seen = ?, last_price = COALESCE(?, last_price)
                     WHERE item_hash = ?
                    """,
                    (now, item.price, item.item_hash),
                )
                self._conn.execute("COMMIT")
                return Observation(
                    item_hash=item.item_hash,
                    reason=reason,
                    previous_price=previous_price,
                    first_seen=row["first_seen"],
                    is_new=False,
                    alert_sent=bool(row["alert_sent"]) and reason is None,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_item(self, item_hash: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM items WHERE item_hash = ?", (item_hash,)
            ).fetchone()
        return dict(row) if row else None

    def pending_alerts(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM items WHERE pending_alert IS NOT NULL ORDER BY last_seen"
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Alert ledger
    # ------------------------------------------------------------------

    def queue_alert(self, item: NormalizedItem, reason: AlertReason) -> None:
        """Persist the alert obligation before attempting delivery."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE items
                   SET pending_alert = ?, pending_price = ?,
                       alert_sent = 0, last_error = NULL
                 WHERE item_hash = ?
                """,
                (reason.value, item.price, item.item_hash),
            )

    def mark_alert_sent(
        self,
        item: NormalizedItem,
        reason: AlertReason,
        channels: list[str],
        previous_price: float | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE items
                       SET alert_sent = 1, pending_alert = NULL, pending_price = NULL,
                           last_alert_at = ?, last_alert_price = COALESCE(?, last_price),
                           alert_count = alert_count + 1, last_error = NULL
                     WHERE item_hash = ?
                    """,
                    (now, item.price, item.item_hash),
                )
                self._conn.execute(
                    """
                    INSERT INTO alerts (
                        item_hash, target_name, title, reason, old_price,
                        new_price, channels, sent_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.item_hash,
                        item.target_name,
                        item.title,
                        reason.value,
                        previous_price,
                        item.price,
                        ",".join(channels),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_alert_failed(self, item_hash: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE items
                   SET alert_sent = 0, alert_attempts = alert_attempts + 1,
                       last_error = ?
                 WHERE item_hash = ?
                """,
                (error[:2000], item_hash),
            )

    def clear_pending(self, item_hash: str, *, mark_sent: bool = False) -> None:
        """Drop an alert obligation that is no longer eligible."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE items
                   SET pending_alert = NULL, pending_price = NULL,
                       alert_sent = CASE WHEN ? THEN 1 ELSE alert_sent END
                 WHERE item_hash = ?
                """,
                (1 if mark_sent else 0, item_hash),
            )

    def alert_history(self, limit: int = 100) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Run history
    # ------------------------------------------------------------------

    def start_run(self, target_name: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO runs(target_name, started_at, status) VALUES (?, ?, 'running')",
                (target_name, utc_now_iso()),
            )
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        items_seen: int,
        items_new: int,
        alerts_sent: int,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE runs
                   SET finished_at = ?, status = ?, items_seen = ?,
                       items_new = ?, alerts_sent = ?, error = ?
                 WHERE id = ?
                """,
                (
                    utc_now_iso(),
                    status,
                    items_seen,
                    items_new,
                    alerts_sent,
                    error[:4000] if error else None,
                    run_id,
                ),
            )

    # ------------------------------------------------------------------
    # Health alert cooldown
    # ------------------------------------------------------------------

    def health_alert_due(self, key: str, cooldown_minutes: int) -> bool:
        if cooldown_minutes <= 0:
            return True
        with self._lock:
            row = self._conn.execute(
                "SELECT last_epoch FROM health_alerts WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return True
        return (
            time.time() - float(row["last_epoch"])
            >= timedelta(minutes=cooldown_minutes).total_seconds()
        )

    def mark_health_alert_sent(self, key: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO health_alerts(key, last_sent_at, last_epoch)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE
                   SET last_sent_at = excluded.last_sent_at,
                       last_epoch = excluded.last_epoch
                """,
                (key, utc_now_iso(), time.time()),
            )

    def stats(self) -> dict[str, int]:
        with self._lock:
            items = self._conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            pending = self._conn.execute(
                "SELECT COUNT(*) FROM items WHERE pending_alert IS NOT NULL"
            ).fetchone()[0]
            alerts = self._conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
            runs = self._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        return {
            "items": int(items),
            "pending_alerts": int(pending),
            "alerts_sent": int(alerts),
            "runs": int(runs),
        }

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # Exposed for diagnostics/tests only.
    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn
