"""Shared PostgreSQL persistence for multi-instance trading deployments."""

from __future__ import annotations

import json
from typing import Any


class PostgresStateStore:
    def __init__(self, dsn: str):
        if not dsn.strip():
            raise ValueError("DATABASE_URL is required for shared trading state")
        try:
            import psycopg
            from psycopg.rows import dict_row
            from psycopg.types.json import Jsonb
        except ImportError as exc:
            raise RuntimeError("psycopg is required for PostgreSQL persistence; install requirements.txt") from exc
        self._psycopg = psycopg
        self._dict_row = dict_row
        self._jsonb = Jsonb
        self.dsn = dsn
        self.initialize()

    def _connect(self):
        return self._psycopg.connect(self.dsn, row_factory=self._dict_row)

    def initialize(self) -> None:
        schema = """
                CREATE TABLE IF NOT EXISTS signals (
                    symbol TEXT NOT NULL, strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                    candle_timestamp BIGINT NOT NULL, payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (symbol, strategy_id, strategy_version, candle_timestamp)
                );
                CREATE TABLE IF NOT EXISTS trades (
                    trade_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, strategy_id TEXT NOT NULL,
                    strategy_version TEXT NOT NULL, status TEXT NOT NULL,
                    payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL UNIQUE,
                    trade_id TEXT, symbol TEXT NOT NULL, strategy_id TEXT NOT NULL,
                    side TEXT NOT NULL, type TEXT NOT NULL, requested_qty DOUBLE PRECISION,
                    filled_qty DOUBLE PRECISION, price DOUBLE PRECISION, status TEXT NOT NULL,
                    payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS positions (
                    symbol TEXT PRIMARY KEY, strategy_id TEXT, quantity DOUBLE PRECISION,
                    side TEXT, entry_price DOUBLE PRECISION, mark_price DOUBLE PRECISION,
                    unrealized_pnl DOUBLE PRECISION, payload JSONB,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS strategy_positions (
                    symbol TEXT NOT NULL, strategy_id TEXT NOT NULL, side TEXT NOT NULL,
                    quantity DOUBLE PRECISION NOT NULL, entry_price DOUBLE PRECISION NOT NULL,
                    mark_price DOUBLE PRECISION NOT NULL, unrealized_pnl DOUBLE PRECISION NOT NULL,
                    payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (symbol, strategy_id)
                );
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    account_id TEXT PRIMARY KEY, starting_equity DOUBLE PRECISION NOT NULL,
                    realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0,
                    fees_paid DOUBLE PRECISION NOT NULL DEFAULT 0,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS ai_predictions (
                    id BIGSERIAL PRIMARY KEY, symbol TEXT NOT NULL, signal TEXT NOT NULL,
                    confidence DOUBLE PRECISION, model_version TEXT, payload JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS system_events (
                    id BIGSERIAL PRIMARY KEY, symbol TEXT, strategy_id TEXT,
                    event_type TEXT NOT NULL, payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS strategy_runtime (
                    namespace TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
                    strategy_version TEXT NOT NULL, last_processed_timestamp BIGINT,
                    payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS strategy_runtime_archive (
                    id BIGSERIAL PRIMARY KEY, namespace TEXT NOT NULL,
                    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                    last_processed_timestamp BIGINT, payload JSONB NOT NULL,
                    archived_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS account_leases (
                    account_id TEXT PRIMARY KEY, owner_instance_id TEXT NOT NULL,
                    lease_token UUID NOT NULL, fencing_token BIGINT NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL, heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS trading_flags (
                    flag TEXT PRIMARY KEY, value TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS strategy_state (
                    strategy_id TEXT PRIMARY KEY,
                    state_json JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
                CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
                CREATE INDEX IF NOT EXISTS idx_orders_symbol ON orders(symbol);
                CREATE INDEX IF NOT EXISTS idx_events_type ON system_events(event_type);
                CREATE INDEX IF NOT EXISTS idx_runtime_strategy ON strategy_runtime(strategy_id, strategy_version);
            """
        with self._connect() as connection:
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            from .migrations import apply_postgres_migrations
            apply_postgres_migrations(connection)

    @staticmethod
    def _json(payload: Any) -> Any:
        if isinstance(payload, str):
            return json.loads(payload)
        return payload

    @staticmethod
    def _plain(payload: Any) -> Any:
        return json.loads(json.dumps(payload, default=str))

    def record_signal(self, signal: Any) -> bool:
        strategy_version = getattr(signal, "strategy_version", "1.0")
        payload = self._plain(signal.__dict__)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO signals(symbol,strategy_id,strategy_version,candle_timestamp,payload) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (signal.symbol, signal.strategy_id, strategy_version, signal.candle_timestamp, self._jsonb(payload)),
            )
            return cursor.rowcount == 1

    def save_trade(self, trade: Any) -> None:
        payload = self._plain(trade.__dict__)
        status = str(trade.status)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO trades(trade_id,symbol,strategy_id,strategy_version,status,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(trade_id) DO UPDATE SET "
                "status=excluded.status,payload=excluded.payload,updated_at=now()",
                (trade.trade_id, trade.symbol, trade.strategy_id, trade.strategy_version, status, self._jsonb(payload)),
            )

    def record_event(
        self, event_type: str, payload: dict[str, Any],
        symbol: str | None = None, strategy_id: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO system_events(symbol,strategy_id,event_type,payload) VALUES (%s,%s,%s,%s)",
                (symbol, strategy_id, event_type, self._jsonb(self._plain(payload))),
            )

    def trades_for(self, symbol: str, strategy_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload FROM trades WHERE symbol=%s"
        params: list[Any] = [symbol]
        if strategy_id is not None:
            query += " AND strategy_id=%s"
            params.append(strategy_id)
        with self._connect() as connection:
            return [self._json(row["payload"]) for row in connection.execute(query, params)]

    def save_order(self, order: dict[str, Any]) -> None:
        order_payload = self._plain(order)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO orders(order_id,client_order_id,trade_id,symbol,strategy_id,side,type,requested_qty,filled_qty,price,status,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(client_order_id) DO UPDATE SET order_id=excluded.order_id,"
                "status=excluded.status,filled_qty=excluded.filled_qty,payload=excluded.payload,updated_at=now()",
                (
                    order["order_id"], order["client_order_id"], order.get("trade_id"),
                    order["symbol"], order["strategy_id"], order["side"], order["type"],
                    order.get("requested_qty"), order.get("filled_qty", 0), order.get("price"),
                    order.get("status", "UNKNOWN"), self._jsonb(order_payload),
                ),
            )

    def initialize_paper_account(self, account_id: str, starting_equity: float) -> dict[str, Any]:
        if not account_id or starting_equity <= 0:
            raise ValueError("paper account requires an id and positive starting equity")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO paper_accounts(account_id,starting_equity) VALUES (%s,%s) "
                "ON CONFLICT(account_id) DO NOTHING",
                (account_id, starting_equity),
            )
        account = self.paper_account(account_id)
        if account is None:
            raise RuntimeError("paper account initialization could not be verified")
        return account

    def paper_account(self, account_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT account_id,starting_equity,realized_pnl,fees_paid,updated_at "
                "FROM paper_accounts WHERE account_id=%s",
                (account_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_paper_account(
        self, account_id: str, *, realized_delta: float, fees_delta: float,
    ) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "UPDATE paper_accounts SET realized_pnl=realized_pnl+%s,fees_paid=fees_paid+%s,"
                "updated_at=now() WHERE account_id=%s RETURNING account_id",
                (realized_delta, fees_delta, account_id),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"paper account {account_id!r} is not initialized")

    def save_position(self, position: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO positions(symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(symbol) DO UPDATE SET "
                "strategy_id=excluded.strategy_id,quantity=excluded.quantity,side=excluded.side,"
                "entry_price=excluded.entry_price,mark_price=excluded.mark_price,"
                "unrealized_pnl=excluded.unrealized_pnl,updated_at=now()",
                (
                    position["symbol"], position.get("strategy_id"), position["quantity"],
                    position["side"], position["entry_price"], position["mark_price"],
                    position["unrealized_pnl"],
                ),
            )

    def position_for(self, symbol: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl "
                "FROM positions WHERE symbol=%s",
                (symbol,),
            ).fetchone()
            return dict(row) if row else None

    def strategy_position_for(self, symbol: str, strategy_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM strategy_positions WHERE symbol=%s AND strategy_id=%s",
                (symbol, strategy_id),
            ).fetchone()
            return self._json(row["payload"]) if row else None

    def strategy_positions_for(self, symbol: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload FROM strategy_positions"
        params: tuple[Any, ...] = ()
        if symbol:
            query += " WHERE symbol=%s"
            params = (symbol,)
        with self._connect() as connection:
            return [self._json(row["payload"]) for row in connection.execute(query, params)]

    def save_strategy_position(self, position: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO strategy_positions(symbol,strategy_id,side,quantity,entry_price,mark_price,unrealized_pnl,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(symbol,strategy_id) DO UPDATE SET "
                "side=excluded.side,quantity=excluded.quantity,entry_price=excluded.entry_price,"
                "mark_price=excluded.mark_price,unrealized_pnl=excluded.unrealized_pnl,"
                "payload=excluded.payload,updated_at=now()",
                (
                    position["symbol"], position["strategy_id"], position["side"],
                    position["quantity"], position["entry_price"], position["mark_price"],
                    position["unrealized_pnl"], self._jsonb(self._plain(position)),
                ),
            )

    def delete_strategy_position(self, symbol: str, strategy_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM strategy_positions WHERE symbol=%s AND strategy_id=%s",
                (symbol, strategy_id),
            )

    def delete_position(self, symbol: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM positions WHERE symbol=%s", (symbol,))

    def commit_paper_fill(
        self, order: dict[str, Any], position: dict[str, Any] | None,
        account_id: str, *, realized_delta: float, fees_delta: float,
        strategy_position: dict[str, Any] | None = None,
    ) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "UPDATE paper_accounts SET realized_pnl=realized_pnl+%s,fees_paid=fees_paid+%s,"
                "updated_at=now() WHERE account_id=%s RETURNING account_id",
                (realized_delta, fees_delta, account_id),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"paper account {account_id!r} is not initialized")
            if position is None:
                connection.execute("DELETE FROM positions WHERE symbol=%s", (order["symbol"],))
            else:
                connection.execute(
                    "INSERT INTO positions(symbol,strategy_id,quantity,side,entry_price,mark_price,unrealized_pnl) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(symbol) DO UPDATE SET "
                    "strategy_id=excluded.strategy_id,quantity=excluded.quantity,side=excluded.side,"
                    "entry_price=excluded.entry_price,mark_price=excluded.mark_price,"
                    "unrealized_pnl=excluded.unrealized_pnl,updated_at=now()",
                    (
                        position["symbol"], position.get("strategy_id"), position["quantity"],
                        position["side"], position["entry_price"], position["mark_price"],
                        position["unrealized_pnl"],
                    ),
                )
            if strategy_position is None:
                connection.execute(
                    "DELETE FROM strategy_positions WHERE symbol=%s AND strategy_id=%s",
                    (order["symbol"], order["strategy_id"]),
                )
            else:
                connection.execute(
                    "INSERT INTO strategy_positions(symbol,strategy_id,side,quantity,entry_price,mark_price,unrealized_pnl,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(symbol,strategy_id) DO UPDATE SET "
                    "side=excluded.side,quantity=excluded.quantity,entry_price=excluded.entry_price,"
                    "mark_price=excluded.mark_price,unrealized_pnl=excluded.unrealized_pnl,"
                    "payload=excluded.payload,updated_at=now()",
                    (
                        strategy_position["symbol"], strategy_position["strategy_id"],
                        strategy_position["side"], strategy_position["quantity"],
                        strategy_position["entry_price"], strategy_position["mark_price"],
                        strategy_position["unrealized_pnl"],
                        self._jsonb(self._plain(strategy_position)),
                    ),
                )
            connection.execute(
                "INSERT INTO orders(order_id,client_order_id,trade_id,symbol,strategy_id,side,type,requested_qty,filled_qty,price,status,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(client_order_id) DO UPDATE SET order_id=excluded.order_id,"
                "trade_id=excluded.trade_id,status=excluded.status,filled_qty=excluded.filled_qty,"
                "price=excluded.price,payload=excluded.payload,updated_at=now()",
                (
                    order["order_id"], order["client_order_id"], order.get("trade_id"),
                    order["symbol"], order["strategy_id"], order["side"], order["type"],
                    order.get("requested_qty"), order.get("filled_qty"), order.get("price"),
                    order.get("status"), self._jsonb(self._plain(order)),
                ),
            )

    def reserve_order(self, order: dict[str, Any]) -> bool:
        order = dict(order)
        order.setdefault("order_id", "pending:" + order["client_order_id"])
        order.setdefault("status", "RESERVED")
        order.setdefault("filled_qty", 0)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO orders(order_id,client_order_id,trade_id,symbol,strategy_id,side,type,requested_qty,filled_qty,price,status,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(client_order_id) DO NOTHING",
                (
                    order["order_id"], order["client_order_id"], order.get("trade_id"),
                    order["symbol"], order["strategy_id"], order["side"], order["type"],
                    order.get("requested_qty"), order["filled_qty"], order.get("price"),
                    order["status"], self._jsonb(self._plain(order)),
                ),
            )
            return cursor.rowcount == 1

    def order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM orders WHERE client_order_id=%s", (client_order_id,)
            ).fetchone()
            return self._json(row["payload"]) if row else None

    def orders_for(self, symbol: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload FROM orders"
        params: tuple[Any, ...] = ()
        if symbol:
            query += " WHERE symbol=%s"
            params = (symbol,)
        with self._connect() as connection:
            return [self._json(row["payload"]) for row in connection.execute(query, params)]

    def record_ai(self, symbol: str, signal: str, confidence: float, model_version: str, payload: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO ai_predictions(symbol,signal,confidence,model_version,payload) VALUES (%s,%s,%s,%s,%s)",
                (symbol, signal, confidence, model_version, self._jsonb(self._plain(payload))),
            )

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event_type,payload,symbol,strategy_id,extract(epoch from created_at)::bigint AS created_at "
                "FROM system_events ORDER BY id DESC LIMIT %s", (limit,)
            )
            return [
                {"event_type": row["event_type"], "payload": self._json(row["payload"]),
                 "symbol": row["symbol"], "strategy_id": row["strategy_id"], "created_at": row["created_at"]}
                for row in rows
            ]

    def all_trades(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT payload FROM trades ORDER BY updated_at DESC LIMIT %s", (limit,))
            return [self._json(row["payload"]) for row in rows]

    def load_runtime_state(self, namespace: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT strategy_id,strategy_version,last_processed_timestamp,payload FROM strategy_runtime WHERE namespace=%s",
                (namespace,),
            ).fetchone()
            if row is None:
                return None
            return {**row, "payload": self._json(row["payload"])}

    def save_runtime_state(
        self, namespace: str, strategy_id: str, strategy_version: str,
        last_processed_timestamp: int | None, payload: dict[str, Any],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO strategy_runtime(namespace,strategy_id,strategy_version,last_processed_timestamp,payload) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(namespace) DO UPDATE SET "
                "strategy_id=excluded.strategy_id,strategy_version=excluded.strategy_version,"
                "last_processed_timestamp=excluded.last_processed_timestamp,payload=excluded.payload,updated_at=now()",
                (namespace, strategy_id, strategy_version, last_processed_timestamp, self._jsonb(self._plain(payload))),
            )

    def commit_signal_state(
        self, signal: Any, namespace: str, payload: dict[str, Any],
    ) -> bool:
        signal_payload = self._plain(signal.__dict__)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO signals(symbol,strategy_id,strategy_version,candle_timestamp,payload) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    signal.symbol, signal.strategy_id, signal.strategy_version,
                    signal.candle_timestamp, self._jsonb(signal_payload),
                ),
            )
            connection.execute(
                "INSERT INTO strategy_runtime(namespace,strategy_id,strategy_version,last_processed_timestamp,payload) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(namespace) DO UPDATE SET "
                "last_processed_timestamp=excluded.last_processed_timestamp,payload=excluded.payload,updated_at=now()",
                (
                    namespace, signal.strategy_id, signal.strategy_version,
                    signal.candle_timestamp, self._jsonb(self._plain(payload)),
                ),
            )
            return cursor.rowcount == 1

    def archive_obsolete_runtime_state(self, account_id: str, strategy_id: str, strategy_version: str) -> int:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT namespace,strategy_id,strategy_version,last_processed_timestamp,payload "
                "FROM strategy_runtime WHERE namespace LIKE %s AND (strategy_id != %s OR strategy_version != %s) "
                "FOR UPDATE",
                (f"strategy:%:{account_id}", strategy_id, strategy_version),
            ).fetchall()
            for row in rows:
                connection.execute(
                    "INSERT INTO strategy_runtime_archive(namespace,strategy_id,strategy_version,last_processed_timestamp,payload) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (row["namespace"], row["strategy_id"], row["strategy_version"], row["last_processed_timestamp"], row["payload"]),
                )
                connection.execute("DELETE FROM strategy_runtime WHERE namespace=%s", (row["namespace"],))
            return len(rows)

    def acquire_lease(self, account_id: str, owner: str, token: str, ttl_seconds: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "INSERT INTO account_leases(account_id,owner_instance_id,lease_token,fencing_token,expires_at,heartbeat_at) "
                "VALUES (%s,%s,%s,1,now()+(%s * interval '1 second'),now()) "
                "ON CONFLICT(account_id) DO UPDATE SET owner_instance_id=excluded.owner_instance_id,"
                "lease_token=excluded.lease_token,fencing_token=account_leases.fencing_token+1,"
                "expires_at=now()+(%s * interval '1 second'),heartbeat_at=now() "
                "WHERE account_leases.expires_at <= now() RETURNING fencing_token",
                (account_id, owner, token, ttl_seconds, ttl_seconds),
            ).fetchone()
            return {"account_id": account_id, "owner": owner, "token": token, "fencing_token": row["fencing_token"]} if row else None

    def renew_lease(self, account_id: str, owner: str, token: str, ttl_seconds: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "UPDATE account_leases SET expires_at=now()+(%s * interval '1 second'),heartbeat_at=now() "
                "WHERE account_id=%s AND owner_instance_id=%s AND lease_token=%s AND expires_at>now() RETURNING account_id",
                (ttl_seconds, account_id, owner, token),
            ).fetchone()
            return row is not None

    def owns_lease(self, account_id: str, owner: str, token: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM account_leases WHERE account_id=%s AND owner_instance_id=%s "
                "AND lease_token=%s AND expires_at>now()",
                (account_id, owner, token),
            ).fetchone() is not None

    def release_lease(self, account_id: str, owner: str, token: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "DELETE FROM account_leases WHERE account_id=%s AND owner_instance_id=%s AND lease_token=%s RETURNING account_id",
                (account_id, owner, token),
            ).fetchone()
            return row is not None

    def set_trading_flag(self, flag: str, value: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO trading_flags(flag,value) VALUES (%s,%s) "
                "ON CONFLICT(flag) DO UPDATE SET value=excluded.value,updated_at=now()",
                (flag, value),
            )

    def get_trading_flag(self, flag: str, default: str = "") -> str:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM trading_flags WHERE flag=%s", (flag,)).fetchone()
            return row["value"] if row else default

    def get_strategy_state(self, strategy_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT state_json FROM strategy_state WHERE strategy_id=%s",
                (strategy_id,),
            ).fetchone()
            return self._json(row["state_json"]) if row else None

    def set_strategy_state(self, strategy_id: str, state: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO strategy_state(strategy_id, state_json, updated_at) VALUES (%s,%s,now()) "
                "ON CONFLICT(strategy_id) DO UPDATE SET state_json=excluded.state_json, updated_at=now()",
                (strategy_id, self._jsonb(self._plain(state))),
            )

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
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO execution_metrics(strategy_id,symbol,trade_id,metric_type,amount_usdt,slippage_bps,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    strategy_id, symbol, trade_id, metric_type,
                    float(amount_usdt), slippage_bps, self._jsonb(self._plain(payload or {})),
                ),
            )

    def execution_metrics_for(
        self, *, strategy_id: str | None = None, symbol: str | None = None, limit: int = 500,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT strategy_id,symbol,trade_id,metric_type,amount_usdt,slippage_bps,payload,"
            "extract(epoch from created_at)::bigint AS created_at FROM execution_metrics"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if strategy_id:
            clauses.append("strategy_id=%s")
            params.append(strategy_id)
        if symbol:
            clauses.append("symbol=%s")
            params.append(symbol)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id DESC LIMIT %s"
        params.append(int(limit))
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
            return [
                {
                    "strategy_id": r["strategy_id"],
                    "symbol": r["symbol"],
                    "trade_id": r["trade_id"],
                    "metric_type": r["metric_type"],
                    "amount_usdt": r["amount_usdt"],
                    "slippage_bps": r["slippage_bps"],
                    "payload": self._json(r["payload"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
