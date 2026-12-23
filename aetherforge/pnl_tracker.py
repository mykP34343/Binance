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

    def attribution(
        self, *, symbol: str | None = None, starting_equity: float = 10000.0,
    ) -> dict[str, object]:
        """Per-strategy PnL, win rate, slippage, fee drag, funding, MAE/MFE, and equity curve."""
        from .validation import compute_trade_metrics

        trades = self._store.all_trades(1000)
        if symbol:
            trades = [t for t in trades if t.get("symbol") == symbol]
        metrics_rows = (
            self._store.execution_metrics_for(symbol=symbol, limit=2000)
            if hasattr(self._store, "execution_metrics_for")
            else []
        )
        by_strategy_trades: dict[str, list[dict]] = {}
        for trade in trades:
            if trade.get("status") != TradeStatus.CLOSED.value:
                continue
            sid = str(trade.get("strategy_id") or "UNKNOWN")
            by_strategy_trades.setdefault(sid, []).append(trade)

        all_sids = set(by_strategy_trades.keys()) | {str(m.get("strategy_id") or "UNKNOWN") for m in metrics_rows}
        strategies: dict[str, dict[str, object]] = {}
        for sid in sorted(all_sids):
            closed = sorted(
                by_strategy_trades.get(sid, []),
                key=lambda t: int((t.get("metadata") or {}).get("closed_at") or 0),
            )
            pnls: list[float] = []
            curve: list[dict[str, object]] = []
            running_eq = float(starting_equity)
            fees_total = 0.0
            maes: list[float] = []
            mfes: list[float] = []
            for trade in closed:
                meta = trade.get("metadata") or {}
                pnl = float(meta.get("realized_pnl_usdt") or 0.0)
                pnls.append(pnl)
                running_eq += pnl
                curve.append({
                    "closed_at": int(meta.get("closed_at") or 0),
                    "equity": round(running_eq, 4),
                    "pnl": round(pnl, 4),
                })
                fees_total += float(meta.get("commission_usdt") or 0.0)
                if meta.get("mae_usdt") is not None:
                    maes.append(float(meta["mae_usdt"]))
                if meta.get("mfe_usdt") is not None:
                    mfes.append(float(meta["mfe_usdt"]))

            sid_metrics = [m for m in metrics_rows if m.get("strategy_id") == sid]
            slippages = [float(m["slippage_bps"]) for m in sid_metrics if m.get("slippage_bps") is not None]
            funding = sum(float(m.get("amount_usdt") or 0.0) for m in sid_metrics if m.get("metric_type") == "FUNDING")
            metric_fees = sum(float(m.get("amount_usdt") or 0.0) for m in sid_metrics if m.get("metric_type") == "COMMISSION")
            stats = compute_trade_metrics(pnls, starting_equity=starting_equity)
            strategies[sid] = {
                **stats,
                "avg_slippage_bps": round(sum(slippages) / len(slippages), 3) if slippages else None,
                "fees_usdt": round(fees_total + metric_fees, 4),
                "funding_usdt": round(funding, 4),
                "avg_mae_usdt": round(sum(maes) / len(maes), 4) if maes else None,
                "avg_mfe_usdt": round(sum(mfes) / len(mfes), 4) if mfes else None,
                "equity_curve": curve[-100:],
            }
        return {"symbol": symbol, "starting_equity": starting_equity, "strategies": strategies}
