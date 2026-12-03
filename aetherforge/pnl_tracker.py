"""Daily realized PnL and gross exposure tracking, computed from the local store.

This module is read-only with respect to the exchange. It exists so the risk
gate has a trustworthy source for ``daily_pnl`` and ``open_positions`` without
having to reach into exchange adapters.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable

from .config import AppConfig
from .models import TradeStatus
from .store import StateStore


_DAY_MS = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class PnlSnapshot:
    daily_realized_pnl: float
    daily_trade_count: int
    open_positions: int
    gross_notional: float

    def within_daily_loss_limit(self, equity: float, limit: float) -> bool:
        if equity <= 0:
            return False
        return self.daily_realized_pnl > -(equity * limit)


class PnlTracker:
    def __init__(self, store: StateStore):
        self._store = store

    def snapshot(self, config: AppConfig, *, equity: float, open_symbols: Iterable[str] | None = None) -> PnlSnapshot:
        open_set = set(open_symbols or ())
        daily_pnl = 0.0
        daily_trades = 0
        gross_notional = 0.0
        seen_trade_ids: set[str] = set()

        for symbol_config in config.symbols:
            symbol = symbol_config.symbol
            for raw in self._store.trades_for(symbol, symbol_config.strategy_id):
                trade_id = raw.get("trade_id")
                if trade_id in seen_trade_ids:
                    continue
                seen_trade_ids.add(trade_id)
                status = str(raw.get("status", ""))
                entry_price = float(raw.get("entry_price") or 0.0)
                filled = float(raw.get("filled_quantity") or 0.0)

                if status == TradeStatus.CLOSED.value:
                    realized = float((raw.get("metadata") or {}).get("realized_pnl_usdt") or 0.0)
                    closed_at = int((raw.get("metadata") or {}).get("closed_at") or 0)
                    if closed_at and (int(time.time() * 1000) - closed_at) <= _DAY_MS:
                        daily_pnl += realized
                        daily_trades += 1

                if status in (
                    TradeStatus.ACTIVE.value,
                    TradeStatus.POSITION_VERIFIED.value,
                    TradeStatus.SL_VERIFIED.value,
                    TradeStatus.TP_VERIFIED.value,
                ):
                    if symbol in open_set or not open_set:
                        gross_notional += abs(filled * entry_price)
        open_positions = sum(1 for sym in config.symbols if sym.symbol in open_set) if open_set else 0
        return PnlSnapshot(daily_pnl, daily_trades, open_positions, gross_notional)

    def within_risk_limits(self, snapshot: PnlSnapshot, config: AppConfig, *, equity: float) -> bool:
        if not snapshot.within_daily_loss_limit(equity, config.daily_loss_limit):
            return False
        if snapshot.daily_trade_count >= config.max_daily_trades:
            return False
        if snapshot.gross_notional > config.max_notional_usdt * 5:
            return False
        return True
