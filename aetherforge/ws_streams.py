"""Binance USD-M Futures WebSocket stream manager with graceful REST fallback."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable

LIVE_WS_BASE = "wss://fstream.binance.com/ws"
TESTNET_WS_BASE = "wss://stream.binancefuture.com/ws"


def ws_base_for_mode(mode: str) -> str:
    return TESTNET_WS_BASE if str(mode or "").upper() == "TESTNET" else LIVE_WS_BASE


def parse_kline_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized candle payload from a Binance kline WS message."""
    if not isinstance(payload, dict) or payload.get("e") != "kline":
        return None
    k = payload.get("k")
    if not isinstance(k, dict):
        return None
    return {
        "symbol": str(k.get("s") or payload.get("s") or "").upper(),
        "interval": str(k.get("i") or ""),
        "timestamp": int(k["t"]),
        "open": float(k["o"]),
        "high": float(k["h"]),
        "low": float(k["l"]),
        "close": float(k["c"]),
        "volume": float(k["v"]),
        "closed": bool(k.get("x", False)),
    }


def parse_user_data_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize Binance ORDER_TRADE_UPDATE and ACCOUNT_UPDATE events."""
    if not isinstance(payload, dict):
        return None
    event_type = payload.get("e")
    if event_type == "ORDER_TRADE_UPDATE":
        order = payload.get("o") or {}
        return {
            "event_type": event_type,
            "symbol": str(order.get("s") or "").upper(),
            "order_id": str(order.get("i") or ""),
            "client_order_id": str(order.get("c") or ""),
            "status": str(order.get("X") or ""),
            "side": str(order.get("S") or ""),
            "position_side": str(order.get("ps") or "BOTH"),
            "filled_qty": float(order.get("z") or 0.0),
            "avg_price": float(order.get("ap") or 0.0),
            "realized_pnl": float(order.get("rp") or 0.0),
            "commission": float(order.get("n") or 0.0),
            "commission_asset": str(order.get("N") or ""),
            "event_time_ms": int(payload.get("E") or 0),
        }
    if event_type == "ACCOUNT_UPDATE":
        data = payload.get("a") or {}
        return {
            "event_type": event_type,
            "reason": str(data.get("m") or ""),
            "balances": list(data.get("B") or []),
            "positions": list(data.get("P") or []),
            "event_time_ms": int(payload.get("E") or 0),
        }
    return None


class BinanceStreamManager:
    """Manages kline and user-data WebSocket streams; falls back cleanly to REST."""

    def __init__(
        self,
        *,
        mode: str = "PAPER",
        streams: list[str] | None = None,
        on_kline: Callable[[dict[str, Any]], None] | None = None,
        on_user_event: Callable[[dict[str, Any]], None] | None = None,
        on_reconnect_backfill: Callable[[], None] | None = None,
        listen_key_provider: Callable[[], str | None] | None = None,
    ):
        self.mode = str(mode or "PAPER").upper()
        self.ws_base = ws_base_for_mode(self.mode)
        self.streams = list(streams or ["xrpusdt@kline_15m", "xrpusdt@kline_1h"])
        self.on_kline = on_kline
        self.on_user_event = on_user_event
        self.on_reconnect_backfill = on_reconnect_backfill
        self.listen_key_provider = listen_key_provider
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = False
        self._last_message_ms = 0
        self._reconnect_count = 0
        self._last_error: str | None = None
        self._backend = "rest_fallback"

    def _load_ws_lib(self) -> Any | None:
        try:
            import websocket  # type: ignore[import-not-found]
            return websocket
        except ImportError:
            return None

    def start(self) -> bool:
        """Start background WS stream if supported and dependency is installed."""
        if self.mode == "PAPER":
            with self._lock:
                self._backend = "rest_fallback"
                self._last_error = "PAPER mode uses REST klines only"
            return False
        ws_lib = self._load_ws_lib()
        if ws_lib is None:
            with self._lock:
                self._backend = "rest_fallback"
                self._last_error = "websocket-client not installed; using REST polling fallback"
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._backend = "websocket"
        self._thread = threading.Thread(
            target=self._run_loop, args=(ws_lib,), name="binance-ws-streams", daemon=True
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._connected = False
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None

    def handle_message(self, raw_message: str) -> None:
        """Process one JSON message (also directly unit-testable)."""
        try:
            payload = json.loads(raw_message)
        except json.JSONDecodeError:
            return
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        with self._lock:
            self._last_message_ms = int(time.time() * 1000)
        kline = parse_kline_event(data)
        if kline is not None:
            if self.on_kline:
                self.on_kline(kline)
            return
        user_event = parse_user_data_event(data)
        if user_event is not None and self.on_user_event:
            self.on_user_event(user_event)

    def _build_url(self) -> str:
        stream_names = list(self.streams)
        if self.listen_key_provider is not None:
            key = self.listen_key_provider()
            if key:
                stream_names.append(key)
        if len(stream_names) == 1:
            return f"{self.ws_base}/{stream_names[0]}"
        combined = self.ws_base.replace("/ws", "/stream?streams=")
        return combined + "/".join(stream_names)

    def _run_loop(self, ws_lib: Any) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                url = self._build_url()
                ws = ws_lib.WebSocketApp(
                    url,
                    on_open=lambda _ws: self._on_open(),
                    on_message=lambda _ws, msg: self.handle_message(msg),
                    on_error=lambda _ws, err: self._on_error(str(err)),
                    on_close=lambda _ws, *_args: self._on_close(),
                )
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # noqa: BLE001
                self._on_error(str(exc))
            if self._stop.is_set():
                break
            with self._lock:
                self._reconnect_count += 1
            self._stop.wait(backoff)
            backoff = min(30.0, backoff * 2.0)

    def _on_open(self) -> None:
        with self._lock:
            self._connected = True
            self._last_error = None
            should_backfill = self._reconnect_count > 0
        if should_backfill and self.on_reconnect_backfill is not None:
            try:
                self.on_reconnect_backfill()
            except Exception:  # noqa: BLE001
                logging.exception("WS reconnect REST backfill failed")

    def _on_error(self, error: str) -> None:
        with self._lock:
            self._last_error = error

    def _on_close(self) -> None:
        with self._lock:
            self._connected = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now_ms = int(time.time() * 1000)
            age_ms = (now_ms - self._last_message_ms) if self._last_message_ms else None
            return {
                "backend": self._backend,
                "connected": self._connected,
                "streams": list(self.streams),
                "last_message_ms": self._last_message_ms or None,
                "message_age_ms": age_ms,
                "reconnect_count": self._reconnect_count,
                "error": self._last_error,
            }
