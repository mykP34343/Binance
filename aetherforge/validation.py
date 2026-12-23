"""Walk-forward out-of-sample validation and Monte Carlo trade-sequence analysis."""

from __future__ import annotations

import random
from typing import Any, Iterable


def compute_trade_metrics(pnls: Iterable[float], *, starting_equity: float = 10000.0) -> dict[str, Any]:
    series = [float(x) for x in pnls]
    equity = float(starting_equity)
    peak = equity
    max_dd_pct = 0.0
    wins = 0
    losses = 0
    gross_win = 0.0
    gross_loss = 0.0
    max_streak = 0
    streak = 0
    for pnl in series:
        equity += pnl
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak * 100.0
            if dd > max_dd_pct:
                max_dd_pct = dd
        if pnl > 0:
            wins += 1
            gross_win += pnl
            streak = 0
        elif pnl < 0:
            losses += 1
            gross_loss += abs(pnl)
            streak += 1
            if streak > max_streak:
                max_streak = streak
    total = len(series)
    net_pnl = equity - starting_equity
    return {
        "trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / total * 100.0) if total else 0.0, 2),
        "net_pnl": round(net_pnl, 4),
        "return_pct": round((net_pnl / starting_equity * 100.0) if starting_equity > 0 else 0.0, 2),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else (None if gross_win == 0 else 999.0),
        "expectancy": round((net_pnl / total) if total else 0.0, 4),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "max_consecutive_losses": max_streak,
    }


def walk_forward_split(
    pnls: list[float],
    *,
    train_ratio: float = 0.7,
    folds: int = 3,
    starting_equity: float = 10000.0,
) -> dict[str, Any]:
    """Evaluate rolling in-sample vs out-of-sample trade performance."""
    n = len(pnls)
    if n < 2 or folds < 1 or not (0.1 < train_ratio < 0.95):
        return {"folds": [], "oos_aggregate": compute_trade_metrics([], starting_equity=starting_equity)}

    fold_results: list[dict[str, Any]] = []
    oos_combined: list[float] = []
    window = max(2, n // folds)
    for idx in range(folds):
        start = idx * window
        end = n if idx == folds - 1 else min(n, start + window)
        segment = pnls[start:end]
        if len(segment) < 2:
            continue
        split = max(1, min(len(segment) - 1, int(round(len(segment) * train_ratio))))
        is_seg = segment[:split]
        oos_seg = segment[split:]
        oos_combined.extend(oos_seg)
        is_m = compute_trade_metrics(is_seg, starting_equity=starting_equity)
        oos_m = compute_trade_metrics(oos_seg, starting_equity=starting_equity)
        fold_results.append({
            "fold": idx + 1,
            "train_range": [start, start + split],
            "test_range": [start + split, end],
            "in_sample": is_m,
            "out_of_sample": oos_m,
        })
    return {
        "folds": fold_results,
        "oos_aggregate": compute_trade_metrics(oos_combined, starting_equity=starting_equity),
    }


def monte_carlo_bootstrap(
    pnls: list[float],
    *,
    starting_equity: float = 10000.0,
    iterations: int = 500,
    ruin_drawdown_pct: float = 25.0,
    seed: int = 42,
) -> dict[str, Any]:
    """Bootstrap-shuffle realized trade PnLs to estimate drawdown & ruin distributions."""
    if not pnls or starting_equity <= 0:
        return {
            "iterations": 0,
            "trades_per_run": 0,
            "median_return_pct": 0.0,
            "p05_return_pct": 0.0,
            "median_max_drawdown_pct": 0.0,
            "p95_max_drawdown_pct": 0.0,
            "p99_max_drawdown_pct": 0.0,
            "risk_of_ruin_pct": 0.0,
        }
    rng = random.Random(seed)
    iters = max(10, min(int(iterations), 10000))
    returns: list[float] = []
    drawdowns: list[float] = []
    ruin_count = 0
    for _ in range(iters):
        sample = [rng.choice(pnls) for _ in range(len(pnls))]
        metrics = compute_trade_metrics(sample, starting_equity=starting_equity)
        returns.append(metrics["return_pct"])
        dd = metrics["max_drawdown_pct"]
        drawdowns.append(dd)
        if dd >= ruin_drawdown_pct:
            ruin_count += 1
    returns.sort()
    drawdowns.sort()

    def _pct(values: list[float], q: float) -> float:
        idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
        return round(values[idx], 2)

    return {
        "iterations": iters,
        "trades_per_run": len(pnls),
        "median_return_pct": _pct(returns, 0.50),
        "p05_return_pct": _pct(returns, 0.05),
        "median_max_drawdown_pct": _pct(drawdowns, 0.50),
        "p95_max_drawdown_pct": _pct(drawdowns, 0.95),
        "p99_max_drawdown_pct": _pct(drawdowns, 0.99),
        "risk_of_ruin_pct": round(ruin_count / iters * 100.0, 2),
    }
