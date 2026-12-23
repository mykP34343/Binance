"""Persisted, single-symbol execution loop for the active strategy."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Any, Callable

from .config import AppConfig, TradingMode
from .exchange_precision import quantize_price, quantize_qty, validate
from .htf_sweep_cisd import (
    COMMISSION_PCT,
    PEND_EXPIRY,
    STRATEGY_ID,
    STRATEGY_VERSION,
    SYMBOL,
    TIMEFRAME,
    HtfSweepCisdStrategy,
)
from .market_data import Candle, validate_candles
from .models import Signal, Trade, TradeStatus
from .pnl_tracker import PnlTracker
from .risk import RiskEngine


BAR_MILLISECONDS = 15 * 60 * 1000


class LiveStrategyService:
    def __init__(
        self, *, config: AppConfig, store, order_manager, runtime, lease_manager,
        fetch_candles: Callable[[], list[Candle]], fetch_account: Callable[[], dict[str, Any]],
        fetch_position: Callable[[str], dict[str, Any]],
        fetch_user_trades: Callable[[str, int], list[dict[str, Any]]],
        risk_engine: RiskEngine | None = None,
    ):
        self.config = config
        self.store = store
        self.order_manager = order_manager
        self.runtime = runtime
        self.lease_manager = lease_manager
        self.fetch_candles = fetch_candles
        self.fetch_account = fetch_account
        self.fetch_position = fetch_position
        self.fetch_user_trades = fetch_user_trades
        self.paper_broker = (
            order_manager.exchange
            if config.mode is TradingMode.PAPER
            and getattr(order_manager.exchange, "is_paper_broker", False)
            else None
        )
        self.risk_engine = risk_engine or RiskEngine(config)
        self.pnl_tracker = PnlTracker(store)
        self.namespace = f"strategy:{STRATEGY_ID}:{STRATEGY_VERSION}:{config.account_id}"
        self._running = False
        self._thread = None
        self._last_error: str | None = None
        self._entries_paused = False
        self._strategy = HtfSweepCisdStrategy()
        self._execution: dict[str, Any] = {
            "pending_action": None,
            "open_trade": None,
            "consecutive_losses": 0,
            "last_trade_time": None,
        }
        self._restored = False

    def load_persisted_state(self) -> None:
        archived_count = self.store.archive_obsolete_runtime_state(
            self.config.account_id, STRATEGY_ID, STRATEGY_VERSION
        )
        if archived_count:
            self.store.record_event(
                "STRATEGY_STATE_ARCHIVED",
                {"account_id": self.config.account_id, "archived_count": archived_count},
                SYMBOL, STRATEGY_ID,
            )
        record = self.store.load_runtime_state(self.namespace)
        if record is None:
            return
        if record["strategy_id"] != STRATEGY_ID or record["strategy_version"] != STRATEGY_VERSION:
            self.store.record_event(
                "STRATEGY_STATE_VERSION_MISMATCH",
                {"namespace": self.namespace, "stored_strategy": record["strategy_id"], "stored_version": record["strategy_version"]},
                SYMBOL, STRATEGY_ID,
            )
            raise RuntimeError("runtime state version mismatch after archive")
        payload = record["payload"]
        self._strategy = HtfSweepCisdStrategy(payload.get("engine"))
        self._execution.update(payload.get("execution") or {})
        self._restored = True
        self.store.record_event(
            "STRATEGY_STATE_RESTORED",
            {"namespace": self.namespace, "last_processed_timestamp": record["last_processed_timestamp"]},
            SYMBOL, STRATEGY_ID,
        )

    def warm_up(self) -> None:
        candles = validate_candles(self.fetch_candles())
        if not candles:
            raise RuntimeError("strategy warm-up returned no completed candles")
        latest_close = candles[-1].timestamp + BAR_MILLISECONDS
        if int(time.time() * 1000) - latest_close > BAR_MILLISECONDS + self.config.data_stale_seconds * 1000:
            raise RuntimeError("latest completed candle is too stale for strategy warm-up")
        if self._execution.get("pending_action"):
            return
        cursor = self._strategy.state["last_processed_timestamp"]
        if cursor is None:
            if len(candles) < 800:
                raise RuntimeError("new strategy requires at least 800 completed 15m candles for HTF warm-up")
            for candle in candles:
                self._strategy.process(candle)
            self._strategy.state["setups_today"] = 0
            self._strategy.state["last_exit_bar"] = -99999
            self.store.save_runtime_state(
                self.namespace, STRATEGY_ID, STRATEGY_VERSION,
                self._strategy.state["last_processed_timestamp"], self._payload(),
            )
            self.store.record_event(
                "STRATEGY_WARMUP_COMPLETED",
                {"bars": len(candles), "last_processed_timestamp": self._strategy.state["last_processed_timestamp"]},
                SYMBOL, STRATEGY_ID,
            )
            return
        first_needed = cursor + BAR_MILLISECONDS
        available = [candle for candle in candles if candle.timestamp > cursor]
        if available and available[0].timestamp != first_needed:
            raise RuntimeError(
                "persisted cursor is older than available candle history; exact recovery is not possible"
            )
        for candle in available:
            self._process_candle(candle, allow_order_submission=False)
            if self._execution.get("pending_action") is not None:
                break

    def start(self) -> None:
        self._entries_paused = False
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="htf-sweep-cisd", daemon=True)
        self._thread.start()
        self.store.record_event("STRATEGY_LOOP_STARTED", {"namespace": self.namespace}, SYMBOL, STRATEGY_ID)

    def stop(self) -> None:
        if self.paper_broker is not None:
            action = self._execution.get("pending_action")
            if action and action.get("stage") == "ENTRY_PENDING":
                order = self.store.order_by_client_id(action.get("client_order_id", ""))
                if order and order.get("status") in {"RESERVED", "NEW", "PARTIALLY_FILLED", "PENDING_NEW"}:
                    self.order_manager.cancel(symbol=SYMBOL, order_id=str(order["order_id"]))
                    self._execution["pending_action"] = None
                elif order and order.get("status") in {"FILLED", "PARTIALLY_FILLED"}:
                    self._check_pending_order(action, int(time.time() * 1000))
                elif order and order.get("status") in {"CANCELED", "REJECTED", "EXPIRED"}:
                    self._execution["pending_action"] = None
            elif action and action.get("stage") == "READY":
                self._execution["pending_action"] = None
            if action is not None:
                self._persist_state()
            if self._execution.get("open_trade") or self.store.position_for(SYMBOL) is not None:
                self._entries_paused = True
                self.store.record_event(
                    "PAPER_ENTRIES_PAUSED",
                    {"reason": "operator stopped new signals; virtual position protection remains active"},
                    SYMBOL, STRATEGY_ID,
                )
                return
            self._entries_paused = True
        self._running = False
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)
        self._thread = None
        self.store.record_event("STRATEGY_LOOP_STOPPED", {"namespace": self.namespace}, SYMBOL, STRATEGY_ID)

    def status(self) -> dict[str, Any]:
        thread_running = bool(self._thread and self._thread.is_alive())
        entries_enabled = (
            not self._entries_paused
            and self.runtime.can_enter(SYMBOL)
        )
        return {
            "strategy_id": STRATEGY_ID,
            "strategy_version": STRATEGY_VERSION,
            "symbol": SYMBOL,
            "timeframe": TIMEFRAME,
            "running": thread_running,
            "entries_paused": self._entries_paused,
            "signal_processing_status": (
                "PAUSED" if thread_running and not entries_enabled else
                "ACTIVE" if thread_running else "OFF"
            ),
            "last_processed_timestamp": self._strategy.state["last_processed_timestamp"],
            "restored": self._restored,
            "pending_action": self._execution.get("pending_action"),
            "open_trade": self._execution.get("open_trade"),
            "consecutive_losses": self._execution.get("consecutive_losses", 0),
            "error": self._last_error,
        }

    def run_once(self) -> None:
        candles = validate_candles(self.fetch_candles())
        if not candles:
            raise RuntimeError("no completed market candles available")
        latest_close = candles[-1].timestamp + BAR_MILLISECONDS
        if int(time.time() * 1000) - latest_close > BAR_MILLISECONDS + self.config.data_stale_seconds * 1000:
            raise RuntimeError("latest completed candle is stale; new entries are blocked")
        cursor = self._strategy.state["last_processed_timestamp"]
        available = [candle for candle in candles if cursor is None or candle.timestamp > cursor]
        if cursor is not None and available and available[0].timestamp != cursor + BAR_MILLISECONDS:
            raise RuntimeError("market data gap prevents exact strategy resume")
        if self.paper_broker is not None:
            action = self._execution.get("pending_action")
            if action and action.get("stage") == "READY":
                self._resume_pending_action(
                    available[0].timestamp if available else candles[-1].timestamp
                )
            for candle in available:
                self.paper_broker.process_candle(candle, SYMBOL)
                self._observe_open_trade(candle.timestamp)
                self._resume_pending_action(candle.timestamp)
                if not self._entries_paused and self.runtime.can_enter(SYMBOL):
                    self._process_candle(candle, allow_order_submission=True)
                else:
                    self._process_candle(
                        candle, allow_order_submission=False, suppress_signal_execution=True,
                    )
            return
        self._observe_open_trade(candles[-1].timestamp)
        self._resume_pending_action(candles[-1].timestamp)
        if not self.runtime.can_enter(SYMBOL):
            return
        for candle in available:
            self._process_candle(candle, allow_order_submission=True)
            if self._execution.get("pending_action") is not None:
                break

    def _process_candle(
        self, candle: Candle, *, allow_order_submission: bool,
        suppress_signal_execution: bool = False,
    ) -> None:
        previous_cursor = self._strategy.state["last_processed_timestamp"]
        result = self._strategy.process(candle)
        if result is None:
            self._persist_state()
            return
        if result["kind"] == "SKIPPED":
            self.store.record_event("SIGNAL_SKIPPED", result, SYMBOL, STRATEGY_ID)
            self._persist_state()
            return
        signal = Signal(
            symbol=SYMBOL,
            strategy_id=STRATEGY_ID,
            side=result["side"],
            candle_timestamp=result["timestamp"],
            reason="HTF sweep + CISD setup",
            metadata={
                "entry_price": result["entry_price"],
                "stop_price": result["stop_price"],
                "take_profit_prices": result["take_profit_prices"],
                "risk_distance": result["risk_distance"],
                "market_entry": result["market_entry"],
                "score": result["score"],
            },
            strategy_version=STRATEGY_VERSION,
        )
        if suppress_signal_execution:
            self.store.record_event(
                "SIGNAL_BLOCKED",
                {"signal": signal.__dict__, "reason": "paper entries are paused or the runtime safety gate is closed"},
                SYMBOL, STRATEGY_ID,
            )
            self._persist_state()
            return
        if self._execution.get("open_trade") or self._execution.get("pending_action"):
            self.store.record_event(
                "SIGNAL_BLOCKED",
                {"signal": signal.__dict__, "reason": "an existing strategy trade or pending action is unresolved"},
                SYMBOL, STRATEGY_ID,
            )
            self._persist_state()
            return
        client_order_id = self._client_order_id(signal.candle_timestamp, "entry")
        trade_id = self._trade_id(signal.candle_timestamp)
        self._execution["pending_action"] = {
            "signal": signal.__dict__,
            "client_order_id": client_order_id,
            "trade_id": trade_id,
            "created_at": int(time.time() * 1000),
            "stage": "READY",
        }
        if previous_cursor is not None and signal.candle_timestamp <= previous_cursor:
            raise RuntimeError("strategy produced a signal at or before its persisted cursor")
        inserted = self.store.commit_signal_state(signal, self.namespace, self._payload())
        self.store.record_event(
            "SIGNAL_DETECTED" if inserted else "DUPLICATE_SIGNAL_BLOCKED",
            {"signal": signal.__dict__, "client_order_id": client_order_id},
            SYMBOL, STRATEGY_ID,
        )
        if not inserted:
            self._execution["pending_action"] = None
            self._persist_state()
        if inserted and allow_order_submission:
            self._resume_pending_action(candle.timestamp)

    def _resume_pending_action(self, now_timestamp: int) -> None:
        action = self._execution.get("pending_action")
        if not action:
            return
        if action.get("stage") == "ENTRY_PENDING":
            self._check_pending_order(action, now_timestamp)
            return
        if not self.runtime.can_enter(SYMBOL):
            raise RuntimeError("new orders blocked by startup, recovery, or persistent halt state")
        if self.config.mode is not TradingMode.PAPER:
            self.lease_manager.assert_owned()
        signal_data = action["signal"]
        signal = Signal(**signal_data)
        if now_timestamp - signal.candle_timestamp > PEND_EXPIRY * BAR_MILLISECONDS:
            order = self.store.order_by_client_id(action["client_order_id"])
            if order and order.get("status") in {"NEW", "PARTIALLY_FILLED", "RESERVED"}:
                self.order_manager.cancel(symbol=SYMBOL, order_id=order["order_id"])
            action["stage"] = "EXPIRED"
            self.store.record_event("PENDING_ENTRY_EXPIRED", {"client_order_id": action["client_order_id"]}, SYMBOL, STRATEGY_ID)
            self._execution["pending_action"] = None
            self._persist_state()
            return

        position = self.fetch_position(SYMBOL)
        quantity_on_exchange = self._position_quantity(position)
        if quantity_on_exchange:
            # Do not enter recovery when another registered strategy (e.g. Strategy 2) owns the position.
            other_state = (
                self.store.get_strategy_state("FRIDAY_24H_LONG")
                if hasattr(self.store, "get_strategy_state")
                else None
            )
            other_active = bool(other_state and (other_state.get("position") or {}).get("active"))
            if other_active:
                self.store.record_event(
                    "SIGNAL_BLOCKED",
                    {"client_order_id": action["client_order_id"], "reason": "symbol occupied by active FRIDAY_24H_LONG position"},
                    SYMBOL, STRATEGY_ID,
                )
                self._execution["pending_action"] = None
                self._persist_state()
                return
            self._enter_recovery("broker position exists without an acknowledged active strategy trade")
            raise RuntimeError("recovery required: unexpected broker position")
        account = self.fetch_account()
        equity = float(account.get("margin_balance") or 0)
        if not account.get("ok") or equity <= 0:
            raise RuntimeError("account equity could not be verified")
        alloc_pct = float(getattr(self.config, "strategy1_allocation_pct", 1.0))
        allocated_equity = equity * max(0.0, min(1.0, alloc_pct))
        snapshot = self.pnl_tracker.snapshot(self.config, equity=equity)
        entry_price = float(signal.metadata["entry_price"])
        stop_price = float(signal.metadata["stop_price"])
        risk = self.risk_engine.approve(
            signal, equity=allocated_equity, entry_price=entry_price, stop_price=stop_price,
            open_positions=snapshot.open_positions, daily_pnl=snapshot.daily_realized_pnl,
            daily_trades=snapshot.daily_trade_count, data_fresh=True,
            reconciliation_healthy=True,
            consecutive_losses=int(self._execution.get("consecutive_losses", 0)),
            round_trip_fee_rate=COMMISSION_PCT,
        )
        if not risk.approved:
            self.store.record_event("RISK_BLOCKED", {"trade_id": action["trade_id"], "reason": risk.reason}, SYMBOL, STRATEGY_ID)
            self._execution["pending_action"] = None
            self._persist_state()
            return
        quantity = quantize_qty(SYMBOL, risk.quantity)
        valid, reason = validate(SYMBOL, quantity, entry_price)
        if not valid:
            self.store.record_event("RISK_BLOCKED", {"trade_id": action["trade_id"], "reason": reason}, SYMBOL, STRATEGY_ID)
            self._execution["pending_action"] = None
            self._persist_state()
            return
        try:
            target_quantities = self._target_quantities(quantity, signal.metadata["take_profit_prices"])
        except RuntimeError as exc:
            self.store.record_event("RISK_BLOCKED", {"trade_id": action["trade_id"], "reason": str(exc)}, SYMBOL, STRATEGY_ID)
            self._execution["pending_action"] = None
            self._persist_state()
            return
        trade = Trade(
            trade_id=action["trade_id"], symbol=SYMBOL, strategy_id=STRATEGY_ID,
            strategy_version=STRATEGY_VERSION, status=TradeStatus.RISK_APPROVED,
            side=signal.side, signal_time=signal.candle_timestamp,
            requested_quantity=quantity, entry_price=entry_price,
            stop_price=stop_price, target_price=signal.metadata["take_profit_prices"][0],
            metadata={
                "signal": signal.__dict__, "target_quantities": target_quantities,
                "entry_client_order_id": action["client_order_id"],
            },
        )
        self.store.save_trade(trade)
        action["stage"] = "ENTRY_SUBMITTING"
        action["quantity"] = quantity
        self._persist_state()
        side = "BUY" if signal.side == "LONG" else "SELL"
        is_market = bool(signal.metadata["market_entry"])
        result = self.order_manager.submit_order(
            symbol=SYMBOL, side=side, quantity=quantity,
            order_type="MARKET" if is_market else "LIMIT",
            client_order_id=action["client_order_id"], strategy_id=STRATEGY_ID,
            price=(
                quantize_price(SYMBOL, entry_price)
                if not is_market or self.config.mode is TradingMode.PAPER else None
            ),
            time_in_force=None if is_market else "GTC",
            position_side=signal.side,
            trade_id=action["trade_id"],
        )
        self.store.record_event(
            "ENTRY_ORDER_SUBMITTED",
            {"trade_id": trade.trade_id, "client_order_id": action["client_order_id"], "order_id": result.order_id, "status": result.status},
            SYMBOL, STRATEGY_ID,
        )
        if result.status in {"FILLED", "PARTIALLY_FILLED"} and result.filled_quantity > 0:
            if result.status == "PARTIALLY_FILLED":
                self.order_manager.cancel(symbol=SYMBOL, order_id=result.order_id)
            self._activate_trade(trade, result, target_quantities, signal)
            return
        action["stage"] = "ENTRY_PENDING"
        action["order_id"] = result.order_id
        action["submitted_at"] = int(time.time() * 1000)
        self._persist_state()

    def _activate_trade(self, trade: Trade, result, target_quantities: list[float], signal: Signal) -> None:
        trade.status = TradeStatus.ENTRY_FILLED
        trade.exchange_order_id = result.order_id
        trade.filled_quantity = result.filled_quantity
        if result.average_price is not None:
            ref_entry = float(signal.metadata.get("entry_price") or result.average_price)
            if ref_entry > 0 and hasattr(self.store, "record_execution_metric"):
                sign = 1.0 if signal.side == "LONG" else -1.0
                slip_bps = (result.average_price - ref_entry) / ref_entry * 10000.0 * sign
                self.store.record_execution_metric(
                    strategy_id=STRATEGY_ID,
                    symbol=SYMBOL,
                    trade_id=trade.trade_id,
                    metric_type="SLIPPAGE",
                    slippage_bps=round(slip_bps, 4),
                    payload={"ref_price": ref_entry, "fill_price": result.average_price, "side": signal.side},
                )
            trade.entry_price = result.average_price
        try:
            if self.config.mode is not TradingMode.PAPER:
                actual_position = self._position_quantity(self.fetch_position(SYMBOL))
                if actual_position + 1e-10 < result.filled_quantity:
                    raise RuntimeError("exchange position does not confirm the reported entry fill")
                trade.status = TradeStatus.POSITION_VERIFIED
            else:
                trade.status = TradeStatus.ENTRY_FILLED
            self.store.save_trade(trade)
            side = "SELL" if signal.side == "LONG" else "BUY"
            target_quantities = self._target_quantities(
                result.filled_quantity, signal.metadata["take_profit_prices"]
            )
            stop_id = self._client_order_id(signal.candle_timestamp, "stop")
            stop_result = self.order_manager.submit_order(
                symbol=SYMBOL, side=side, quantity=result.filled_quantity,
                order_type="STOP_MARKET", client_order_id=stop_id,
                strategy_id=STRATEGY_ID,
                stop_price=quantize_price(SYMBOL, float(signal.metadata["stop_price"])),
                position_side=signal.side, close_position=True, is_exit=True,
                working_type="MARK_PRICE", trade_id=trade.trade_id,
            )
            targets = [
                quantize_price(SYMBOL, float(target))
                for target in signal.metadata["take_profit_prices"]
            ]
            target_client_ids = []
            target_order_ids = []
            for index, (target, target_quantity) in enumerate(zip(targets, target_quantities), start=1):
                target_id = self._client_order_id(signal.candle_timestamp, f"tp{index}")
                target_result = self.order_manager.submit_order(
                    symbol=SYMBOL, side=side, quantity=target_quantity,
                    order_type="TAKE_PROFIT_MARKET", client_order_id=target_id,
                    strategy_id=STRATEGY_ID, stop_price=float(target),
                    position_side=signal.side, is_exit=True, working_type="MARK_PRICE",
                    trade_id=trade.trade_id,
                )
                target_client_ids.append(target_id)
                target_order_ids.append(target_result.order_id)
            trade.status = TradeStatus.ACTIVE
            trade.metadata.update({"stop_client_order_id": stop_id, "target_client_order_ids": target_client_ids})
            self.store.save_trade(trade)
            self._execution["open_trade"] = {
                "trade_id": trade.trade_id, "signal_timestamp": signal.candle_timestamp,
                "side": signal.side, "quantity": result.filled_quantity,
                "initial_quantity": result.filled_quantity,
                "entry_price": trade.entry_price, "stop_price": trade.stop_price,
                "take_profit_prices": targets, "stop_order_id": stop_result.order_id,
                "entry_order_id": result.order_id,
                "entry_client_order_id": trade.metadata["entry_client_order_id"],
                "stop_client_order_id": stop_id,
                "target_order_ids": target_order_ids,
                "target_client_order_ids": target_client_ids,
                "protective_order_ids": [stop_result.order_id, *target_order_ids],
            }
            self._execution["pending_action"] = None
            self._execution["last_trade_time"] = signal.candle_timestamp
            self.store.record_event("PROTECTION_ORDERS_ACTIVE", self._execution["open_trade"], SYMBOL, STRATEGY_ID)
            self._persist_state()
        except Exception as exc:
            self._enter_recovery(f"protective order placement failed: {exc}")
            self.store.record_event("PROTECTION_ORDER_FAILED", {"trade_id": trade.trade_id, "error": repr(exc)}, SYMBOL, STRATEGY_ID)
            self._emergency_close(trade, signal, result.filled_quantity)
            raise

    def _target_quantities(self, quantity: float, targets: list[float]) -> list[float]:
        first = quantize_qty(SYMBOL, quantity * 0.33)
        second = quantize_qty(SYMBOL, quantity * 0.50)
        third = quantize_qty(SYMBOL, quantity - first - second)
        quantities = [first, second, third]
        if any(value <= 0 for value in quantities) or abs(sum(quantities) - quantity) > 1e-8:
            raise RuntimeError("position is too small to place all three strategy take-profit legs safely")
        for target, part in zip(targets, quantities):
            valid, reason = validate(SYMBOL, part, float(target))
            if not valid:
                raise RuntimeError(f"take-profit leg is below exchange filters: {reason}")
        return quantities

    def _emergency_close(self, trade: Trade, signal: Signal, quantity: float) -> None:
        try:
            self.order_manager.submit_order(
                symbol=SYMBOL, side="SELL" if signal.side == "LONG" else "BUY",
                quantity=quantity, order_type="MARKET",
                client_order_id=self._client_order_id(signal.candle_timestamp, "emergency"),
                strategy_id=STRATEGY_ID, position_side=signal.side,
                is_exit=True, trade_id=trade.trade_id,
            )
            if self._position_quantity(self.fetch_position(SYMBOL)) != 0:
                raise RuntimeError("emergency close was submitted but broker still reports a position")
            trade.status = TradeStatus.POSITION_ZERO_VERIFIED
            trade.error = "closed after protective-order placement failure"
            self.store.save_trade(trade)
            self._execution["open_trade"] = None
            self._execution["pending_action"] = None
            self._persist_state()
        except Exception as close_exc:
            trade.status = TradeStatus.ERROR
            trade.error = f"protective failure and emergency close failure: {close_exc}"
            self.store.save_trade(trade)
            self.runtime.halt_new_entries(trade.error)
            raise

    def _run(self) -> None:
        while self._running:
            try:
                self.run_once()
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
                logging.exception("Strategy cycle failed")
                self.store.record_event("STRATEGY_CYCLE_FAILED", {"error": repr(exc)}, SYMBOL, STRATEGY_ID)
                self.runtime.gate.disable(f"strategy cycle failed: {exc}")
                self.runtime.halt_new_entries(f"strategy cycle failed: {exc}")
                break
            time.sleep(15)

    def _persist_state(self) -> None:
        timestamp = self._strategy.state["last_processed_timestamp"]
        self.store.save_runtime_state(
            self.namespace, STRATEGY_ID, STRATEGY_VERSION, timestamp, self._payload()
        )
        self.store.record_event(
            "STRATEGY_STATE_PERSISTED",
            {"namespace": self.namespace, "last_processed_timestamp": timestamp},
            SYMBOL, STRATEGY_ID,
        )

    def _payload(self) -> dict[str, Any]:
        return {"engine": self._strategy.snapshot(), "execution": self._execution}

    def _enter_recovery(self, reason: str) -> None:
        self.runtime.gate.disable(reason)
        self.runtime.halt_new_entries(reason)
        self.store.record_event("RECOVERY_MODE_ENTERED", {"reason": reason}, SYMBOL, STRATEGY_ID)

    def _check_pending_order(self, action: dict[str, Any], now_timestamp: int) -> None:
        if self.config.mode is not TradingMode.PAPER and not self.runtime.can_enter(SYMBOL):
            return
        if self.config.mode is not TradingMode.PAPER:
            self.lease_manager.assert_owned()
        order_id = action.get("order_id")
        if not order_id:
            raise RuntimeError("pending limit entry has no persisted exchange order id")
        result = self.order_manager.verify_order(symbol=SYMBOL, order_id=str(order_id))
        signal = Signal(**action["signal"])
        if result.status in {"FILLED", "PARTIALLY_FILLED"} and result.filled_quantity > 0:
            if result.status == "PARTIALLY_FILLED":
                self.order_manager.cancel(symbol=SYMBOL, order_id=str(order_id))
            self._activate_trade(
                self._load_trade(action["trade_id"]), result, [], signal,
            )
            return
        if result.status in {"NEW", "PENDING_NEW", "PARTIALLY_FILLED"}:
            if now_timestamp - signal.candle_timestamp > PEND_EXPIRY * BAR_MILLISECONDS:
                self.order_manager.cancel(symbol=SYMBOL, order_id=str(order_id))
                self.store.record_event("PENDING_ENTRY_EXPIRED", {"order_id": order_id}, SYMBOL, STRATEGY_ID)
                self._execution["pending_action"] = None
                self._persist_state()
            return
        if result.status in {"CANCELED", "REJECTED", "EXPIRED"}:
            if result.filled_quantity > 0:
                self._activate_trade(
                    self._load_trade(action["trade_id"]), result, [],
                    Signal(**action["signal"]),
                )
                return
            self.store.record_event("PENDING_ENTRY_TERMINAL", {"order_id": order_id, "status": result.status}, SYMBOL, STRATEGY_ID)
            self._execution["pending_action"] = None
            self._persist_state()
            return
        self._enter_recovery(f"pending entry status is uncertain: {result.status}")
        raise RuntimeError(f"pending entry status is uncertain: {result.status}")

    def _load_trade(self, trade_id: str) -> Trade:
        for raw in self.store.trades_for(SYMBOL, STRATEGY_ID):
            if raw.get("trade_id") == trade_id:
                status = raw.get("status", TradeStatus.ENTRY_SUBMITTED.value)
                if isinstance(status, str):
                    try:
                        status = TradeStatus(status)
                    except ValueError:
                        status = TradeStatus.ERROR
                return Trade(**{**raw, "status": status})
        action = self._execution["pending_action"]
        signal_data = action["signal"]
        return Trade(
            trade_id=trade_id, symbol=SYMBOL, strategy_id=STRATEGY_ID,
            strategy_version=STRATEGY_VERSION, status=TradeStatus.ENTRY_SUBMITTED,
            side=signal_data["side"], signal_time=signal_data["candle_timestamp"],
            requested_quantity=float(action.get("quantity") or 0),
        )

    def _observe_open_trade(self, now_timestamp: int) -> None:
        active = self._execution.get("open_trade")
        if not active:
            return
        position = self.fetch_position(SYMBOL)
        quantity = self._position_quantity(position)
        if quantity:
            initial_quantity = float(active.get("initial_quantity") or active["quantity"])
            if quantity > initial_quantity + max(1e-8, initial_quantity * 1e-6):
                self._enter_recovery("broker position grew beyond the strategy entry quantity")
                raise RuntimeError("recovery required: broker position quantity increased")

            stop_order = self.store.order_by_client_id(active["stop_client_order_id"])
            if not stop_order or not stop_order.get("order_id"):
                self._enter_recovery("persisted protective stop is missing")
                raise RuntimeError("recovery required: protective stop is missing")
            stop_result = self.order_manager.verify_order(
                symbol=SYMBOL, order_id=str(stop_order["order_id"])
            )
            if stop_result.status not in {"NEW", "PENDING_NEW", "PARTIALLY_FILLED"}:
                self._enter_recovery(f"protective stop is unexpectedly {stop_result.status}")
                raise RuntimeError("recovery required: protective stop is not active")

            target_filled = 0.0
            for client_order_id in active.get("target_client_order_ids", []):
                target_order = self.store.order_by_client_id(client_order_id)
                if not target_order or not target_order.get("order_id"):
                    self._enter_recovery("persisted take-profit order is missing")
                    raise RuntimeError("recovery required: take-profit order is missing")
                target_result = self.order_manager.verify_order(
                    symbol=SYMBOL, order_id=str(target_order["order_id"])
                )
                if target_result.status in {"FILLED", "PARTIALLY_FILLED"}:
                    target_filled += target_result.filled_quantity
                elif target_result.status not in {"NEW", "PENDING_NEW"}:
                    self._enter_recovery(f"take-profit order is unexpectedly {target_result.status}")
                    raise RuntimeError("recovery required: take-profit order is not active")

            expected_quantity = max(0.0, initial_quantity - target_filled)
            tolerance = max(1e-8, initial_quantity * 1e-6)
            if abs(quantity - expected_quantity) > tolerance:
                self._enter_recovery("broker position does not match verified take-profit fills")
                raise RuntimeError("recovery required: position and protective fills differ")
            if abs(quantity - float(active["quantity"])) > tolerance:
                active["quantity"] = quantity
                self._execution["open_trade"] = active
                trade = self._load_trade(active["trade_id"])
                trade.filled_quantity = quantity
                self.store.save_trade(trade)
                self.store.record_event(
                    "PARTIAL_EXIT_RECONCILED",
                    {"trade_id": trade.trade_id, "remaining_quantity": quantity, "filled_take_profit_quantity": target_filled},
                    SYMBOL, STRATEGY_ID,
                )
                self._persist_state()
            return
        fills = self.fetch_user_trades(SYMBOL, int(active["signal_timestamp"]))
        protected_client_ids = set(active.get("target_client_order_ids", []))
        protected_client_ids.add(active.get("stop_client_order_id", ""))
        protected_order_ids = {str(active.get("entry_order_id") or "")}
        protected_order_ids = {
            str(order.get("order_id"))
            for order in self.store.orders_for(SYMBOL)
            if order.get("client_order_id") in protected_client_ids
            or str(order.get("order_id")) in protected_order_ids
        }
        realized = [
            item for item in fills
            if str(item.get("orderId")) in protected_order_ids
        ]
        if not realized:
            self._enter_recovery("position disappeared without verifiable strategy exit fills")
            raise RuntimeError("closed position has no verifiable strategy exit fills")
        net_pnl = sum(float(item.get("realizedPnl", 0) or 0) - float(item.get("commission", 0) or 0) for item in realized)
        trade = self._load_trade(active["trade_id"])
        trade.status = TradeStatus.CLOSED
        trade.metadata.update({
            "realized_pnl_usdt": net_pnl,
            "closed_at": int(time.time() * 1000),
            "exit_order_ids": sorted(protected_order_ids),
        })
        self.store.save_trade(trade)
        open_orders = self.order_manager.exchange.open_orders(SYMBOL)
        if not isinstance(open_orders, list):
            self._enter_recovery("could not verify outstanding protective orders after exit")
            raise RuntimeError("recovery required: protective-order cleanup is uncertain")
        open_order_ids = {str(order.get("orderId")) for order in open_orders}
        for order_id in active.get("protective_order_ids", []):
            if str(order_id) in open_order_ids:
                self.order_manager.cancel(symbol=SYMBOL, order_id=str(order_id))
        self._execution["consecutive_losses"] = self._execution.get("consecutive_losses", 0) + 1 if net_pnl < 0 else 0
        self._execution["open_trade"] = None
        self._strategy.note_exit(now_timestamp)
        self.store.record_event(
            "TRADE_CLOSED",
            {"trade_id": trade.trade_id, "realized_pnl_usdt": net_pnl, "consecutive_losses": self._execution["consecutive_losses"]},
            SYMBOL, STRATEGY_ID,
        )
        self._persist_state()

    @staticmethod
    def _position_quantity(position: dict[str, Any]) -> float:
        if not isinstance(position, dict) or position.get("error"):
            raise RuntimeError(f"broker position lookup failed: {position!r}")
        return abs(float(position.get("positionAmt", 0) or 0))

    def _client_order_id(self, timestamp: int, role: str) -> str:
        identity = f"{self.namespace}:{timestamp}:{role}"
        return "AF" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _trade_id(timestamp: int) -> str:
        return "htf-" + hashlib.sha256(f"{STRATEGY_ID}:{STRATEGY_VERSION}:{SYMBOL}:{timestamp}".encode()).hexdigest()[:24]
