"""Structured rotating logs and lightweight runtime health metrics."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key in ("strategy_id", "symbol", "event_type", "latency_ms"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, default=str)


def configure_structured_logging(
    log_dir: Path,
    *,
    level: str = "INFO",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> Path:
    """Attach a rotating JSON file handler without duplicating handlers."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "aetherforge.jsonl"
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    already_configured = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == log_path.resolve()
        for h in root.handlers
    )
    if not already_configured:
        handler = RotatingFileHandler(
            log_path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
        handler.setFormatter(JsonLogFormatter())
        root.addHandler(handler)
    return log_path


class MetricsRegistry:
    """Thread-safe in-memory counters, gauges, and bounded latency/slippage windows."""

    def __init__(self, *, window_size: int = 200):
        self._lock = threading.RLock()
        self._counters: dict[str, float] = {}
        self._gauges: dict[str, float] = {}
        self._windows: dict[str, deque[float]] = {}
        self._window_size = window_size
        self._started_at = time.time()

    def inc(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0.0) + float(value)

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = float(value)

    def observe(self, name: str, value: float) -> None:
        with self._lock:
            window = self._windows.get(name)
            if window is None:
                window = deque(maxlen=self._window_size)
                self._windows[name] = window
            window.append(float(value))

    def record_metric(self, name: str, value: float) -> None:
        if name.endswith("_ms") or name.endswith("_bps"):
            self.observe(name, value)
        else:
            self.inc(name, value)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            timings: dict[str, dict[str, float]] = {}
            for name, values in self._windows.items():
                if not values:
                    continue
                ordered = sorted(values)
                p95_idx = min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))
                timings[name] = {
                    "count": float(len(ordered)),
                    "avg": round(sum(ordered) / len(ordered), 3),
                    "p95": round(ordered[p95_idx], 3),
                    "max": round(ordered[-1], 3),
                }
            return {
                "uptime_seconds": round(max(0.0, time.time() - self._started_at), 2),
                "counters": dict(self._counters),
                "gauges": dict(self._gauges),
                "distributions": timings,
            }
