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
                CREATE TABLE IF NOT EXISTS strategy_positions (
                    symbol TEXT NOT NULL, strategy_id TEXT NOT NULL, side TEXT NOT NULL,
                    quantity REAL NOT NULL, entry_price REAL NOT NULL, mark_price REAL NOT NULL,
                    unrealized_pnl REAL NOT NULL, payload TEXT NOT NULL,
                    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
                    PRIMARY KEY (symbol, strategy_id)
                );
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    account_id TEXT PRIMARY KEY, starting_equity REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0, fees_paid REAL NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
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
                CREATE TABLE IF NOT EXISTS strategy_state (
                    strategy_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
                CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
                CREATE INDEX IF NOT EXISTS idx_orders_symbol ON orders(symbol);
                CREATE INDEX IF NOT EXISTS idx_orders_client_id ON orders(client_order_id);
                CREATE INDEX IF NOT EXISTS idx_events_symbol ON system_events(symbol);
                CREATE INDEX IF NOT EXISTS idx_events_type ON system_events(event_type);
                CREATE INDEX IF NOT EXISTS idx_runtime_strategy ON strategy_runtime(strategy_id, strategy_version);
            """)
            from .migrations import apply_sqlite_migrations
            apply_sqlite_migrations(connection)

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

    def initialize_paper_account(self, account_id: str, starting_equity: float) -> dict[str, Any]:
        if not account_id or starting_equity <= 0:
            raise ValueError("paper account requires an id and positive starting equity")
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO paper_accounts(account_id,starting_equity) VALUES (?,?)",
                (account_id, starting_equity),
            )
            connection.commit()
        account = self.paper_account(account_id)
        if account is None:
            raise RuntimeError("paper account initialization could not be verified")
        return account

    def paper_account(self, account_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT account_id,starting_equity,realized_pnl,fees_paid,updated_at "
                "FROM paper_accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_paper_account(
        self, account_id: str, *, realized_delta: float, fees_delta: float,
    ) -> None:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE paper_accounts SET realized_pnl=realized_pnl+?,fees_paid=fees_paid+?,"
                "updated_at=unixepoch() WHERE account_id=?",
                (realized_delta, fees_delta, account_id),
            )
            connection.commit()
            if cursor.rowcount != 1:
                raise RuntimeError(f"paper account {account_id!r} is not initialized")

    def save_position(self, position: dict[str, Any]) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO positions(symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                "strategy_id=excluded.strategy_id,quantity=excluded.quantity,side=excluded.side,"
                "entry_price=excluded.entry_price,mark_price=excluded.mark_price,"
                "unrealized_pnl=excluded.unrealized_pnl,updated_at=unixepoch()",
                (
                    position["symbol"], position.get("strategy_id"), position["quantity"],
                    position["side"], position["entry_price"], position["mark_price"],
                    position["unrealized_pnl"],
                ),
            )
            connection.commit()

    def position_for(self, symbol: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl "
                "FROM positions WHERE symbol=?",
                (symbol,),
            ).fetchone()
            return dict(row) if row else None

    def strategy_position_for(self, symbol: str, strategy_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM strategy_positions WHERE symbol=? AND strategy_id=?",
                (symbol, strategy_id),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def strategy_positions_for(self, symbol: str | None = None) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as connection:
            if symbol:
                rows = connection.execute(
                    "SELECT payload FROM strategy_positions WHERE symbol=?",
                    (symbol,),
                )
            else:
                rows = connection.execute("SELECT payload FROM strategy_positions")
            return [json.loads(row["payload"]) for row in rows]

    def save_strategy_position(self, position: dict[str, Any]) -> None:
        payload = json.dumps(position, default=str)
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO strategy_positions(symbol,strategy_id,side,quantity,entry_price,mark_price,unrealized_pnl,payload) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(symbol,strategy_id) DO UPDATE SET "
                "side=excluded.side,quantity=excluded.quantity,entry_price=excluded.entry_price,"
                "mark_price=excluded.mark_price,unrealized_pnl=excluded.unrealized_pnl,"
                "payload=excluded.payload,updated_at=unixepoch()",
                (
                    position["symbol"], position["strategy_id"], position["side"],
                    position["quantity"], position["entry_price"], position["mark_price"],
                    position["unrealized_pnl"], payload,
                ),
            )
            connection.commit()

    def delete_strategy_position(self, symbol: str, strategy_id: str) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "DELETE FROM strategy_positions WHERE symbol=? AND strategy_id=?",
                (symbol, strategy_id),
            )
            connection.commit()

    def delete_position(self, symbol: str) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
            connection.commit()

    def commit_paper_fill(
        self, order: dict[str, Any], position: dict[str, Any] | None,
        account_id: str, *, realized_delta: float, fees_delta: float,
        strategy_position: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            account_cursor = connection.execute(
                "UPDATE paper_accounts SET realized_pnl=realized_pnl+?,fees_paid=fees_paid+?,"
                "updated_at=unixepoch() WHERE account_id=?",
                (realized_delta, fees_delta, account_id),
            )
            if account_cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError(f"paper account {account_id!r} is not initialized")
            if position is None:
                connection.execute("DELETE FROM positions WHERE symbol=?", (order["symbol"],))
            else:
                connection.execute(
                    "INSERT INTO positions(symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                    "strategy_id=excluded.strategy_id,quantity=excluded.quantity,side=excluded.side,"
                    "entry_price=excluded.entry_price,mark_price=excluded.mark_price,"
                    "unrealized_pnl=excluded.unrealized_pnl,updated_at=unixepoch()",
                    (
                        position["symbol"], position.get("strategy_id"), position["quantity"],
                        position["side"], position["entry_price"], position["mark_price"],
                        position["unrealized_pnl"],
                    ),
                )
            if strategy_position is None:
                connection.execute(
                    "DELETE FROM strategy_positions WHERE symbol=? AND strategy_id=?",
                    (order["symbol"], order["strategy_id"]),
                )
            else:
                connection.execute(
                    "INSERT INTO strategy_positions(symbol,strategy_id,side,quantity,entry_price,mark_price,unrealized_pnl,payload) "
                    "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(symbol,strategy_id) DO UPDATE SET "
                    "side=excluded.side,quantity=excluded.quantity,entry_price=excluded.entry_price,"
                    "mark_price=excluded.mark_price,unrealized_pnl=excluded.unrealized_pnl,"
                    "payload=excluded.payload,updated_at=unixepoch()",
                    (
                        strategy_position["symbol"], strategy_position["strategy_id"],
                        strategy_position["side"], strategy_position["quantity"],
                        strategy_position["entry_price"], strategy_position["mark_price"],
                        strategy_position["unrealized_pnl"],
                        json.dumps(strategy_position, default=str),
                    ),
                )
            connection.execute(
                "INSERT INTO orders(order_id,client_order_id,trade_id,symbol,strategy_id,side,type,requested_qty,filled_qty,price,status,payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(client_order_id) DO UPDATE SET "
                "order_id=excluded.order_id,trade_id=excluded.trade_id,status=excluded.status,"
                "filled_qty=excluded.filled_qty,price=excluded.price,payload=excluded.payload,updated_at=unixepoch()",
                (
                    order["order_id"], order["client_order_id"], order.get("trade_id"),
                    order["symbol"], order["strategy_id"], order["side"], order["type"],
                    order.get("requested_qty"), order.get("filled_qty"), order.get("price"),
                    order.get("status"), json.dumps(order, default=str),
                ),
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

    def get_strategy_state(self, strategy_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT state_json FROM strategy_state WHERE strategy_id=?",
                (strategy_id,),
            ).fetchone()
            return json.loads(row["state_json"]) if row else None

    def set_strategy_state(self, strategy_id: str, state: dict[str, Any]) -> None:
        from datetime import datetime, timezone

        updated_at = datetime.now(timezone.utc).isoformat()
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO strategy_state(strategy_id, state_json, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(strategy_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (strategy_id, json.dumps(state, default=str), updated_at),
            )
            connection.commit()

    def record_execution_metric(
        self,
        *,
        strategy_id: str,
        symbol: str,
        metric_type: str,
        amount_usdt: float = 0.0,
        slippage_bps: float | None = None,
        trade_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO execution_metrics(strategy_id,symbol,trade_id,metric_type,amount_usdt,slippage_bps,payload) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    strategy_id, symbol, trade_id, metric_type,
                    float(amount_usdt), slippage_bps, json.dumps(payload or {}, default=str),
                ),
            )
            connection.commit()

    def execution_metrics_for(
        self, *, strategy_id: str | None = None, symbol: str | None = None, limit: int = 500,
    ) -> list[dict[str, Any]]:
        query = "SELECT strategy_id,symbol,trade_id,metric_type,amount_usdt,slippage_bps,payload,created_at FROM execution_metrics"
        clauses: list[str] = []
        params: list[Any] = []
        if strategy_id:
            clauses.append("strategy_id=?")
            params.append(strategy_id)
        if symbol:
            clauses.append("symbol=?")
            params.append(symbol)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(query, params).fetchall()
            return [
                {
                    "strategy_id": r["strategy_id"],
                    "symbol": r["symbol"],
                    "trade_id": r["trade_id"],
                    "metric_type": r["metric_type"],
                    "amount_usdt": r["amount_usdt"],
                    "slippage_bps": r["slippage_bps"],
                    "payload": json.loads(r["payload"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
