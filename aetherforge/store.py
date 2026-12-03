"""Small SQLite state store keyed by symbol and strategy."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any


class StateStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._sqlite_uri = self.path == ":memory:"
        if self._sqlite_uri:
            import uuid as _uuid
            self.path = f'file:aetherforge_{_uuid.uuid4().hex}?mode=memory&cache=shared'
        self._lock = threading.RLock()
        self._anchor = self._connect() if self._sqlite_uri else None
        with closing(self._connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS signals (
                    symbol TEXT NOT NULL, strategy_id TEXT NOT NULL,
                    candle_timestamp INTEGER NOT NULL, payload TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                    PRIMARY KEY (symbol, strategy_id, candle_timestamp)
                );
                CREATE TABLE IF NOT EXISTS strategy_signals (
                    symbol TEXT NOT NULL, strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                    candle_timestamp INTEGER NOT NULL, payload TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                    PRIMARY KEY (symbol, strategy_id, strategy_version, candle_timestamp)
                );
                CREATE TABLE IF NOT EXISTS trades (
                    trade_id TEXT PRIMARY KEY, symbol TEXT NOT NULL,
                    strategy_id TEXT NOT NULL, status TEXT NOT NULL,
                    payload TEXT NOT NULL, updated_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, client_order_id TEXT UNIQUE, trade_id TEXT, symbol TEXT NOT NULL,
                    strategy_id TEXT NOT NULL, side TEXT NOT NULL, type TEXT NOT NULL,
                    requested_qty REAL, filled_qty REAL, price REAL, status TEXT, payload TEXT, updated_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS positions (
                    symbol TEXT PRIMARY KEY, strategy_id TEXT, quantity REAL, side TEXT, entry_price REAL, mark_price REAL, unrealized_pnl REAL, updated_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS ai_predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, signal TEXT NOT NULL, confidence REAL, model_version TEXT, payload TEXT, created_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS system_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, strategy_id TEXT,
                    event_type TEXT NOT NULL, payload TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS strategy_runtime (
                    namespace TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
                    strategy_version TEXT NOT NULL, last_processed_timestamp INTEGER,
                    payload TEXT NOT NULL, updated_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS strategy_runtime_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, namespace TEXT NOT NULL,
                    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                    last_processed_timestamp INTEGER, payload TEXT NOT NULL,
                    archived_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS account_leases (
                    account_id TEXT PRIMARY KEY, owner_instance_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL, fencing_token INTEGER NOT NULL,
                    expires_at REAL NOT NULL, heartbeat_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trading_flags (
                    flag TEXT PRIMARY KEY, value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
                CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
                CREATE INDEX IF NOT EXISTS idx_orders_symbol ON orders(symbol);
                CREATE INDEX IF NOT EXISTS idx_orders_client_id ON orders(client_order_id);
                CREATE INDEX IF NOT EXISTS idx_events_symbol ON system_events(symbol);
                CREATE INDEX IF NOT EXISTS idx_events_type ON system_events(event_type);
                CREATE INDEX IF NOT EXISTS idx_runtime_strategy ON strategy_runtime(strategy_id, strategy_version);
            """)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, check_same_thread=False, uri=self._sqlite_uri)
        connection.row_factory = sqlite3.Row
        return connection

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None

    def record_signal(self, signal: Any) -> bool:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO strategy_signals(symbol, strategy_id, strategy_version, candle_timestamp, payload) VALUES (?, ?, ?, ?, ?)",
                (signal.symbol, signal.strategy_id, signal.strategy_version, signal.candle_timestamp, json.dumps(signal.__dict__, default=str)),
            )
            connection.commit()
            return cursor.rowcount == 1

    def save_trade(self, trade: Any) -> None:
        payload = json.dumps(trade.__dict__, default=str)
        status = str(trade.status)
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO trades(trade_id, symbol, strategy_id, status, payload) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(trade_id) DO UPDATE SET status=excluded.status, payload=excluded.payload, updated_at=unixepoch()",
                (trade.trade_id, trade.symbol, trade.strategy_id, status, payload),
            )
            connection.commit()

    def record_event(self, event_type: str, payload: dict[str, Any], symbol: str | None = None, strategy_id: str | None = None) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO system_events(symbol, strategy_id, event_type, payload) VALUES (?, ?, ?, ?)",
                (symbol, strategy_id, event_type, json.dumps(payload, default=str)),
            )
            connection.commit()

    def trades_for(self, symbol: str, strategy_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload FROM trades WHERE symbol = ?"
        params: list[Any] = [symbol]
        if strategy_id is not None:
            query += " AND strategy_id = ?"
            params.append(strategy_id)
        with self._lock, closing(self._connect()) as connection:
            return [json.loads(row["payload"]) for row in connection.execute(query, params)]

    def save_order(self, order: dict[str, Any]) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO orders(order_id, client_order_id, trade_id, symbol, strategy_id, side, type, requested_qty, filled_qty, price, status, payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO UPDATE SET order_id=excluded.order_id, status=excluded.status, "
                "filled_qty=excluded.filled_qty, price=excluded.price, payload=excluded.payload, updated_at=unixepoch()",
                (order.get("order_id"), order.get("client_order_id"), order.get("trade_id"), order.get("symbol"), order.get("strategy_id"), order.get("side"), order.get("type"), order.get("requested_qty"), order.get("filled_qty"), order.get("price"), order.get("status"), json.dumps(order, default=str)),
            )
            connection.commit()

    def orders_for(self, symbol: str | None = None) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as connection:
            if symbol:
                rows = connection.execute("SELECT payload FROM orders WHERE symbol=?", (symbol,))
            else:
                rows = connection.execute("SELECT payload FROM orders")
            return [json.loads(r["payload"]) for r in rows]

    def record_ai(self, symbol: str, signal: str, confidence: float, model_version: str, payload: dict[str, Any]) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute("INSERT INTO ai_predictions(symbol, signal, confidence, model_version, payload) VALUES (?,?,?,?,?)", (symbol, signal, confidence, model_version, json.dumps(payload, default=str)))
            connection.commit()

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute("SELECT event_type, payload, symbol, strategy_id, created_at FROM system_events ORDER BY id DESC LIMIT ?", (limit,))
            return [{"event_type": r["event_type"], "payload": json.loads(r["payload"]), "symbol": r["symbol"], "strategy_id": r["strategy_id"], "created_at": r["created_at"]} for r in rows]

    def all_trades(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute("SELECT payload FROM trades ORDER BY updated_at DESC LIMIT ?", (limit,))
            return [json.loads(r["payload"]) for r in rows]

    def load_runtime_state(self, namespace: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT strategy_id, strategy_version, last_processed_timestamp, payload "
                "FROM strategy_runtime WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            if row is None:
                return None
            return {
                "strategy_id": row["strategy_id"],
                "strategy_version": row["strategy_version"],
                "last_processed_timestamp": row["last_processed_timestamp"],
                "payload": json.loads(row["payload"]),
            }

    def save_runtime_state(
        self, namespace: str, strategy_id: str, strategy_version: str,
        last_processed_timestamp: int | None, payload: dict[str, Any],
    ) -> None:
        serialized = json.dumps(payload, default=str)
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO strategy_runtime(namespace, strategy_id, strategy_version, last_processed_timestamp, payload) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(namespace) DO UPDATE SET "
                "strategy_id=excluded.strategy_id, strategy_version=excluded.strategy_version, "
                "last_processed_timestamp=excluded.last_processed_timestamp, payload=excluded.payload, updated_at=unixepoch()",
                (namespace, strategy_id, strategy_version, last_processed_timestamp, serialized),
            )
            connection.commit()

    def commit_signal_state(
        self, signal: Any, namespace: str, payload: dict[str, Any],
    ) -> bool:
        serialized = json.dumps(payload, default=str)
        signal_payload = json.dumps(signal.__dict__, default=str)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "INSERT OR IGNORE INTO strategy_signals(symbol,strategy_id,strategy_version,candle_timestamp,payload) "
                "VALUES (?,?,?,?,?)",
                (signal.symbol, signal.strategy_id, signal.strategy_version, signal.candle_timestamp, signal_payload),
            )
            connection.execute(
                "INSERT INTO strategy_runtime(namespace,strategy_id,strategy_version,last_processed_timestamp,payload) "
                "VALUES (?,?,?,?,?) ON CONFLICT(namespace) DO UPDATE SET "
                "last_processed_timestamp=excluded.last_processed_timestamp,payload=excluded.payload,updated_at=unixepoch()",
                (namespace, signal.strategy_id, signal.strategy_version, signal.candle_timestamp, serialized),
            )
            connection.commit()
            return cursor.rowcount == 1

    def archive_obsolete_runtime_state(
        self, account_id: str, strategy_id: str, strategy_version: str,
    ) -> int:
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT namespace, strategy_id, strategy_version, last_processed_timestamp, payload "
                "FROM strategy_runtime WHERE namespace LIKE ? AND "
                "(strategy_id != ? OR strategy_version != ?)",
                (f"strategy:%:{account_id}", strategy_id, strategy_version),
            ).fetchall()
            for row in rows:
                connection.execute(
                    "INSERT INTO strategy_runtime_archive(namespace, strategy_id, strategy_version, last_processed_timestamp, payload) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (row["namespace"], row["strategy_id"], row["strategy_version"], row["last_processed_timestamp"], row["payload"]),
                )
                connection.execute("DELETE FROM strategy_runtime WHERE namespace = ?", (row["namespace"],))
            connection.commit()
            return len(rows)

    def reserve_order(self, order: dict[str, Any]) -> bool:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO orders(order_id, client_order_id, trade_id, symbol, strategy_id, side, type, requested_qty, filled_qty, price, status, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order["order_id"], order["client_order_id"], order.get("trade_id"),
                    order["symbol"], order["strategy_id"], order["side"], order["type"],
                    order.get("requested_qty"), order.get("filled_qty", 0), order.get("price"),
                    order.get("status", "RESERVED"), json.dumps(order, default=str),
                ),
            )
            connection.commit()
            return cursor.rowcount == 1

    def order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def acquire_lease(self, account_id: str, owner: str, token: str, ttl_seconds: int) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT fencing_token, expires_at FROM account_leases WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if row is not None and row["expires_at"] > now:
                connection.rollback()
                return None
            fencing_token = int(row["fencing_token"]) + 1 if row else 1
            connection.execute(
                "INSERT INTO account_leases(account_id, owner_instance_id, lease_token, fencing_token, expires_at, heartbeat_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET "
                "owner_instance_id=excluded.owner_instance_id, lease_token=excluded.lease_token, "
                "fencing_token=excluded.fencing_token, expires_at=excluded.expires_at, heartbeat_at=excluded.heartbeat_at",
                (account_id, owner, token, fencing_token, now + ttl_seconds, now),
            )
            connection.commit()
            return {"account_id": account_id, "owner": owner, "token": token, "fencing_token": fencing_token}

    def renew_lease(self, account_id: str, owner: str, token: str, ttl_seconds: int) -> bool:
        now = time.time()
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE account_leases SET expires_at = ?, heartbeat_at = ? "
                "WHERE account_id = ? AND owner_instance_id = ? AND lease_token = ? AND expires_at > ?",
                (now + ttl_seconds, now, account_id, owner, token, now),
            )
            connection.commit()
            return cursor.rowcount == 1

    def owns_lease(self, account_id: str, owner: str, token: str) -> bool:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM account_leases WHERE account_id = ? AND owner_instance_id = ? "
                "AND lease_token = ? AND expires_at > ?",
                (account_id, owner, token, time.time()),
            ).fetchone()
            return row is not None

    def release_lease(self, account_id: str, owner: str, token: str) -> bool:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                "DELETE FROM account_leases WHERE account_id = ? AND owner_instance_id = ? AND lease_token = ?",
                (account_id, owner, token),
            )
            connection.commit()
            return cursor.rowcount == 1

    def set_trading_flag(self, flag: str, value: str) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO trading_flags(flag,value) VALUES (?,?) "
                "ON CONFLICT(flag) DO UPDATE SET value=excluded.value,updated_at=unixepoch()",
                (flag, value),
            )
            connection.commit()

    def get_trading_flag(self, flag: str, default: str = "") -> str:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute("SELECT value FROM trading_flags WHERE flag=?", (flag,)).fetchone()
            return row["value"] if row else default
