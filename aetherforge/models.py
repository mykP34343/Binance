"""Explicit lifecycle and exchange-neutral models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class TradeStatus(StrEnum):
    SIGNAL_DETECTED = "SIGNAL_DETECTED"
    RISK_PENDING = "RISK_PENDING"
    RISK_APPROVED = "RISK_APPROVED"
    ENTRY_SUBMITTED = "ENTRY_SUBMITTED"
    ENTRY_PARTIAL = "ENTRY_PARTIAL"
    ENTRY_FILLED = "ENTRY_FILLED"
    POSITION_VERIFIED = "POSITION_VERIFIED"
    SL_SUBMITTED = "SL_SUBMITTED"
    SL_VERIFIED = "SL_VERIFIED"
    TP_SUBMITTED = "TP_SUBMITTED"
    TP_VERIFIED = "TP_VERIFIED"
    ACTIVE = "ACTIVE"
    EXIT_TRIGGERED = "EXIT_TRIGGERED"
    EXIT_SUBMITTED = "EXIT_SUBMITTED"
    POSITION_ZERO_VERIFIED = "POSITION_ZERO_VERIFIED"
    CLEANUP = "CLEANUP"
    TRADE_FINALIZED = "TRADE_FINALIZED"
    CLOSED = "CLOSED"
    BLOCKED = "BLOCKED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class Signal:
    symbol: str
    strategy_id: str
    side: str
    candle_timestamp: int
    reason: str
    indicators: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    strategy_version: str = "1.0"

    @property
    def key(self) -> tuple[str, str, int]:
        return self.symbol, self.strategy_id, self.candle_timestamp


@dataclass
class Trade:
    trade_id: str
    symbol: str
    strategy_id: str
    strategy_version: str
    status: TradeStatus
    side: str
    signal_time: int
    requested_quantity: float = 0.0
    filled_quantity: float = 0.0
    entry_price: float | None = None
    stop_price: float | None = None
    target_price: float | None = None
    exchange_order_id: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
