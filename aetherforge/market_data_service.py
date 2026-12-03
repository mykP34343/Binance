from __future__ import annotations
import json
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable
from .market_data import Candle, validate_candles

@dataclass
class MarketHealth:
    healthy: bool
    stale_symbols: tuple[str, ...]
    last_update_ms: int
    message: str

class MarketDataService:
    def __init__(self, stale_seconds: int = 120, fetch_fn: Callable[[str, str], list[Candle]] | None = None):
        self.stale_seconds = stale_seconds
        self._fetch_fn = fetch_fn or self._fetch_rest
        self._lock = threading.RLock()
        self._candles: dict[str, dict[str, list[Candle]]] = {}
        self._last_update: dict[str, int] = {}
        self._errors: dict[str, str] = {}

    def _fetch_rest(self, symbol: str, interval: str) -> list[Candle]:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval={interval}&limit=50"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
            with urllib.request.urlopen(req, timeout=8) as r:
                raw = json.loads(r.read().decode())
            candles = []
            for k in raw:
                candles.append(Candle(timestamp=int(k[0]), open=float(k[1]), high=float(k[2]), low=float(k[3]), close=float(k[4]), volume=float(k[5]), closed=True))
            return validate_candles(candles[:-1]) if len(candles) > 1 else validate_candles(candles)
        except Exception as e:
            raise RuntimeError(f"fapi klines {symbol} {interval} failed: {e}") from e

    def refresh(self, symbol: str, intervals: list[str]) -> dict[str, list[Candle]]:
        result: dict[str, list[Candle]] = {}
        with self._lock:
            for tf in intervals:
                try:
                    candles = self._fetch_fn(symbol, tf)
                    result[tf] = candles
                    key = f"{symbol}:{tf}"
                    self._candles.setdefault(symbol, {})[tf] = candles
                    self._last_update[key] = int(time.time() * 1000)
                    self._errors.pop(key, None)
                except Exception as e:
                    self._errors[f"{symbol}:{tf}"] = str(e)
                    if symbol in self._candles and tf in self._candles[symbol]:
                        result[tf] = self._candles[symbol][tf]
        return result

    def record(self, symbol: str, interval: str, candles: list[Candle]) -> None:
        validated = validate_candles(candles)
        key = f"{symbol}:{interval}"
        with self._lock:
            self._candles.setdefault(symbol, {})[interval] = validated
            self._last_update[key] = int(time.time() * 1000)
            self._errors.pop(key, None)

    def get(self, symbol: str) -> dict[str, list[Candle]] | None:
        with self._lock:
            return dict(self._candles.get(symbol, {}))

    def is_fresh(self, symbol: str) -> bool:
        with self._lock:
            now = int(time.time() * 1000)
            for key, ts in self._last_update.items():
                if key.startswith(symbol + ":"):
                    if (now - ts) / 1000 > self.stale_seconds:
                        return False
            return bool(any(k.startswith(symbol + ":") for k in self._last_update))

    def health(self) -> MarketHealth:
        with self._lock:
            stale = []
            now = int(time.time() * 1000)
            for key, ts in self._last_update.items():
                if (now - ts) / 1000 > self.stale_seconds:
                    stale.append(key)
            healthy = len(stale) == 0 and len(self._last_update) > 0
            msg = "healthy" if healthy else ("no data yet" if not self._last_update else f"stale: {','.join(stale)}")
            last = max(self._last_update.values()) if self._last_update else 0
            return MarketHealth(healthy, tuple(stale), last, msg)

    def snapshot(self) -> dict:
        with self._lock:
            h = self.health()
            return {"healthy": h.healthy, "stale": list(h.stale_symbols), "last_update_ms": h.last_update_ms, "message": h.message, "errors": dict(self._errors)}
