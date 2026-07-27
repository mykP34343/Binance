"""Guarded live runner for the local Fibonacci 0 / 50 / 100 strategy.

The runner mirrors the existing backtest: after two closed 15-minute candles in
the same direction, it enters at the opening of the next candle.  It uses the
two-candle high/low for the Fibonacci levels, sends a market entry, then places
exchange-side stop-loss and take-profit orders for the selected hedge leg.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Callable


ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "fibonacci_live_bot_state.json"
SYMBOL = "BTCUSDT"
INTERVAL = "15m"

def config_value(name: str, default: str) -> str:
    """Read a local .env setting without placing secrets in process output."""
    value = os.getenv(name, "")
    if value:
        return value.strip().strip('"').strip("'")
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, candidate = line.split("=", 1)
                if key.strip() == name:
                    return candidate.strip().strip('"').strip("'")
    return default


MARGIN_USDT = Decimal(config_value("FIB_MARGIN_USDT", "1"))
LEVERAGE = int(config_value("FIB_LEVERAGE", "20"))


@dataclass
class BotState:
    running: bool = False
    status: str = "Stopped"
    last_signal_candle: int | None = None
    last_action: str = "No action taken"
    updated_at: int = 0
    error: str | None = None


class FibonacciLiveBot:
    def __init__(self, signed_request: Callable, live_enabled: Callable[[], bool]):
        self.signed_request = signed_request
        self.live_enabled = live_enabled
        self.state = BotState()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_state()

    def snapshot(self) -> dict:
        with self._lock:
            return {**asdict(self.state), "symbol": SYMBOL, "interval": INTERVAL,
                    "margin_usdt": str(MARGIN_USDT), "leverage": LEVERAGE,
                    "live_enabled": self.live_enabled()}

    def start(self) -> dict:
        try:
            from server import set_env_flag
            set_env_flag("ENABLE_LIVE_TRADING", True)
            set_env_flag("ENABLE_ALL_STRATEGIES", True)
        except Exception:
            pass
        with self._lock:
            if self.state.running:
                return {"ok": False, "message": "Fibonacci bot is already running."}
            self.state.running = True
            self.state.status = "Starting"
            self.state.error = None
            self._stop_event.clear()
            self._save_state()
            self._thread = threading.Thread(target=self._run, name="fibonacci-live-bot", daemon=True)
            self._thread.start()
        return {"ok": True, "message": "Fibonacci bot started. It will evaluate only closed 15m candles."}

    def stop(self) -> dict:
        self._stop_event.set()
        with self._lock:
            self.state.running = False
            self.state.status = "Stopped"
            self.state.last_action = "Bot stopped. Existing positions and their protective orders were left untouched."
            self.state.updated_at = int(time.time() * 1000)
            self._save_state()
        return {"ok": True, "message": self.state.last_action}

    def _run(self) -> None:
        try:
            self._configure_account()
            with self._lock:
                self.state.status = "Monitoring closed 15m candles"
                self.state.updated_at = int(time.time() * 1000)
                self._save_state()
            while not self._stop_event.wait(5):
                try:
                    self._evaluate_once()
                except Exception as eval_exc:
                    with self._lock:
                        self.state.last_action = f"Monitoring warning: {eval_exc}"
                        self.state.updated_at = int(time.time() * 1000)
                        self._save_state()
        except Exception as exc:
            with self._lock:
                self.state.status = "Stopped after error"
                self.state.error = str(exc)
                self.state.running = False
                self.state.updated_at = int(time.time() * 1000)
                self._save_state()

    def _configure_account(self) -> None:
        hedge = self.signed_request("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "true"})
        if hedge.get("code") not in (None, 200) and hedge.get("code") != -4059:
            raise RuntimeError(hedge.get("msg", "Unable to enable hedge mode"))
        leverage = self.signed_request("POST", "/fapi/v1/leverage", {"symbol": SYMBOL, "leverage": str(LEVERAGE)})
        if leverage.get("code") not in (None, 200):
            raise RuntimeError(leverage.get("msg", "Unable to set leverage"))

    def _evaluate_once(self) -> None:
        candles = self._public_json(f"/fapi/v1/klines?symbol={SYMBOL}&interval={INTERVAL}&limit=4")
        if not isinstance(candles, list) or len(candles) < 3:
            raise RuntimeError("Could not retrieve 15m BTCUSDT candles")
        previous, latest_closed = candles[-3], candles[-2]
        candle_open_time = int(latest_closed[0])
        with self._lock:
            if self.state.last_signal_candle == candle_open_time:
                return

        # The original backtest enters on the next candle after two same-colour closed candles.
        prev_open, prev_close = Decimal(previous[1]), Decimal(previous[4])
        last_open, last_close = Decimal(latest_closed[1]), Decimal(latest_closed[4])
        direction = "LONG" if prev_close < prev_open and last_close < last_open else "SHORT" if prev_close > prev_open and last_close > last_open else None
        with self._lock:
            self.state.last_signal_candle = candle_open_time
            self.state.updated_at = int(time.time() * 1000)
            self._save_state()
        if not direction:
            self._set_action("No Fibonacci signal on the latest closed candle pair.")
            return
        if self._has_open_position_or_orders():
            self._set_action("Signal ignored: BTCUSDT already has an open position or open order.")
            return

        swing_low = min(Decimal(previous[3]), Decimal(latest_closed[3]))
        swing_high = max(Decimal(previous[2]), Decimal(latest_closed[2]))
        stop = swing_low if direction == "LONG" else swing_high
        target = swing_high if direction == "LONG" else swing_low
        premium = self._public_json(f"/fapi/v1/premiumIndex?symbol={SYMBOL}")
        mark = Decimal(str(premium["markPrice"]))
        if (direction == "LONG" and not stop < mark < target) or (direction == "SHORT" and not target < mark < stop):
            self._set_action("Signal ignored: current price is outside the strategy SL/TP range.")
            return
        qty, tick = self._quantity_and_tick(mark)
        if qty <= 0:
            raise RuntimeError("Calculated quantity is below Binance's BTCUSDT minimum")
        entry_side = "BUY" if direction == "LONG" else "SELL"
        entry = self.signed_request("POST", "/fapi/v1/order", {
            "symbol": SYMBOL, "side": entry_side, "positionSide": direction, "type": "MARKET",
            "quantity": self._fmt(qty), "newOrderRespType": "RESULT",
        })
        if entry.get("code") not in (None, 200) or entry.get("status") not in {"FILLED", "NEW"}:
            raise RuntimeError(entry.get("msg", "Market entry was rejected"))
        close_side = "SELL" if direction == "LONG" else "BUY"
        try:
            for order_type, trigger in (("STOP_MARKET", stop), ("TAKE_PROFIT_MARKET", target)):
                result = self.signed_request("POST", "/fapi/v1/order", {
                    "symbol": SYMBOL, "side": close_side, "positionSide": direction, "type": order_type,
                    "stopPrice": self._fmt(self._round_price(trigger, tick, direction, order_type)),
                    "closePosition": "true", "workingType": "MARK_PRICE",
                })
                if result.get("code") not in (None, 200):
                    raise RuntimeError(f"{order_type} failed: {result.get('msg', result)}")
        except Exception as exc:
            # Never leave a newly opened bot position unprotected after an order-placement failure.
            self.signed_request("POST", "/fapi/v1/order", {
                "symbol": SYMBOL, "side": close_side, "positionSide": direction, "type": "MARKET",
                "quantity": self._fmt(qty), "reduceOnly": "true",
            })
            raise RuntimeError(f"Entry was immediately closed because protective orders failed: {exc}") from exc
        self._set_action(f"{direction} entered with {self._fmt(qty)} BTC; exchange SL and TP orders placed.")

    def _has_open_position_or_orders(self) -> bool:
        positions = self.signed_request("GET", "/fapi/v3/positionRisk", {"symbol": SYMBOL})
        if isinstance(positions, list) and any(Decimal(str(p.get("positionAmt", "0"))) != 0 for p in positions):
            return True
        orders = self.signed_request("GET", "/fapi/v1/openOrders", {"symbol": SYMBOL})
        return isinstance(orders, list) and len(orders) > 0

    def _quantity_and_tick(self, mark: Decimal) -> tuple[Decimal, Decimal]:
        info = self._public_json(f"/fapi/v1/exchangeInfo?symbol={SYMBOL}")
        symbol = next((s for s in info.get("symbols", []) if s.get("symbol") == SYMBOL), None)
        if not symbol:
            raise RuntimeError("BTCUSDT exchange information is unavailable")
        filters = {f["filterType"]: f for f in symbol.get("filters", [])}
        lot = filters.get("MARKET_LOT_SIZE") or filters.get("LOT_SIZE")
        step, minimum = Decimal(lot["stepSize"]), Decimal(lot["minQty"])
        notional = MARGIN_USDT * Decimal(LEVERAGE)
        calculated_qty = (notional / mark / step).to_integral_value(rounding=ROUND_DOWN) * step
        qty = max(minimum, calculated_qty)
        return qty, Decimal(filters["PRICE_FILTER"]["tickSize"])

    @staticmethod
    def _round_price(price: Decimal, tick: Decimal, direction: str, order_type: str) -> Decimal:
        # Round triggers away from the current price, so protective orders never trigger prematurely.
        round_up = (direction == "LONG" and order_type == "TAKE_PROFIT_MARKET") or (direction == "SHORT" and order_type == "STOP_MARKET")
        return (price / tick).to_integral_value(rounding=ROUND_UP if round_up else ROUND_DOWN) * tick

    def _public_json(self, path: str) -> dict | list:
        with urllib.request.urlopen(f"https://fapi.binance.com{path}", timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def _set_action(self, message: str) -> None:
        with self._lock:
            self.state.last_action = message
            self.state.error = None
            self.state.updated_at = int(time.time() * 1000)
            self._save_state()

    def _load_state(self) -> None:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.state.last_signal_candle = data.get("last_signal_candle")
            self.state.last_action = data.get("last_action", self.state.last_action)
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    def _save_state(self) -> None:
        STATE_FILE.write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")

    @staticmethod
    def _fmt(value: Decimal) -> str:
        return format(value.normalize(), "f")
