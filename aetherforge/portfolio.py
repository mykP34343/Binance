"""Capital allocation with strategy-isolated simulated accounts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable


@dataclass
class StrategyWallet:
    strategy_id: str
    allocation_pct: float
    starting_equity: float
    equity: float
    reserved: float = 0.0

    @property
    def available_equity(self) -> float:
        return self.equity - self.reserved


class IsolatedPortfolio:
    """Fixed allocations; PnL and reservations cannot move between strategies."""

    def __init__(self, total_equity: float, allocations: Iterable[tuple[str, float]]):
        if not math.isfinite(total_equity) or total_equity <= 0:
            raise ValueError("total equity must be finite and positive")
        requested = list(allocations)
        if not requested:
            raise ValueError("at least one strategy allocation is required")
        ids = [strategy_id for strategy_id, _ in requested]
        if any(not strategy_id.strip() for strategy_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("strategy IDs must be non-empty and unique")
        if any(not math.isfinite(pct) or pct <= 0 for _, pct in requested):
            raise ValueError("allocation percentages must be finite and positive")
        if sum(pct for _, pct in requested) > 1.0 + 1e-12:
            raise ValueError("strategy allocations cannot exceed total portfolio equity")
        self.total_equity = total_equity
        self._wallets = {
            strategy_id: StrategyWallet(
                strategy_id=strategy_id,
                allocation_pct=pct,
                starting_equity=total_equity * pct,
                equity=total_equity * pct,
            )
            for strategy_id, pct in requested
        }

    @property
    def unallocated_equity(self) -> float:
        return self.total_equity - sum(wallet.starting_equity for wallet in self._wallets.values())

    def wallet(self, strategy_id: str) -> StrategyWallet:
        try:
            return self._wallets[strategy_id]
        except KeyError as exc:
            raise KeyError(f"strategy is not registered: {strategy_id}") from exc

    def reserve(self, strategy_id: str, amount: float) -> None:
        wallet = self.wallet(strategy_id)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("reservation must be finite and positive")
        if amount > wallet.available_equity + 1e-12:
            raise ValueError("reservation exceeds this strategy's available equity")
        wallet.reserved += amount

    def release(self, strategy_id: str, amount: float) -> None:
        wallet = self.wallet(strategy_id)
        if not math.isfinite(amount) or amount <= 0 or amount > wallet.reserved + 1e-12:
            raise ValueError("release must be positive and no greater than this strategy's reservation")
        wallet.reserved = max(0.0, wallet.reserved - amount)

    def record_pnl(self, strategy_id: str, pnl: float) -> None:
        wallet = self.wallet(strategy_id)
        if not math.isfinite(pnl):
            raise ValueError("PnL must be finite")
        next_equity = wallet.equity + pnl
        if next_equity < wallet.reserved - 1e-12:
            raise ValueError("loss would consume reserved capital or require borrowing")
        wallet.equity = max(0.0, next_equity)

    def snapshot(self) -> dict[str, object]:
        return {
            "total_equity": self.total_equity,
            "unallocated_equity": self.unallocated_equity,
            "strategies": {
                strategy_id: {
                    "allocation_pct": wallet.allocation_pct,
                    "starting_equity": wallet.starting_equity,
                    "equity": wallet.equity,
                    "reserved": wallet.reserved,
                    "available_equity": wallet.available_equity,
                }
                for strategy_id, wallet in sorted(self._wallets.items())
            },
        }
