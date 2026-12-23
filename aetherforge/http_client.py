"""Resilient Binance Futures HTTP client with clock sync, rate limits, and env caching."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

LIVE_BASE_URL = "https://fapi.binance.com"
TESTNET_BASE_URL = "https://testnet.binancefuture.com"
DEFAULT_RECV_WINDOW_MS = 5000


def base_url_for_mode(mode: str) -> str:
    return TESTNET_BASE_URL if str(mode or "").upper() == "TESTNET" else LIVE_BASE_URL


class EnvCache:
    """Thread-safe mtime-cached .env reader (avoids disk reads per API call)."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.RLock()
        self._mtime_ns: int | None = None
        self._data: dict[str, str] = {}

    def read(self) -> dict[str, str]:
        with self._lock:
            if not self._path.exists():
                self._mtime_ns = None
                self._data = {}
                return {}
            stat = self._path.stat()
            if self._mtime_ns == stat.st_mtime_ns:
                return dict(self._data)
            parsed: dict[str, str] = {}
            for line in self._path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                key, value = stripped.split("=", 1)
                parsed[key.strip()] = value.strip().strip('"').strip("'")
            self._mtime_ns = stat.st_mtime_ns
            self._data = parsed
            return dict(parsed)

    def invalidate(self) -> None:
        with self._lock:
            self._mtime_ns = None


class ExchangeClock:
    """Tracks local-vs-Binance server clock offset via /fapi/v1/time."""

    def __init__(self, base_url: str = LIVE_BASE_URL, *, max_drift_ms: int = 2000):
        self.base_url = base_url.rstrip("/")
        self.max_drift_ms = max_drift_ms
        self._lock = threading.RLock()
        self._offset_ms = 0
        self._last_sync_ms = 0
        self._last_error: str | None = None

    def sync(self, timeout: float = 5.0) -> int:
        url = f"{self.base_url}/fapi/v1/time"
        req = urllib.request.Request(url, headers={"User-Agent": "AetherForge/1.0"})
        t0 = int(time.time() * 1000)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            t1 = int(time.time() * 1000)
            server_ms = int(payload["serverTime"])
            midpoint = (t0 + t1) // 2
            offset = server_ms - midpoint
            with self._lock:
                self._offset_ms = offset
                self._last_sync_ms = t1
                self._last_error = None
            return offset
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._last_error = str(exc)
            raise

    def now_ms(self) -> int:
        with self._lock:
            return int(time.time() * 1000) + self._offset_ms

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            synced = self._last_sync_ms > 0
            age_ms = (int(time.time() * 1000) - self._last_sync_ms) if synced else None
            return {
                "synced": synced,
                "offset_ms": self._offset_ms,
                "max_drift_ms": self.max_drift_ms,
                "within_limit": abs(self._offset_ms) <= self.max_drift_ms,
                "last_sync_ms": self._last_sync_ms or None,
                "age_ms": age_ms,
                "error": self._last_error,
            }


class BinanceRateLimiter:
    """Tracks Binance API weight usage, 429/418 cooldowns, and a simple circuit breaker."""

    def __init__(
        self,
        *,
        weight_limit_1m: int = 2400,
        soft_cap_ratio: float = 0.85,
        breaker_threshold: int = 5,
        breaker_cooldown_s: float = 30.0,
    ):
        self.weight_limit_1m = weight_limit_1m
        self.soft_cap_ratio = soft_cap_ratio
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown_s = breaker_cooldown_s
        self._lock = threading.RLock()
        self._used_weight_1m = 0
        self._cooldown_until = 0.0
        self._consecutive_errors = 0
        self._breaker_open_until = 0.0
        self._last_status_code: int | None = None

    def can_request(self) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            if now < self._breaker_open_until:
                return False, f"circuit breaker open for {self._breaker_open_until - now:.1f}s"
            if now < self._cooldown_until:
                return False, f"rate-limit cooldown for {self._cooldown_until - now:.1f}s"
            if self._used_weight_1m >= int(self.weight_limit_1m * self.soft_cap_ratio):
                return False, f"used weight {self._used_weight_1m}/{self.weight_limit_1m} near limit"
            return True, "ok"

    def record_response(self, status_code: int, headers: Any = None) -> None:
        now = time.monotonic()
        with self._lock:
            self._last_status_code = status_code
            if headers is not None:
                raw_weight = headers.get("X-MBX-USED-WEIGHT-1M") or headers.get("x-mbx-used-weight-1m")
                if raw_weight is not None:
                    try:
                        self._used_weight_1m = int(raw_weight)
                    except ValueError:
                        pass
                retry_after = headers.get("Retry-After") or headers.get("retry-after")
                if status_code in (418, 429):
                    wait_s = 60.0 if status_code == 418 else 10.0
                    if retry_after is not None:
                        try:
                            wait_s = max(1.0, float(retry_after))
                        except ValueError:
                            pass
                    self._cooldown_until = max(self._cooldown_until, now + wait_s)
            if 200 <= status_code < 400:
                self._consecutive_errors = 0
            elif status_code >= 500 or status_code in (418, 429):
                self._consecutive_errors += 1
                if self._consecutive_errors >= self.breaker_threshold:
                    self._breaker_open_until = max(self._breaker_open_until, now + self.breaker_cooldown_s)

    def record_transport_error(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._consecutive_errors += 1
            if self._consecutive_errors >= self.breaker_threshold:
                self._breaker_open_until = max(self._breaker_open_until, now + self.breaker_cooldown_s)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "used_weight_1m": self._used_weight_1m,
                "weight_limit_1m": self.weight_limit_1m,
                "cooldown_remaining_s": round(max(0.0, self._cooldown_until - now), 2),
                "breaker_open": now < self._breaker_open_until,
                "breaker_remaining_s": round(max(0.0, self._breaker_open_until - now), 2),
                "consecutive_errors": self._consecutive_errors,
                "last_status_code": self._last_status_code,
            }


