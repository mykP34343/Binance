"""Application-level isolated engines and global entry halt."""

from __future__ import annotations

import threading
from pathlib import Path

from .config import AppConfig, load_config
from .lease import TradingGate


class TradingRuntime:
    def __init__(
        self, config: AppConfig | None = None, database_path: str | Path = "aetherforge.db",
        store=None, gate: TradingGate | None = None,
    ):
        self.config = config or load_config()
        if store is None:
            from .store import StateStore
            store = StateStore(database_path)
        self.store = store
        self.gate = gate
        self.symbols = {item.symbol: item for item in self.config.symbols}
        self._lock = threading.RLock()

    def halt_new_entries(self, reason: str = "manual stop") -> None:
        with self._lock:
            self.store.set_trading_flag("new_entries_halted", "true")
            self.store.record_event("NEW_ENTRIES_HALTED", {"reason": reason})

    def allow_new_entries(self) -> None:
        with self._lock:
            self.store.set_trading_flag("new_entries_halted", "false")
            self.store.record_event("NEW_ENTRIES_ALLOWED", {})

    def can_enter(self, symbol: str) -> bool:
        if symbol not in self.symbols:
            raise ValueError(f"unsupported symbol: {symbol}")
        with self._lock:
            if self.store.get_trading_flag("new_entries_halted", "false").lower() == "true":
                return False
            return self.gate is None or bool(self.gate.snapshot()["enabled"])

    def snapshot(self) -> dict:
        with self._lock:
            halted = self.store.get_trading_flag("new_entries_halted", "false").lower() == "true"
            trading_enabled = self.gate is None or bool(self.gate.snapshot()["enabled"])
            return {
                "mode": self.config.mode.value,
                "new_entries_halted": halted or not trading_enabled,
                "trading_enabled": trading_enabled and not halted,
                "symbols": [
                    {"symbol": item.symbol, "strategy_id": item.strategy_id, "enabled": item.enabled}
                    for item in self.config.symbols
                ],
            }
