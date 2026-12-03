"""Fail-closed risk approval. This module never places orders."""

from __future__ import annotations

from dataclasses import dataclass

from .config import AppConfig, TradingMode, env_value
from .models import Signal


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str
    quantity: float = 0.0
    risk_amount: float = 0.0


class RiskEngine:
    def __init__(self, config: AppConfig):
        self.config = config
        self._blocked = False

    def block_new_trades(self, reason: str) -> None:
        self._blocked = True
        self._block_reason = reason

    def approve(self, signal: Signal, *, equity: float, entry_price: float, stop_price: float,
                open_positions: int, daily_pnl: float, daily_trades: int,
                data_fresh: bool, reconciliation_healthy: bool,
                consecutive_losses: int = 0, round_trip_fee_rate: float = 0.0) -> RiskDecision:
        if self._blocked:
            return RiskDecision(False, getattr(self, "_block_reason", "risk blocked"))
        if not data_fresh:
            return RiskDecision(False, "market data is stale")
        if not reconciliation_healthy:
            return RiskDecision(False, "reconciliation is unhealthy")
        if consecutive_losses >= self.config.max_consecutive_losses:
            return RiskDecision(False, "consecutive loss limit reached; operator reset required")
        if self.config.mode is TradingMode.LIVE and not _explicit_live_confirmation():
            return RiskDecision(False, "LIVE requires explicit LIVE_CONFIRMATION=true")
        if open_positions >= len(self.config.symbols):
            return RiskDecision(False, "maximum concurrent positions reached")
        if daily_pnl <= -(equity * self.config.daily_loss_limit):
            return RiskDecision(False, "daily loss limit reached")
        if daily_trades >= self.config.max_daily_trades:
            return RiskDecision(False, "daily trade limit reached")
        stop_distance = abs(entry_price - stop_price)
        if equity <= 0 or entry_price <= 0 or stop_distance <= 0:
            return RiskDecision(False, "invalid equity, entry, or stop distance")
        risk_amount = equity * self.config.risk_per_trade
        risk_per_unit = stop_distance + entry_price * max(0.0, round_trip_fee_rate) * 2
        quantity = risk_amount / risk_per_unit
        if quantity * entry_price > self.config.max_notional_usdt:
            quantity = self.config.max_notional_usdt / entry_price
            risk_amount = quantity * risk_per_unit
        if quantity <= 0:
            return RiskDecision(False, "calculated quantity is zero")
        return RiskDecision(True, "approved", quantity, risk_amount)


def _explicit_live_confirmation() -> bool:
    return (
        env_value("LIVE_CONFIRMATION", "false").lower() == "true"
        and env_value("ENABLE_LIVE_TRADING", "false").lower() == "true"
    )