class BinanceHttpClient:
    """Signed/public HTTP client with tight recvWindow, clock sync, and retries for idempotent GETs."""

    def __init__(
        self,
        *,
        base_url: str = LIVE_BASE_URL,
        clock: ExchangeClock | None = None,
        rate_limiter: BinanceRateLimiter | None = None,
        recv_window_ms: int = DEFAULT_RECV_WINDOW_MS,
        on_metric: Callable[[str, float], None] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.clock = clock or ExchangeClock(self.base_url)
        self.rate_limiter = rate_limiter or BinanceRateLimiter()
        self.recv_window_ms = max(1000, min(int(recv_window_ms), 60000))
        self._on_metric = on_metric

    def set_base_url(self, base_url: str) -> None:
        cleaned = base_url.rstrip("/")
        self.base_url = cleaned
        self.clock.base_url = cleaned

    def public_get(self, endpoint: str, params: dict[str, Any] | None = None, *, timeout: float = 8.0, retries: int = 2) -> Any:
        query = urllib.parse.urlencode(params or {})
        url = f"{self.base_url}{endpoint}" + (f"?{query}" if query else "")
        return self._execute("GET", url, headers={"User-Agent": "AetherForge/1.0"}, timeout=timeout, retries=retries)

    def signed_request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None,
        *,
        api_key: str,
        api_secret: str,
        timeout: float = 6.0,
    ) -> Any:
        if not api_key or not api_secret:
            return {"error": True, "message": "BINANCE_API_KEY and BINANCE_API_SECRET not set in .env"}
        if not self.clock.snapshot()["synced"]:
            try:
                self.clock.sync(timeout=3.0)
            except Exception:
                pass
        method_up = method.upper()
        signed = dict(params or {})
        signed["timestamp"] = str(self.clock.now_ms())
        signed["recvWindow"] = str(self.recv_window_ms)
        query_string = urllib.parse.urlencode(signed)
        signature = hmac.new(api_secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"{self.base_url}{endpoint}?{query_string}&signature={signature}"
        headers = {"X-MBX-APIKEY": api_key, "User-Agent": "AetherForge/1.0"}
        # Never blind-retry non-idempotent POST/DELETE mutations.
        retries = 2 if method_up == "GET" else 0
        response = self._execute(method_up, url, headers=headers, timeout=timeout, retries=retries)
        if isinstance(response, dict) and response.get("code") == -1021 and method_up == "GET":
            try:
                self.clock.sync(timeout=3.0)
                signed["timestamp"] = str(self.clock.now_ms())
                query_string = urllib.parse.urlencode(signed)
                signature = hmac.new(api_secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()
                url = f"{self.base_url}{endpoint}?{query_string}&signature={signature}"
                return self._execute(method_up, url, headers=headers, timeout=timeout, retries=0)
            except Exception:
                return response
        return response

    def _execute(self, method: str, url: str, *, headers: dict[str, str], timeout: float, retries: int) -> Any:
        allowed, reason = self.rate_limiter.can_request()
        if not allowed:
            if self._on_metric:
                self._on_metric("api_rate_limited", 1.0)
            return {"error": True, "code": 429, "message": f"blocked locally: {reason}"}

        last_error: Any = {"error": True, "message": "request failed"}
        for attempt in range(retries + 1):
            t0 = time.monotonic()
            req = urllib.request.Request(url, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    self.rate_limiter.record_response(status, getattr(resp, "headers", None))
                    body = resp.read().decode("utf-8")
                    if self._on_metric:
                        self._on_metric("api_latency_ms", (time.monotonic() - t0) * 1000.0)
                        self._on_metric("api_request", 1.0)
                    return json.loads(body)
            except urllib.error.HTTPError as exc:
                self.rate_limiter.record_response(exc.code, exc.headers)
                error_body = exc.read().decode("utf-8", errors="replace")
                if self._on_metric:
                    self._on_metric("api_error", 1.0)
                try:
                    last_error = json.loads(error_body)
                except Exception:
                    last_error = {"error": True, "code": exc.code, "message": str(exc)}
                if method == "GET" and exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(min(2.0, 0.35 * (2 ** attempt)))
                    continue
                return last_error
            except Exception as exc:  # noqa: BLE001
                self.rate_limiter.record_transport_error()
                if self._on_metric:
                    self._on_metric("api_error", 1.0)
                last_error = {"error": True, "message": str(exc)}
                if method == "GET" and attempt < retries:
                    time.sleep(min(2.0, 0.35 * (2 ** attempt)))
                    continue
                return last_error
        return last_error
