"""Exchange boundary and verified order manager. Strategies never import this module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .config import TradingMode
from .safety import LiveArmedError, assert_can_submit_live, evaluate_safety

# Re-export so callers can catch without importing safety directly.
LiveTradingDisabled = LiveArmedError


class ExchangeClient(Protocol):
    def create_order(self, **params: Any) -> dict[str, Any]: ...
    def query_order(self, **params: Any) -> dict[str, Any]: ...
    def cancel_order(self, **params: Any) -> dict[str, Any]: ...
    def position(self, symbol: str) -> dict[str, Any]: ...
    def open_orders(self, symbol: str) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class OrderResult:
    order_id: str
    status: str
    requested_quantity: float
    filled_quantity: float
    average_price: float | None
    raw: dict[str, Any]


class OrderManager:
    def __init__(self, exchange: ExchangeClient, mode: TradingMode, state_store=None, lease_manager=None):
        self.exchange = exchange
        self.mode = mode
        self.state_store = state_store
        self.lease_manager = lease_manager

    def submit_entry(self, *, symbol: str, side: str, quantity: float, client_order_id: str) -> OrderResult:
        return self.submit_order(
            symbol=symbol, side=side, quantity=quantity, order_type="MARKET",
            client_order_id=client_order_id,
        )

    def submit_order(
        self, *, symbol: str, side: str, quantity: float, order_type: str,
        client_order_id: str, strategy_id: str = "HTF_SWEEP_CISD_SAFE",
        price: float | None = None, stop_price: float | None = None,
        time_in_force: str | None = None, position_side: str | None = None,
        close_position: bool = False, is_exit: bool = False,
        working_type: str | None = None,
    ) -> OrderResult:
        if self.mode is TradingMode.PAPER:
            result = OrderResult(
                order_id="paper-" + client_order_id,
                status="FILLED",
                requested_quantity=quantity,
                filled_quantity=quantity,
                average_price=price,
                raw={"paper": True, "symbol": symbol, "side": side, "type": order_type},
            )
            self._persist_order(symbol, side, order_type, quantity, client_order_id, strategy_id, result)
            self._audit("ORDER_PAPER_SIMULATED", {
                "symbol": symbol, "side": side.upper(), "type": order_type.upper(),
                "quantity": quantity, "client_order_id": client_order_id,
            }, symbol, strategy_id)
            return result
        if self.mode is not TradingMode.PAPER:
            if self.mode is TradingMode.LIVE and not is_exit:
                assert_can_submit_live(self.mode.value)
            self._assert_lease(is_exit=is_exit)
            if self.state_store is None:
                raise RuntimeError("exchange order placement requires shared persistent order state")
        existing = self.state_store.order_by_client_id(client_order_id) if self.state_store is not None else None
        if existing is not None:
            if existing.get("status") != "RESERVED":
                self._audit("ORDER_REPLAY_SUPPRESSED", {
                    "symbol": symbol, "client_order_id": client_order_id,
                    "persisted_status": existing.get("status"),
                }, symbol, strategy_id)
                return self._result_from_persisted(existing, quantity)
            self._assert_lease(is_exit=is_exit)
            response = self.exchange.query_order(symbol=symbol, origClientOrderId=client_order_id)
            if not isinstance(response, dict) or response.get("error") or response.get("code") == -2013:
                raise RuntimeError(
                    f"order {client_order_id} has an unresolved persisted reservation; refusing to resubmit"
                )
            result = self._result(response, quantity)
            self._persist_order(symbol, side, order_type, quantity, client_order_id, strategy_id, result)
            self._audit("ORDER_RECOVERED", {
                "symbol": symbol, "client_order_id": client_order_id,
                "order_id": result.order_id, "status": result.status,
            }, symbol, strategy_id)
            return result

        params = {
            "symbol": symbol,
            "side": side.upper(),
            "type": order_type.upper(),
            "quantity": quantity,
            "newClientOrderId": client_order_id,
            "positionSide": position_side or ("LONG" if side.upper() == "BUY" else "SHORT"),
        }
        if price is not None:
            params["price"] = price
        if stop_price is not None:
            params["stopPrice"] = stop_price
        if time_in_force is not None:
            params["timeInForce"] = time_in_force
        if working_type is not None:
            params["workingType"] = working_type
        if close_position:
            params["closePosition"] = "true"
            params.pop("quantity", None)

        if self.state_store is not None:
            reserved = self.state_store.reserve_order({
                "order_id": "pending:" + client_order_id,
                "client_order_id": client_order_id,
                "symbol": symbol,
                "strategy_id": strategy_id,
                "side": side.upper(),
                "type": order_type.upper(),
                "requested_qty": quantity,
                "filled_qty": 0.0,
                "price": price,
                "status": "RESERVED",
                "payload": params,
            })
            if not reserved:
                self._audit("ORDER_DUPLICATE_BLOCKED", {
                    "symbol": symbol, "client_order_id": client_order_id,
                }, symbol, strategy_id)
                raise RuntimeError(f"order id {client_order_id} was already reserved; refusing duplicate submission")
        self._assert_lease(is_exit=is_exit)
        self._audit("ORDER_SUBMISSION_ATTEMPT", {
            "symbol": symbol, "side": side.upper(), "type": order_type.upper(),
            "quantity": quantity, "client_order_id": client_order_id,
        }, symbol, strategy_id)
        try:
            response = self.exchange.create_order(**params)
        except Exception as exc:
            self._audit("ORDER_SUBMISSION_FAILED", {
                "symbol": symbol, "client_order_id": client_order_id, "error": repr(exc),
            }, symbol, strategy_id)
            raise
        if not isinstance(response, dict) or response.get("error") or response.get("code") not in (None, 200):
            self._audit("ORDER_SUBMISSION_FAILED", {
                "symbol": symbol, "client_order_id": client_order_id, "response": response,
            }, symbol, strategy_id)
            raise RuntimeError(f"exchange rejected order {client_order_id}: {response!r}")
        result = self._result(response, quantity)
        if not result.order_id:
            self._audit("ORDER_SUBMISSION_FAILED", {
                "symbol": symbol, "client_order_id": client_order_id,
                "reason": "exchange response omitted order id",
            }, symbol, strategy_id)
            raise RuntimeError(f"exchange response omitted order id for {client_order_id}")
        self._persist_order(symbol, side, order_type, quantity, client_order_id, strategy_id, result)
        self._audit("ORDER_SUBMITTED", {
            "symbol": symbol, "client_order_id": client_order_id,
            "order_id": result.order_id, "status": result.status,
            "filled_quantity": result.filled_quantity,
        }, symbol, strategy_id)
        return result

    def _assert_lease(self, *, is_exit: bool = False) -> None:
        if self.mode is not TradingMode.PAPER:
            if self.lease_manager is None:
                raise RuntimeError("exchange order placement requires an active account lease")
            if is_exit:
                self.lease_manager.assert_lease_owned()
            else:
                self.lease_manager.assert_owned()

    def _persist_order(
        self, symbol: str, side: str, order_type: str, quantity: float,
        client_order_id: str, strategy_id: str, result: OrderResult,
    ) -> None:
        if self.state_store is None:
            return
        self.state_store.save_order({
            "order_id": result.order_id,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "strategy_id": strategy_id,
            "side": side.upper(),
            "type": order_type.upper(),
            "requested_qty": quantity,
            "filled_qty": result.filled_quantity,
            "price": result.average_price,
            "status": result.status,
            "raw": result.raw,
        })

    @staticmethod
    def _result_from_persisted(order: dict[str, Any], quantity: float) -> OrderResult:
        raw = order.get("raw") or {}
        return OrderResult(
            order_id=str(order.get("order_id", "")),
            status=str(order.get("status", "UNKNOWN")),
            requested_quantity=float(order.get("requested_qty") or quantity),
            filled_quantity=float(order.get("filled_qty") or 0),
            average_price=order.get("price"),
            raw=raw,
        )

    def verify_order(self, *, symbol: str, order_id: str) -> OrderResult:
        if self.mode is TradingMode.PAPER:
            result = OrderResult(
                order_id=order_id,
                status="FILLED",
                requested_quantity=0.0,
                filled_quantity=0.0,
                average_price=None,
                raw={"paper": True, "symbol": symbol},
            )
            self._audit("ORDER_STATUS_VERIFIED", {
                "symbol": symbol, "order_id": order_id, "status": result.status,
            })
            return result
        response = self.exchange.query_order(symbol=symbol, orderId=order_id)
        if not isinstance(response, dict) or response.get("error") or response.get("code") not in (None, 200):
            raise RuntimeError(f"could not verify exchange order {order_id}: {response!r}")
        requested = float(response.get("origQty", 0))
        result = self._result(response, requested)
        if self.state_store is not None:
            for order in self.state_store.orders_for(symbol):
                if str(order.get("order_id")) == str(order_id):
                    order["status"] = result.status
                    order["filled_qty"] = result.filled_quantity
                    order["price"] = result.average_price
                    order["raw"] = result.raw
                    self.state_store.save_order(order)
                    break
        self._audit("ORDER_STATUS_VERIFIED", {
            "symbol": symbol, "order_id": order_id, "status": result.status,
            "filled_quantity": result.filled_quantity,
        }, symbol)
        return result

    def cancel(self, *, symbol: str, order_id: str) -> dict[str, Any]:
        if self.mode is TradingMode.PAPER:
            result = {"paper": True, "symbol": symbol, "orderId": order_id, "status": "CANCELED"}
            self._audit("ORDER_CANCELLED", {"symbol": symbol, "order_id": order_id, "status": "CANCELED"}, symbol)
            return result
        if self.mode is not TradingMode.PAPER:
            self._assert_lease(is_exit=True)
        self._audit("ORDER_CANCEL_ATTEMPT", {"symbol": symbol, "order_id": order_id}, symbol)
        try:
            result = self.exchange.cancel_order(symbol=symbol, orderId=order_id)
        except Exception as exc:
            self._audit("ORDER_CANCEL_FAILED", {"symbol": symbol, "order_id": order_id, "error": repr(exc)}, symbol)
            raise
        if not isinstance(result, dict) or result.get("error") or result.get("code") not in (None, 200):
            self._audit("ORDER_CANCEL_FAILED", {"symbol": symbol, "order_id": order_id, "response": result}, symbol)
            raise RuntimeError(f"exchange could not confirm cancellation of order {order_id}: {result!r}")
        if self.state_store is not None and isinstance(result, dict) and not result.get("error"):
            for order in self.state_store.orders_for(symbol):
                if str(order.get("order_id")) == str(order_id):
                    order["status"] = result.get("status", "CANCELED")
                    order["raw"] = result
                    self.state_store.save_order(order)
                    break
        self._audit("ORDER_CANCELLED", {"symbol": symbol, "order_id": order_id, "status": result.get("status")}, symbol)
        return result

    def _audit(
        self, event_type: str, payload: dict[str, Any],
        symbol: str | None = None, strategy_id: str | None = None,
    ) -> None:
        if self.state_store is not None:
            self.state_store.record_event(event_type, payload, symbol, strategy_id)

    def safety_report(self) -> dict[str, Any]:
        report = evaluate_safety(self.mode.value)
        return {
            "live_armed": report.live_armed,
            "trading_mode": report.trading_mode,
            "live_trading_allowed": report.live_trading_allowed,
            "block_reason": report.block_reason,
        }

    @staticmethod
    def _result(response: dict[str, Any], requested: float) -> OrderResult:
        fills = response.get("fills") or []
        filled = float(response.get("executedQty", 0) or 0)
        average = None
        if fills:
            total_qty = sum(float(fill.get("qty", 0)) for fill in fills)
            average = sum(float(fill.get("price", 0)) * float(fill.get("qty", 0)) for fill in fills) / total_qty if total_qty else None
        elif filled and response.get("avgPrice"):
            average = float(response["avgPrice"])
        return OrderResult(str(response.get("orderId", "")), str(response.get("status", "UNKNOWN")), requested, filled, average, response)
