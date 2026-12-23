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
        if self.mode is TradingMode.PAPER:
            return self._check_paper_symbol(symbol, strategy_id)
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

    def _check_paper_symbol(self, symbol: str, strategy_id: str) -> ReconciliationResult:
        strategy_positions = self.store.strategy_positions_for(symbol)
        if strategy_positions:
            position = self.store.strategy_position_for(symbol, strategy_id)
        else:
            position = self.store.position_for(symbol)
        local_trades = self.store.trades_for(symbol, strategy_id)
        active_statuses = {
            "ACTIVE", "POSITION_VERIFIED", "SL_VERIFIED", "TP_VERIFIED",
            "ENTRY_FILLED", "ENTRY_PARTIAL", "ENTRY_SUBMITTED", "RISK_APPROVED",
        }
        active_trades = [trade for trade in local_trades if trade.get("status") in active_statuses]
        if len(active_trades) > 1:
            return ReconciliationResult(False, (symbol,), message="multiple active paper trades exist for one strategy")
        active_trade = active_trades[0] if active_trades else None
        if position is not None and active_trade is None:
            return ReconciliationResult(False, (symbol,), message="paper position has no local active trade")

        orders = [
            order for order in self.store.orders_for(symbol)
            if order.get("strategy_id") == strategy_id
        ]
        if position is not None:
            if active_trade is None:
                return ReconciliationResult(False, (symbol,), message="paper position has no local active trade")
            trade_id = active_trade.get("trade_id")
            trade_orders = [order for order in orders if order.get("trade_id") == trade_id]
            take_profit_filled = sum(
                float(order.get("filled_qty") or 0)
                for order in trade_orders
                if order.get("type") == "TAKE_PROFIT_MARKET"
            )
            stop_filled = any(
                order.get("type") == "STOP_MARKET" and order.get("status") == "FILLED"
                for order in trade_orders
            )
            expected_quantity = (
                0.0 if stop_filled else
                max(0.0, float(active_trade.get("requested_quantity") or active_trade.get("filled_quantity") or 0) - take_profit_filled)
            )
            actual_quantity = float(position.get("quantity") or 0)
            tolerance = max(1e-8, expected_quantity * 1e-6)
            if abs(actual_quantity - expected_quantity) > tolerance:
                return ReconciliationResult(False, (symbol,), message="paper position quantity does not match virtual order fills")
            protection_required = active_trade.get("status") in {
                "POSITION_VERIFIED", "ACTIVE", "SL_VERIFIED", "TP_VERIFIED",
            }
            if actual_quantity > 0 and protection_required and not any(
                order.get("type") == "STOP_MARKET" and order.get("status") in {"NEW", "PENDING_NEW", "PARTIALLY_FILLED"}
                for order in trade_orders
            ):
                return ReconciliationResult(False, (symbol,), message="open paper position has no active protective stop")
        elif active_trade is not None:
            trade_orders = [order for order in orders if order.get("trade_id") == active_trade.get("trade_id")]
            if active_trade.get("status") in {"ACTIVE", "POSITION_VERIFIED", "SL_VERIFIED", "TP_VERIFIED"} and not any(
                order.get("type") in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
                and order.get("status") in {"FILLED", "PARTIALLY_FILLED"}
                for order in trade_orders
            ):
                return ReconciliationResult(False, (symbol,), message="active paper trade has no virtual position or confirmed exit fill")

        open_orders = [order for order in orders if order.get("status") in {"RESERVED", "NEW", "PARTIALLY_FILLED", "PENDING_NEW"}]
        valid_trade_ids = {trade.get("trade_id") for trade in active_trades}
        orphan_orders = tuple(sorted(
            str(order.get("client_order_id") or order.get("order_id") or "")
            for order in open_orders
            if order.get("trade_id") not in valid_trade_ids
        ))
        if orphan_orders:
            return ReconciliationResult(False, orphan_orders=orphan_orders, message="unlinked virtual paper orders exist")
        return ReconciliationResult(True, message="paper orders, positions, and trades are consistent")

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
