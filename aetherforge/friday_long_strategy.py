"""
Strategy 2: Friday 24h Long — XRPUSDT 1h runtime.

Logic:
  - Signal: 1h candle with open_time = Friday 19:00 UTC.
  - Entry: long at market after 19:00-20:00 candle closes (grace 120s).
  - Stop: exchange-side 15% stop-market (reduce-only).
  - Partial 1: at fill+1h, if hourly close > fill -> close 50% of ORIGINAL.
  - Partial 2: first hourly close >= fill*1.04 -> close 50% of ORIGINAL.
  - Exit: at fill+24h -> close remaining at market.
  - Dedup: one entry per ISO week (last_signal_week).
  - No catch-up on missed Fridays.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .config import TradingMode

STRATEGY_ID = "FRIDAY_24H_LONG"
SYMBOL = "XRPUSDT"
TIMEFRAME = "1h"
STOP_PCT = 0.15
PARTIAL_1_HOURS = 1
PARTIAL_2_PROFIT_PCT = 0.04
EXIT_HOURS = 24
CANDLE_GRACE_SECONDS = 120
HOUR_MS = 3600 * 1000


class FridayLongStrategyService:
    def __init__(
        self,
        config: Any,
        store: Any,
        order_manager: Any,
        runtime: Any,
        lease_manager: Any,
        fetch_candles_1h: Callable[[], list[Any]],
        fetch_account: Callable[[], dict[str, Any]],
        fetch_position: Callable[[str], dict[str, Any]],
        risk_engine: Any,
        round_qty: Callable[[float], float],
        now_ms_fn: Callable[[], int] | None = None,
    ):
        self._config = config
        self._store = store
        self._order_manager = order_manager
        self._runtime = runtime
        self._lease_manager = lease_manager
        self._fetch_candles_1h = fetch_candles_1h
        self._fetch_account = fetch_account
        self._fetch_position = fetch_position
        self._risk_engine = risk_engine
        self._round_qty = round_qty
        self._now_ms_fn = now_ms_fn or (lambda: int(time.time() * 1000))

        self._lock = threading.RLock()
        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._entries_paused = False
        self._error: str | None = None
        self._state: dict[str, Any] | None = None

    # ---------------------------------------------------------------- state

    def _load_state(self) -> dict[str, Any]:
        raw = self._store.get_strategy_state(STRATEGY_ID)
        if raw:
            return dict(raw)
        return {
            "strategy_id": STRATEGY_ID,
            "symbol": SYMBOL,
            "cursor_ts": None,
            "last_signal_week": None,
            "position": None,
            "entries_paused": False,
        }

    def _save_state(self) -> None:
        if self._state is not None:
            self._store.set_strategy_state(STRATEGY_ID, self._state)

    def load_persisted_state(self) -> None:
        with self._lock:
            self._state = self._load_state()
            self._entries_paused = bool(self._state.get("entries_paused"))

    def warm_up(self) -> None:
        if self._state is None:
            self.load_persisted_state()
        candles = self._fetch_candles_1h()
        if not candles:
            raise RuntimeError("S2: no completed 1h candles for warm-up")
        last_ts = getattr(candles[-1], "timestamp", None)
        stale_grace_ms = int(getattr(self._config, "data_stale_seconds", 120)) * 1000
        if last_ts:
            close_ts = int(last_ts) + HOUR_MS
            if (self._now_ms_fn() - close_ts) > (HOUR_MS + stale_grace_ms):
                raise RuntimeError("S2: 1h candle data is stale")
        with self._lock:
            assert self._state is not None
            self._state["cursor_ts"] = last_ts
            self._save_state()

    # ---------------------------------------------------------------- control

    def start(self) -> None:
        with self._lock:
            if self._state is None:
                self._state = self._load_state()
                self._entries_paused = bool(self._state.get("entries_paused"))
            if self._running and self._thread and self._thread.is_alive():
                return
            self._running = True
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="s2-friday"
            )
            self._thread.start()

    def stop(self) -> None:
        thread: threading.Thread | None = None
        with self._lock:
            self._running = False
            self._stop_event.set()
            self._entries_paused = True
            if self._state is not None:
                self._state["entries_paused"] = True
                self._save_state()
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def pause_entries(self) -> None:
        """Pause new entries while keeping open position protection active."""
        with self._lock:
            if self._state is None:
                self._state = self._load_state()
            self._entries_paused = True
            self._state["entries_paused"] = True
            self._save_state()

    def resume_entries(self) -> None:
        with self._lock:
            if self._state is None:
                self._state = self._load_state()
            self._entries_paused = False
            self._state["entries_paused"] = False
            self._save_state()

    def status(self) -> dict[str, Any]:
        with self._lock:
            pos = self._state.get("position") if self._state else None
            thread_alive = bool(self._running and self._thread and self._thread.is_alive())
            return {
                "strategy_id": STRATEGY_ID,
                "symbol": SYMBOL,
                "timeframe": TIMEFRAME,
                "running": thread_alive,
                "entries_paused": self._entries_paused,
                "error": self._error,
                "position": dict(pos) if isinstance(pos, dict) else None,
                "last_signal_week": self._state.get("last_signal_week") if self._state else None,
                "next_signal_at_ms": self._next_signal_ms(),
                "live_confirmed": bool(getattr(self._config, "strategy2_live_confirmation", False)),
                "stop_unvalidated_ack": bool(getattr(self._config, "strategy2_stop_unvalidated_ack", False)),
            }

    # ---------------------------------------------------------------- loop

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
                self._error = None
            except Exception as exc:  # noqa: BLE001
                self._error = f"tick failed: {exc}"
                try:
                    self._store.record_event(
                        "S2_TICK_FAILED", {"error": repr(exc)},
                        symbol=SYMBOL, strategy_id=STRATEGY_ID,
                    )
                except Exception:
                    pass
            # align to next minute + small offset
            now = time.time()
            wait_s = 60 - (now % 60) + 2
            self._stop_event.wait(max(5, wait_s))

    def _tick(self) -> None:
        with self._lock:
            if self._state is None:
                self._state = self._load_state()
            pos = self._state.get("position")
        if pos and pos.get("active"):
            self._manage_position(pos)
            return
        if self._entries_paused:
            return
        if not self._can_enter():
            return
        self._maybe_enter()

    def _can_enter(self) -> bool:
        if self._lease_manager is None or not self._lease_manager.active:
            return False
        gate = getattr(self._runtime, "gate", None)
        if gate is not None and not gate.snapshot().get("enabled"):
            return False
        snap = self._runtime.snapshot()
        if not snap.get("trading_enabled"):
            return False
        if snap.get("new_entries_halted"):
            return False
        if getattr(self._config, "mode", None) is TradingMode.LIVE:
            if not getattr(self._config, "strategy2_live_confirmation", False):
                return False
            if not getattr(self._config, "strategy2_stop_unvalidated_ack", False):
                return False
        return True

    # ---------------------------------------------------------------- entry

    def _maybe_enter(self) -> None:
        now_ms = self._now_ms_fn()
        candles = self._fetch_candles_1h()
        if not candles:
            return
        latest = candles[-1]
        candle_ts = getattr(latest, "timestamp", None)
        if not candle_ts:
            return
        # latest candle must be Friday 19:00 UTC and closed within grace
        if not self._is_friday_1900(int(candle_ts)):
            return
        close_ts = int(candle_ts) + HOUR_MS
        if now_ms < close_ts:
            return
        if now_ms > close_ts + CANDLE_GRACE_SECONDS * 1000:
            # grace expired -> skip this week (no catch-up)
            return
        week_key = self._week_key(int(candle_ts))
        with self._lock:
            assert self._state is not None
            if self._state.get("last_signal_week") == week_key:
                return
        self._place_entry(latest, week_key)

    @staticmethod
    def _is_friday_1900(ts_ms: int) -> bool:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        return dt.weekday() == 4 and dt.hour == 19 and dt.minute == 0

    @staticmethod
    def _week_key(ts_ms: int) -> str:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        y, w, _ = dt.isocalendar()
        return f"{y}-W{w:02d}"

    def _place_entry(self, signal_candle: Any, week_key: str) -> None:
        account = self._fetch_account()
        equity = float(account.get("total_wallet_balance") or 0)
        if equity <= 0:
            raise RuntimeError("S2: equity is 0, cannot size entry")
        alloc_pct = float(getattr(self._config, "strategy2_allocation_pct", 0.5))
        allocated = equity * alloc_pct
        ref_price = float(signal_candle.close)
        if ref_price <= 0:
            raise RuntimeError("S2: invalid signal candle close")

        stop_price_est = ref_price * (1 - STOP_PCT)
        stop_dist = ref_price - stop_price_est
        if stop_dist <= 0:
            raise RuntimeError("S2: zero stop distance")

        # size by risk per trade on the allocated equity
        risk_usdt = allocated * float(self._config.risk_per_trade)
        qty_risk = risk_usdt / stop_dist
        # cap by notional
        lev_cap = float(getattr(self._config, "strategy2_leverage_cap", 3.0))
        qty_notional = (allocated * lev_cap) / ref_price
        qty = self._round_qty(min(qty_risk, qty_notional))
        if qty <= 0:
            raise RuntimeError("S2: computed qty <= 0")

        # conflict check: avoid colliding on XRPUSDT when Strategy 1 holds an active trade in One-Way mode
        s1_trades = (
            self._store.trades_for(SYMBOL, "HTF_SWEEP_CISD_SAFE")
            if hasattr(self._store, "trades_for")
            else []
        )
        active_statuses = {"ACTIVE", "POSITION_VERIFIED", "SL_VERIFIED", "TP_VERIFIED", "ENTRY_FILLED", "ENTRY_PARTIAL", "ENTRY_SUBMITTED"}
        has_conflict = any(t.get("status") in active_statuses for t in s1_trades) and getattr(self._order_manager, "hedge_mode", None) is not True

        # combined risk check
        if self._risk_engine is not None and not self._risk_engine.approve_entry(
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            notional=qty * ref_price,
            equity=equity,
            has_conflicting_position=has_conflict,
        ):
            raise RuntimeError("S2: risk engine rejected entry")

        trade_id = f"s2-{week_key}"
        client_oid = f"s2_fri_{week_key}"
        result = self._order_manager.place_entry(
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            side="BUY",
            qty=qty,
            client_order_id=client_oid,
            price=ref_price,
            position_side="LONG",
            trade_id=trade_id,
        )
        if not result or not result.get("ok"):
            self._store.record_event(
                "S2_ENTRY_FAILED",
                {"error": (result or {}).get("error"), "week": week_key},
                symbol=SYMBOL, strategy_id=STRATEGY_ID,
            )
            return

        fill_price = float(result.get("avg_price") or ref_price)
        fill_qty = float(result.get("filled_qty") or qty)
        if fill_qty <= 0:
            raise RuntimeError("S2: entry reported fill_qty <= 0")

        actual_stop = fill_price * (1 - STOP_PCT)

        # 2) exchange-side stop (reduce-only)
        stop_res = self._order_manager.place_stop(
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            side="SELL",
            qty=fill_qty,
            stop_price=actual_stop,
            client_order_id=f"s2_stop_{week_key}",
            reduce_only=True,
            position_side="LONG",
            trade_id=trade_id,
        )
        if not stop_res or not stop_res.get("ok"):
            # emergency close if stop cannot be placed
            try:
                self._order_manager.close_position(
                    strategy_id=STRATEGY_ID,
                    symbol=SYMBOL,
                    qty=fill_qty,
                    client_order_id=f"s2_emerg_{week_key}",
                    reduce_only=True,
                    price=fill_price,
                    position_side="LONG",
                    trade_id=trade_id,
                )
            except Exception:
                pass
            self._store.record_event(
                "S2_STOP_PLACE_FAILED",
                {"error": (stop_res or {}).get("error"), "week": week_key},
                symbol=SYMBOL, strategy_id=STRATEGY_ID,
            )
            return

        persisted_stop_price = float(stop_res.get("stop_price") or actual_stop)
        fill_time_ms = int(result.get("fill_time_ms") or self._now_ms_fn())
        if ref_price > 0 and hasattr(self._store, "record_execution_metric"):
            slip_bps = (fill_price - ref_price) / ref_price * 10000.0
            self._store.record_execution_metric(
                strategy_id=STRATEGY_ID,
                symbol=SYMBOL,
                trade_id=trade_id,
                metric_type="SLIPPAGE",
                slippage_bps=round(slip_bps, 4),
                payload={"ref_price": ref_price, "fill_price": fill_price, "side": "LONG"},
            )
        with self._lock:
            assert self._state is not None
            self._state["position"] = {
                "active": True,
                "side": "LONG",
                "trade_id": trade_id,
                "entry_price": fill_price,
                "entry_time_ms": fill_time_ms,
                "original_qty": fill_qty,
                "remaining_qty": fill_qty,
                "stop_order_id": stop_res.get("order_id"),
                "stop_price": persisted_stop_price,
                "stop_qty_current": fill_qty,
                "partial_1_done": False,
                "partial_2_done": False,
                "exit_at_ms": fill_time_ms + EXIT_HOURS * HOUR_MS,
                "week_key": week_key,
            }
            self._state["last_signal_week"] = week_key
            self._save_state()
        self._store.record_event(
            "S2_ENTRY_FILLED",
            {
                "entry_price": fill_price,
                "qty": fill_qty,
                "stop_price": persisted_stop_price,
                "week": week_key,
            },
            symbol=SYMBOL, strategy_id=STRATEGY_ID,
        )

    # ---------------------------------------------------------------- exit mgmt

    def _latest_1h_candle(self) -> Any | None:
        candles = self._fetch_candles_1h()
        return candles[-1] if candles else None

    def _check_external_stop_fill(self, pos: dict[str, Any]) -> bool:
        """Detect if the protective stop filled on the broker or paper broker."""
        stop_order_id = pos.get("stop_order_id")
        if not stop_order_id or not hasattr(self._order_manager, "verify_order"):
            return False
        try:
            verified = self._order_manager.verify_order(
                symbol=SYMBOL, order_id=str(stop_order_id)
            )
        except Exception:
            return False
        if verified.status == "FILLED":
            with self._lock:
                pos["remaining_qty"] = 0.0
                pos["stop_qty_current"] = 0.0
                pos["stop_order_id"] = None
                pos["active"] = False
                self._save_state()
            self._store.record_event(
                "S2_STOP_FILLED",
                {
                    "week": pos.get("week_key"),
                    "order_id": str(stop_order_id),
                    "avg_price": verified.average_price,
                },
                symbol=SYMBOL, strategy_id=STRATEGY_ID,
            )
            return True
        return False

    def _manage_position(self, pos: dict[str, Any]) -> None:
        if self._check_external_stop_fill(pos):
            return

        now_ms = self._now_ms_fn()
        latest = self._latest_1h_candle()
        latest_close = float(latest.close) if latest is not None else None

        # 1) 24h exit takes precedence
        if now_ms >= pos["exit_at_ms"]:
            self._full_close(pos, "24h_exit", price=latest_close)
            return

        # 2) partial 2: first hourly close >= fill*1.04
        if not pos.get("partial_2_done") and latest_close is not None:
            if latest_close >= pos["entry_price"] * (1 + PARTIAL_2_PROFIT_PCT):
                if self._partial_close(pos, 0.5, "partial_2_profit_4pct", price=latest_close):
                    with self._lock:
                        pos["partial_2_done"] = True
                        self._save_state()
                    if not pos.get("active") or pos["remaining_qty"] <= 0:
                        return

        # 3) partial 1: fill + 1h, close > entry (one-shot)
        if not pos.get("partial_1_done"):
            if now_ms >= pos["entry_time_ms"] + PARTIAL_1_HOURS * HOUR_MS:
                if latest_close is not None and latest_close > pos["entry_price"]:
                    if self._partial_close(pos, 0.5, "partial_1_1h_above_entry", price=latest_close):
                        with self._lock:
                            pos["partial_1_done"] = True
                            self._save_state()
                        if not pos.get("active") or pos["remaining_qty"] <= 0:
                            return
                else:
                    # one-shot: mark done even if condition failed
                    with self._lock:
                        pos["partial_1_done"] = True
                        self._save_state()

        # 4) stop qty must match remaining
        if pos.get("active") and abs(pos["stop_qty_current"] - pos["remaining_qty"]) > 1e-9:
            self._update_stop_qty(pos)

    def _partial_close(
        self, pos: dict[str, Any], fraction_of_original: float, reason: str,
        *, price: float | None = None,
    ) -> bool:
        qty_to_close = self._round_qty(pos["original_qty"] * fraction_of_original)
        qty_to_close = min(qty_to_close, pos["remaining_qty"])
        if qty_to_close <= 0:
            return False
        client_oid = f"s2_{reason}_{pos['week_key']}"
        res = self._order_manager.close_position(
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            qty=qty_to_close,
            client_order_id=client_oid,
            reduce_only=True,
            price=price,
            position_side="LONG",
            trade_id=pos.get("trade_id"),
        )
        if not res or not res.get("ok"):
            self._store.record_event(
                "S2_PARTIAL_CLOSE_FAILED",
                {"reason": reason, "error": (res or {}).get("error")},
                symbol=SYMBOL, strategy_id=STRATEGY_ID,
            )
            return False
        filled = float(res.get("filled_qty") or qty_to_close)
        with self._lock:
            pos["remaining_qty"] = max(0.0, round(pos["remaining_qty"] - filled, 8))
            if pos["remaining_qty"] <= 1e-9:
                pos["remaining_qty"] = 0.0
                pos["active"] = False
                self._save_state()
                self._cancel_stop(pos)
            else:
                self._save_state()
        self._store.record_event(
            "S2_PARTIAL_CLOSE",
            {"reason": reason, "qty": filled, "remaining": pos["remaining_qty"]},
            symbol=SYMBOL, strategy_id=STRATEGY_ID,
        )
        return True

    def _full_close(
        self, pos: dict[str, Any], reason: str, *, price: float | None = None,
    ) -> None:
        qty = pos["remaining_qty"]
        if qty > 0:
            res = self._order_manager.close_position(
                strategy_id=STRATEGY_ID,
                symbol=SYMBOL,
                qty=qty,
                client_order_id=f"s2_{reason}_{pos['week_key']}",
                reduce_only=True,
                price=price,
                position_side="LONG",
                trade_id=pos.get("trade_id"),
            )
            if not res or not res.get("ok"):
                self._store.record_event(
                    "S2_FULL_CLOSE_FAILED",
                    {"reason": reason, "error": (res or {}).get("error")},
                    symbol=SYMBOL, strategy_id=STRATEGY_ID,
                )
                return
        self._cancel_stop(pos)
        with self._lock:
            pos["remaining_qty"] = 0.0
            pos["stop_qty_current"] = 0.0
            pos["active"] = False
            self._save_state()
        self._store.record_event(
            "S2_FULL_CLOSE", {"reason": reason},
            symbol=SYMBOL, strategy_id=STRATEGY_ID,
        )

    def _cancel_stop(self, pos: dict[str, Any]) -> None:
        if not pos.get("stop_order_id"):
            return
        try:
            self._order_manager.cancel_order(
                strategy_id=STRATEGY_ID,
                symbol=SYMBOL,
                order_id=pos["stop_order_id"],
            )
            with self._lock:
                pos["stop_order_id"] = None
                self._save_state()
        except Exception as exc:  # noqa: BLE001
            self._store.record_event(
                "S2_STOP_CANCEL_FAILED", {"error": repr(exc)},
                symbol=SYMBOL, strategy_id=STRATEGY_ID,
            )

    def _update_stop_qty(self, pos: dict[str, Any]) -> None:
        if pos.get("stop_order_id"):
            try:
                self._order_manager.cancel_order(
                    strategy_id=STRATEGY_ID,
                    symbol=SYMBOL,
                    order_id=pos["stop_order_id"],
                )
            except Exception:
                pass
        new_qty = self._round_qty(pos["remaining_qty"])
        if new_qty <= 0:
            with self._lock:
                pos["stop_order_id"] = None
                pos["stop_qty_current"] = 0.0
                self._save_state()
            return
        res = self._order_manager.place_stop(
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            side="SELL",
            qty=new_qty,
            stop_price=pos["stop_price"],
            client_order_id=f"s2_stop_r_{pos['week_key']}_{int(round(new_qty * 10000))}",
            reduce_only=True,
            position_side="LONG",
            trade_id=pos.get("trade_id"),
        )
        if res and res.get("ok"):
            with self._lock:
                pos["stop_order_id"] = res.get("order_id")
                pos["stop_qty_current"] = new_qty
                self._save_state()

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _next_signal_ms() -> int:
        now = datetime.now(timezone.utc)
        days_ahead = (4 - now.weekday()) % 7
        # signal entry time = Friday 20:00 UTC (candle close)
        candidate = (now + timedelta(days=days_ahead)).replace(
            hour=20, minute=0, second=0, microsecond=0
        )
        if candidate <= now:
            candidate += timedelta(days=7)
        return int(candidate.timestamp() * 1000)
