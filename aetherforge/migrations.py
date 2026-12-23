"""Versioned database schema migrations and periodic verified SQLite backups."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .backup import backup_sqlite

LATEST_SCHEMA_VERSION = 2

_SQLITE_MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "ensure strategy_state table",
        [
            """
            CREATE TABLE IF NOT EXISTS strategy_state (
                strategy_id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ],
    ),
    (
        2,
        "add execution_metrics table for slippage and funding accounting",
        [
            """
            CREATE TABLE IF NOT EXISTS execution_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                trade_id TEXT,
                metric_type TEXT NOT NULL,
                amount_usdt REAL NOT NULL DEFAULT 0.0,
                slippage_bps REAL,
                payload TEXT NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_exec_metrics_strategy ON execution_metrics(strategy_id, symbol)",
        ],
    ),
]

_POSTGRES_MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "ensure strategy_state table",
        [
            """
            CREATE TABLE IF NOT EXISTS strategy_state (
                strategy_id TEXT PRIMARY KEY,
                state_json JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
        ],
    ),
    (
        2,
        "add execution_metrics table for slippage and funding accounting",
        [
            """
            CREATE TABLE IF NOT EXISTS execution_metrics (
                id BIGSERIAL PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                trade_id TEXT,
                metric_type TEXT NOT NULL,
                amount_usdt DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                slippage_bps DOUBLE PRECISION,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_exec_metrics_strategy ON execution_metrics(strategy_id, symbol)",
        ],
    ),
]


def apply_sqlite_migrations(connection: Any) -> int:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        int(row[0]) for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
    }
    count = 0
    for version, description, statements in _SQLITE_MIGRATIONS:
        if version in applied:
            continue
        for stmt in statements:
            connection.execute(stmt)
        connection.execute(
            "INSERT INTO schema_migrations(version, description, applied_at) VALUES (?,?,?)",
            (version, description, datetime.now(timezone.utc).isoformat()),
        )
        count += 1
    connection.commit()
    return count


def apply_postgres_migrations(connection: Any) -> int:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    rows = connection.execute("SELECT version FROM schema_migrations").fetchall()
    applied = {int(row["version"] if isinstance(row, dict) else row[0]) for row in rows}
    count = 0
    for version, description, statements in _POSTGRES_MIGRATIONS:
        if version in applied:
            continue
        for stmt in statements:
            connection.execute(stmt)
        connection.execute(
            "INSERT INTO schema_migrations(version, description) VALUES (%s,%s)",
            (version, description),
        )
        count += 1
    return count


class BackupScheduler:
    """Periodic verified SQLite backup thread with simple count-based retention."""

    def __init__(
        self,
        source_db: Path,
        backup_dir: Path,
        *,
        interval_seconds: int = 3600,
        keep_last: int = 12,
    ):
        self.source_db = source_db
        self.backup_dir = backup_dir
        self.interval_seconds = max(60, int(interval_seconds))
        self.keep_last = max(1, int(keep_last))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_backup: dict[str, Any] | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="sqlite-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None

    def run_once(self) -> dict[str, Any] | None:
        if not self.source_db.is_file():
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.backup_dir / f"aetherforge-{stamp}.sqlite"
        if target.exists():
            return self.last_backup
        result = backup_sqlite(self.source_db, target)
        self.last_backup = result
        self._prune_old_backups()
        return result

    def _prune_old_backups(self) -> None:
        backups = sorted(
            self.backup_dir.glob("aetherforge-*.sqlite"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in backups[self.keep_last:]:
            stale.unlink(missing_ok=True)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.run_once()
            except Exception:  # noqa: BLE001
                logging.exception("Scheduled SQLite backup failed")
