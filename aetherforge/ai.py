from __future__ import annotations
import threading
import time
from dataclasses import dataclass

@dataclass(frozen=True)
class AISignal:
    symbol: str
    signal: str
    confidence: float
    model_version: str
    timestamp_ms: int

class AIEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self._last: dict[str, AISignal] = {}
        self.enabled = False
        self.model_version = "AI_XRP_MODEL_01-v1.0"

    def predict(self, symbol: str) -> AISignal | None:
        with self._lock:
            return self._last.get(symbol)

    def inject(self, symbol: str, signal: str, confidence: float) -> AISignal:
        sig = AISignal(symbol, signal, confidence, self.model_version, int(time.time()*1000))
        with self._lock:
            self._last[symbol] = sig
        return sig

    def snapshot(self) -> dict:
        with self._lock:
            return {"enabled": self.enabled, "model_version": self.model_version, "last_predictions": {k: v.__dict__ for k, v in self._last.items()}}
