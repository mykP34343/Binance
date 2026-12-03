"""Periodic reconciliation between local store and exchange state.

The loop is intentionally conservative: it never silently retries or "fixes"
a mismatch. When local state and exchange state disagree, the loop records an
event and triggers a global halt of new entries.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .reconciliation import ReconciliationEngine
from .runtime import TradingRuntime


class ReconciliationLoop:
    def __init__(self, runtime: TradingRuntime, engine: ReconciliationEngine, *, interval_seconds: int = 30):
        self._runtime = runtime
        self._engine = engine
        self._interval = max(5, int(interval_seconds))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_run: dict[str, Any] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="aetherforge-recon", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def last_run(self) -> dict[str, Any]:
        return dict(self._last_run)

    def run_once(self) -> dict[str, Any]:
        report: dict[str, Any] = {"symbols": {}, "healthy": True}
        for configured_symbol in self._runtime.config.symbols:
            symbol = configured_symbol.symbol
            try:
                result = self._engine.check_symbol(symbol, configured_symbol.strategy_id)
            except Exception as exc:  # noqa: BLE001 - we want any failure to count
                self._runtime.store.record_event(
                    "RECONCILIATION_ERROR",
                    {"symbol": symbol, "error": repr(exc)},
                    symbol=symbol,
                    strategy_id=configured_symbol.strategy_id,
                )
                self._runtime.halt_new_entries(f"reconciliation error for {symbol}")
                report["symbols"][symbol] = {"healthy": False, "error": repr(exc)}
                report["healthy"] = False
                continue
            entry = {
                "healthy": result.healthy,
                "orphan_positions": list(result.orphan_positions),
                "orphan_orders": list(result.orphan_orders),
                "message": result.message,
            }
            report["symbols"][symbol] = entry
            if not result.healthy:
                self._runtime.store.record_event(
                    "RECONCILIATION_MISMATCH",
                    entry,
                    symbol=symbol,
                    strategy_id=configured_symbol.strategy_id,
                )
                if not self._runtime.snapshot().get("new_entries_halted"):
                    self._runtime.halt_new_entries(f"reconciliation mismatch on {symbol}")
                report["healthy"] = False
        report["timestamp_ms"] = int(time.time() * 1000)
        self._last_run = report
        return report

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                self._runtime.store.record_event("RECONCILIATION_LOOP_ERROR", {"error": repr(exc)})
