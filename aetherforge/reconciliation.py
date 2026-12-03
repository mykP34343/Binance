"""Exchange/local reconciliation and emergency controls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import TradingMode
from .execution import ExchangeClient
from .safety import assert_can_submit_live
from .store import StateStore


@dataclass(frozen=True)
class ReconciliationResult:
    healthy: bool
    orphan_positions: tuple[str, ...] = ()
    orphan_orders: tuple[str, ...] = ()
    message: str = "healthy"


class ReconciliationEngine:
    def __init__(self, exchange: ExchangeClient, store: StateStore, mode: TradingMode = TradingMode.PAPER):
        self.exchange = exchange
        self.store = store
        self.mode = mode

    def check_symbol(self, symbol: str, strategy_id: str) -> ReconciliationResult:
        try:
            exchange_position = self.exchange.position(symbol)
        except Exception as exc:  # noqa: BLE001
            return ReconciliationResult(False, message=f"exchange position lookup failed: {exc!r}")
        if not isinstance(exchange_position, (dict, list)):
            return ReconciliationResult(False, message="exchange position response has an invalid shape")
        if isinstance(exchange_position, dict) and exchange_position.get("error"):
            return ReconciliationResult(False, message=f"exchange position lookup failed: {exchange_position!r}")
        local_trades = self.store.trades_for(symbol, strategy_id)
        positions = exchange_position if isinstance(exchange_position, list) else [exchange_position]
        exchange_qty = sum(abs(float(position.get("positionAmt", 0) or 0)) for position in positions)
        active_statuses = {
            "ACTIVE", "POSITION_VERIFIED", "SL_VERIFIED", "TP_VERIFIED",
            "ENTRY_FILLED", "ENTRY_PARTIAL", "ENTRY_SUBMITTED",
        }
        local_active_trades = [trade for trade in local_trades if trade.get("status") in active_statuses]
        local_qty = sum(abs(float(trade.get("filled_quantity", 0) or 0)) for trade in local_active_trades)
        if exchange_qty > 1e-10 and not local_active_trades:
            return ReconciliationResult(False, (symbol,), message="exchange position has no local active trade")
        if exchange_qty <= 1e-10 and local_qty > 1e-10:
            return ReconciliationResult(False, (symbol,), message="local active trade has no exchange position")
        if abs(exchange_qty - local_qty) > max(1e-8, local_qty * 1e-6):
            return ReconciliationResult(False, (symbol,), message="local and exchange position quantities differ")
        try:
            broker_orders = self.exchange.open_orders(symbol)
        except Exception as exc:  # noqa: BLE001
            return ReconciliationResult(False, orphan_positions=(), message=f"exchange open-order lookup failed: {exc!r}")
        if not isinstance(broker_orders, list):
            return ReconciliationResult(False, message=f"exchange open-order response has an invalid shape: {broker_orders!r}")
        if any(isinstance(order, dict) and order.get("error") for order in broker_orders):
            return ReconciliationResult(False, message="exchange open-order lookup returned an error")
        local_orders = [
            order for order in self.store.orders_for(symbol)
            if order.get("status") in {"RESERVED", "NEW", "PARTIALLY_FILLED", "PENDING_NEW"}
        ]
        broker_ids = {
            str(order.get("clientOrderId") or order.get("origClientOrderId") or "")
            for order in broker_orders
        }
        local_ids = {str(order.get("client_order_id") or "") for order in local_orders}
        orphan_orders = tuple(sorted(broker_ids - local_ids))
        missing_orders = tuple(sorted(local_ids - broker_ids))
        if orphan_orders or missing_orders:
            return ReconciliationResult(
                False, orphan_orders=orphan_orders + missing_orders,
                message="local and exchange open orders do not match",
            )
        return ReconciliationResult(True)

    def panic_close(self, symbols: list[str]) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for symbol in symbols:
            if self.mode is TradingMode.PAPER:
                results[symbol] = {"status": "PAPER_NOOP", "reason": "paper mode does not call the exchange"}
                continue
            if self.mode is TradingMode.LIVE:
                assert_can_submit_live(self.mode.value)
            try:
                position = self.exchange.position(symbol)
            except Exception as exc:  # noqa: BLE001
                results[symbol] = {"status": "ERROR", "error": repr(exc)}
                continue
            quantity = abs(float(position.get("positionAmt", 0) or 0))
            if quantity:
                side = "SELL" if float(position.get("positionAmt", 0)) > 0 else "BUY"
                try:
                    results[symbol] = self.exchange.create_order(
                        symbol=symbol, side=side, type="MARKET", quantity=quantity, reduceOnly=True
                    )
                except Exception as exc:  # noqa: BLE001
                    results[symbol] = {"status": "ERROR", "error": repr(exc)}
            else:
                results[symbol] = {"status": "FLAT"}
        return results
