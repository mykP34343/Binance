"""Persistent, exchange-independent PAPER order and position simulation."""

from __future__ import annotations

import threading
import time
from typing import Any


_OPEN_STATUSES = {"RESERVED", "NEW", "PARTIALLY_FILLED", "PENDING_NEW"}


class PaperBroker:
    is_paper_broker = True

    def __init__(
        self, store, account_id: str, starting_equity: float, *,
        fee_rate: float = 0.0005,
    ):
        if starting_equity <= 0 or fee_rate < 0:
            raise ValueError("paper balance must be positive and fee rate cannot be negative")
        self.store = store
        self.account_id = account_id
        self.fee_rate = fee_rate
        self.store.initialize_paper_account(account_id, starting_equity)
        self._lock = threading.RLock()
        self._last_candle_timestamp: int | None = None

    def create_order(self, **params: Any) -> dict[str, Any]:
        client_order_id = str(params.get("newClientOrderId") or "")
        if not client_order_id:
            raise ValueError("paper order requires a client order id")
        existing = self.store.order_by_client_id(client_order_id)
        if existing is not None:
            return self._response(existing)

        symbol = str(params["symbol"])
        side = str(params["side"]).upper()
        order_type = str(params["type"]).upper()
        quantity = float(params.get("quantity") or 0.0)
        if side not in {"BUY", "SELL"} or quantity <= 0:
            raise ValueError("paper order requires a valid side and positive quantity")
        raw = {
            "paper": True,
            "position_side": str(params.get("positionSide") or ("LONG" if side == "BUY" else "SHORT")),
            "limit_price": float(params["price"]) if params.get("price") is not None else None,
            "stop_price": float(params["stopPrice"]) if params.get("stopPrice") is not None else None,
            "close_position": str(params.get("closePosition", "")).lower() == "true",
            "is_exit": bool(params.get("isExit", False)),
            "reduce_only": bool(params.get("reduceOnly", False)),
            "working_type": params.get("workingType"),
            "paper_fills": [],
        }
        order = {
            "order_id": "paper-" + client_order_id,
            "client_order_id": client_order_id,
            "trade_id": params.get("tradeId"),
            "symbol": symbol,
            "strategy_id": str(params.get("strategyId") or "HTF_SWEEP_CISD_SAFE"),
            "side": side,
            "type": order_type,
            "requested_qty": quantity,
            "filled_qty": 0.0,
            "price": None,
            "status": "NEW",
            "raw": raw,
        }

        if order_type == "MARKET":
            fill_price = float(params.get("price") or self._latest_price(symbol) or 0)
            if fill_price <= 0:
                raise RuntimeError("paper market order has no verified candle price")
            self._fill(
                order, quantity, fill_price,
                self._last_candle_timestamp or int(time.time() * 1000),
            )
        elif order_type not in {"LIMIT", "STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            raise ValueError(f"unsupported paper order type: {order_type}")
        return self._response(order)

    def query_order(self, *, symbol: str, orderId: str, **_params: Any) -> dict[str, Any]:
        order = self._order_by_id(symbol, str(orderId))
        if order is None:
            return {"error": True, "message": f"paper order {orderId} was not found"}
        return self._response(order)

    def cancel_order(self, *, symbol: str, orderId: str, **_params: Any) -> dict[str, Any]:
        with self._lock:
            order = self._order_by_id(symbol, str(orderId))
            if order is None:
                return {"error": True, "message": f"paper order {orderId} was not found"}
            if order.get("status") in _OPEN_STATUSES:
                order["status"] = "CANCELED"
                self.store.save_order(order)
            return self._response(order)

    def open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return [
            self._response(order)
            for order in self.store.orders_for(symbol)
            if order.get("status") in _OPEN_STATUSES
        ]

    def position(self, symbol: str, side: str | None = None) -> dict[str, Any]:
        position = self.store.position_for(symbol)
        if position is None or (side and position.get("side") != side):
            return {"symbol": symbol, "positionAmt": "0"}
        quantity = float(position["quantity"])
        signed_quantity = quantity if position["side"] == "LONG" else -quantity
        notional = abs(quantity * float(position["mark_price"]))
        return {
            "symbol": symbol,
            "positionAmt": str(signed_quantity),
            "positionSide": position["side"],
            "entryPrice": str(position["entry_price"]),
            "markPrice": str(position["mark_price"]),
            "unrealizedProfit": str(position["unrealized_pnl"]),
            "leverage": 1,
            "notional": notional,
        }

    def user_trades(self, symbol: str, start_time: int) -> list[dict[str, Any]]:
        fills = []
        for order in self.store.orders_for(symbol):
            for fill in (order.get("raw") or {}).get("paper_fills", []):
                if int(fill.get("time", 0)) >= start_time:
                    fills.append(dict(fill))
        return sorted(fills, key=lambda fill: int(fill.get("time", 0)))

    def process_candle(self, candle: Any, symbol: str = "XRPUSDT") -> None:
        if not candle.closed:
            raise ValueError("paper execution only processes completed candles")
        with self._lock:
            self._last_candle_timestamp = int(candle.timestamp)
            self._mark_position(symbol, float(candle.close))
            orders = [
                order for order in self.store.orders_for(symbol)
                if order.get("status") in _OPEN_STATUSES
            ]
            for order in orders:
                if order.get("type") == "LIMIT" and self._limit_touched(order, candle):
                    self._fill(order, float(order["requested_qty"]), self._limit_fill_price(order, candle), candle.timestamp)

            position = self.store.position_for(symbol)
            if position is None:
                return

            protective = [
                order for order in self.store.orders_for(symbol)
                if order.get("status") in _OPEN_STATUSES
                and order.get("type") in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
                and (order.get("raw") or {}).get("position_side") == position["side"]
            ]
            stop_orders = [order for order in protective if order.get("type") == "STOP_MARKET"]
            triggered_stops = [
                order for order in stop_orders if self._triggered(order, candle)
            ]
            stopped_strategies: set[str] = set()
            if triggered_stops:
                for order in triggered_stops:
                    strat_id = str(order.get("strategy_id") or "HTF_SWEEP_CISD_SAFE")
                    strat_pos = self.store.strategy_position_for(symbol, strat_id)
                    agg_pos = self.store.position_for(symbol)
                    if strat_pos is None and agg_pos is not None and agg_pos.get("strategy_id") == strat_id:
                        strat_pos = agg_pos
                    if strat_pos is None:
                        continue
                    requested = (
                        float(strat_pos["quantity"])
                        if (order.get("raw") or {}).get("close_position")
                        else float(order.get("requested_qty") or 0)
                    )
                    self._fill(
                        order, min(requested, float(strat_pos["quantity"])),
                        self._trigger_fill_price(order, candle), candle.timestamp,
                    )
                    stopped_strategies.add(strat_id)

            targets = [
                order for order in protective
                if order.get("type") == "TAKE_PROFIT_MARKET"
                and str(order.get("strategy_id") or "HTF_SWEEP_CISD_SAFE") not in stopped_strategies
            ]
            direction = 1 if position["side"] == "LONG" else -1
            targets.sort(
                key=lambda order: float((order.get("raw") or {}).get("stop_price") or 0),
                reverse=direction < 0,
            )
            for order in targets:
                position = self.store.position_for(symbol)
                if position is None:
                    break
                if self._triggered(order, candle):
                    quantity = min(
                        float(order.get("requested_qty") or 0),
                        float(position["quantity"]),
                    )
                    self._fill(order, quantity, self._trigger_fill_price(order, candle), candle.timestamp)
            self._mark_position(symbol, float(candle.close))

    def account_info(self) -> dict[str, Any]:
        account = self.store.paper_account(self.account_id)
        if account is None:
            raise RuntimeError(f"paper account {self.account_id!r} is not initialized")
        positions = []
        unrealized = 0.0
        position = self.store.position_for("XRPUSDT")
        if position is not None:
            unrealized = float(position["unrealized_pnl"])
            signed_quantity = float(position["quantity"]) * (1 if position["side"] == "LONG" else -1)
            notional = abs(float(position["quantity"]) * float(position["mark_price"]))
            positions.append({
                "symbol": position["symbol"],
                "positionSide": position["side"],
                "positionAmt": str(signed_quantity),
                "quantity": float(position["quantity"]),
                "entryPrice": str(position["entry_price"]),
                "markPrice": str(position["mark_price"]),
                "unrealizedProfit": str(unrealized),
                "unrealized_pnl": unrealized,
                "leverage": 1,
                "margin": notional,
                "notional": notional,
            })
        equity = float(account["starting_equity"]) + float(account["realized_pnl"]) + unrealized
        return {
            "ok": True,
            "paper": True,
            "account_id": self.account_id,
            "can_trade": True,
            "starting_equity": float(account["starting_equity"]),
            "total_wallet_balance": str(equity),
            "available_balance": str(equity),
            "margin_balance": str(equity),
            "unrealized_pnl": str(unrealized),
            "realized_pnl": float(account["realized_pnl"]),
            "fees_paid": float(account["fees_paid"]),
            "positions": positions,
        }

    def _fill(
        self, order: dict[str, Any], quantity: float, price: float, timestamp: int,
    ) -> None:
        if quantity <= 0 or price <= 0:
            raise ValueError("paper fill quantity and price must be positive")
        raw = dict(order.get("raw") or {})
        position_side = raw.get("position_side")
        strategy_id = str(order.get("strategy_id") or "HTF_SWEEP_CISD_SAFE")
        is_exit = bool(raw.get("is_exit")) or order.get("type") in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
        position = self.store.position_for(order["symbol"])
        strategy_position = self.store.strategy_position_for(order["symbol"], strategy_id)
        gross_pnl = 0.0
        strategy_position_after_fill = None
        if is_exit:
            if strategy_position is None and position is not None and position.get("strategy_id") == strategy_id:
                strategy_position = {
                    **position,
                    "symbol": order["symbol"],
                    "strategy_id": strategy_id,
                }
            if strategy_position is None or strategy_position["side"] != position_side:
                raise RuntimeError("paper exit order has no matching virtual position")
            quantity = min(quantity, float(strategy_position["quantity"]))
            direction = 1 if position_side == "LONG" else -1
            gross_pnl = (price - float(strategy_position["entry_price"])) * quantity * direction
            remaining = float(strategy_position["quantity"]) - quantity
            if remaining > max(1e-10, float(strategy_position["quantity"]) * 1e-10):
                strategy_position_after_fill = self._strategy_position_payload(
                    order, position_side, remaining, float(strategy_position["entry_price"]), price,
                )
        else:
            if position is not None and position["side"] != position_side:
                raise RuntimeError("paper account cannot hold opposing positions for the same symbol")
            old_quantity = float(strategy_position["quantity"]) if strategy_position else 0.0
            old_entry = float(strategy_position["entry_price"]) if strategy_position else 0.0
            new_quantity = old_quantity + quantity
            average_entry = ((old_quantity * old_entry) + (quantity * price)) / new_quantity
            strategy_position_after_fill = self._strategy_position_payload(
                order, position_side, new_quantity, average_entry, price,
            )

        allocations = [
            item for item in self.store.strategy_positions_for(order["symbol"])
            if item.get("strategy_id") != strategy_id
        ]
        if strategy_position_after_fill is not None:
            allocations.append(strategy_position_after_fill)
        position_after_fill = self._aggregate_position_payload(
            order["symbol"], allocations, price,
        )
        fee = abs(price * quantity) * self.fee_rate
        fills = list(raw.get("paper_fills") or [])
        fills.append({
            "orderId": str(order["order_id"]),
            "clientOrderId": order["client_order_id"],
            "symbol": order["symbol"],
            "side": order["side"],
            "positionSide": position_side,
            "qty": str(quantity),
            "price": str(price),
            "realizedPnl": str(gross_pnl),
            "commission": str(fee),
            "time": int(timestamp),
        })
        raw["paper_fills"] = fills
        order["raw"] = raw
        previous_filled = float(order.get("filled_qty") or 0)
        order["filled_qty"] = previous_filled + quantity
        order["price"] = price
        order["status"] = (
            "FILLED"
            if order["type"] in {"MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"}
            or order["filled_qty"] + 1e-10 >= float(order.get("requested_qty") or 0)
            else "PARTIALLY_FILLED"
        )
        self.store.commit_paper_fill(
            order, position_after_fill, self.account_id,
            realized_delta=gross_pnl - fee, fees_delta=fee,
            strategy_position=strategy_position_after_fill,
        )

    def _save_position(
        self, order: dict[str, Any], side: str, quantity: float,
        entry_price: float, mark_price: float,
    ) -> None:
        self.store.save_position(
            self._position_payload(order, side, quantity, entry_price, mark_price)
        )

    @staticmethod
    def _position_payload(
        order: dict[str, Any], side: str, quantity: float,
        entry_price: float, mark_price: float,
    ) -> dict[str, Any]:
        direction = 1 if side == "LONG" else -1
        return {
            "symbol": order["symbol"],
            "strategy_id": order.get("strategy_id"),
            "quantity": quantity,
            "side": side,
            "entry_price": entry_price,
            "mark_price": mark_price,
            "unrealized_pnl": (mark_price - entry_price) * quantity * direction,
        }

    @staticmethod
    def _strategy_position_payload(
        order: dict[str, Any], side: str, quantity: float,
        entry_price: float, mark_price: float,
    ) -> dict[str, Any]:
        direction = 1 if side == "LONG" else -1
        return {
            "symbol": order["symbol"],
            "strategy_id": order.get("strategy_id") or "HTF_SWEEP_CISD_SAFE",
            "quantity": quantity,
            "side": side,
            "entry_price": entry_price,
            "mark_price": mark_price,
            "unrealized_pnl": (mark_price - entry_price) * quantity * direction,
        }

    @staticmethod
    def _aggregate_position_payload(
        symbol: str, allocations: list[dict[str, Any]], mark_price: float,
    ) -> dict[str, Any] | None:
        if not allocations:
            return None
        sides = {str(item["side"]) for item in allocations}
        if len(sides) != 1:
            raise RuntimeError("paper strategy allocations cannot oppose on one netted symbol")
        quantity = sum(float(item["quantity"]) for item in allocations)
        if quantity <= 0:
            return None
        entry_price = sum(
            float(item["quantity"]) * float(item["entry_price"])
            for item in allocations
        ) / quantity
        side = next(iter(sides))
        direction = 1 if side == "LONG" else -1
        unrealized = sum(
            (mark_price - float(item["entry_price"]))
            * float(item["quantity"]) * direction
            for item in allocations
        )
        return {
            "symbol": symbol,
            "strategy_id": allocations[0]["strategy_id"] if len(allocations) == 1 else None,
            "quantity": quantity,
            "side": side,
            "entry_price": entry_price,
            "mark_price": mark_price,
            "unrealized_pnl": unrealized,
        }

    def _mark_position(self, symbol: str, mark_price: float) -> None:
        allocations = self.store.strategy_positions_for(symbol)
        if not allocations:
            position = self.store.position_for(symbol)
            if position is not None:
                direction = 1 if position["side"] == "LONG" else -1
                position["mark_price"] = mark_price
                position["unrealized_pnl"] = (
                    mark_price - float(position["entry_price"])
                ) * float(position["quantity"]) * direction
                self.store.save_position(position)
            return
        for allocation in allocations:
            direction = 1 if allocation["side"] == "LONG" else -1
            allocation["mark_price"] = mark_price
            allocation["unrealized_pnl"] = (
                mark_price - float(allocation["entry_price"])
            ) * float(allocation["quantity"]) * direction
            self.store.save_strategy_position(allocation)
        aggregate = self._aggregate_position_payload(symbol, allocations, mark_price)
        if aggregate is not None:
            self.store.save_position(aggregate)

    def _latest_price(self, symbol: str) -> float | None:
        position = self.store.position_for(symbol)
        return float(position["mark_price"]) if position else None

    def _order_by_id(self, symbol: str, order_id: str) -> dict[str, Any] | None:
        return next(
            (
                order for order in self.store.orders_for(symbol)
                if str(order.get("order_id")) == order_id
            ),
            None,
        )

    @staticmethod
    def _response(order: dict[str, Any]) -> dict[str, Any]:
        raw = order.get("raw") or {}
        fills = raw.get("paper_fills") or []
        filled = float(order.get("filled_qty") or 0)
        avg_price = (
            sum(float(fill["price"]) * float(fill["qty"]) for fill in fills) / filled
            if filled else 0.0
        )
        response = {
            "orderId": str(order.get("order_id") or ""),
            "clientOrderId": str(order.get("client_order_id") or ""),
            "symbol": order.get("symbol"),
            "side": order.get("side"),
            "type": order.get("type"),
            "status": order.get("status", "UNKNOWN"),
            "origQty": str(order.get("requested_qty") or 0),
            "executedQty": str(filled),
            "avgPrice": str(avg_price),
            "fills": [{"qty": fill["qty"], "price": fill["price"]} for fill in fills],
            "paper": True,
        }
        response.update({
            key: raw[key]
            for key in ("position_side", "limit_price", "stop_price", "close_position", "is_exit", "working_type")
            if key in raw
        })
        response["paper_fills"] = fills
        return response

    @staticmethod
    def _limit_touched(order: dict[str, Any], candle: Any) -> bool:
        price = float((order.get("raw") or {}).get("limit_price") or 0)
        if price <= 0:
            return False
        return float(candle.low) <= price if order["side"] == "BUY" else float(candle.high) >= price

    @staticmethod
    def _limit_fill_price(order: dict[str, Any], candle: Any) -> float:
        limit = float((order.get("raw") or {})["limit_price"])
        if order["side"] == "BUY" and float(candle.open) < limit:
            return float(candle.open)
        if order["side"] == "SELL" and float(candle.open) > limit:
            return float(candle.open)
        return limit

    @staticmethod
    def _triggered(order: dict[str, Any], candle: Any) -> bool:
        trigger = float((order.get("raw") or {}).get("stop_price") or 0)
        if trigger <= 0:
            return False
        side = (order.get("raw") or {}).get("position_side")
        if order["type"] == "STOP_MARKET":
            return float(candle.low) <= trigger if side == "LONG" else float(candle.high) >= trigger
        return float(candle.high) >= trigger if side == "LONG" else float(candle.low) <= trigger

    @staticmethod
    def _trigger_fill_price(order: dict[str, Any], candle: Any) -> float:
        trigger = float((order.get("raw") or {})["stop_price"])
        side = (order.get("raw") or {}).get("position_side")
        if order["type"] == "STOP_MARKET":
            if side == "LONG" and float(candle.open) < trigger:
                return float(candle.open)
            if side == "SHORT" and float(candle.open) > trigger:
                return float(candle.open)
        else:
            if side == "LONG" and float(candle.open) > trigger:
                return float(candle.open)
            if side == "SHORT" and float(candle.open) < trigger:
                return float(candle.open)
        return trigger
