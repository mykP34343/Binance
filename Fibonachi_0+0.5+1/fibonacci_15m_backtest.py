import argparse
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = Path(__file__).resolve().parent
TIMEFRAME = "15m"
WEEKS = (1, 2, 3, 4)
INITIAL_CAPITAL = 10_000.0
RISK_PER_TRADE = 0.01
RR_RATIO = 1.0
BREAKEVEN_TRIGGER = 0.0055


@dataclass
class Trade:
    trade_id: int
    week: int
    section: str
    direction: str
    entry_index: int
    entry_time: pd.Timestamp
    entry_price: float
    stop_price: float
    target_price: float
    exit_index: int
    exit_time: pd.Timestamp
    exit_price: float
    exit_reason: str
    pnl_usd: float
    pnl_pct: float
    position_size: float
    equity_before: float
    equity_after: float
    duration_bars: int


@dataclass
class Metrics:
    section: str
    net_return_pct: float
    net_pnl_usdt: float
    trades: int
    win_rate_pct: float
    profit_factor: float
    max_drawdown_pct: float
    avg_trade_pct: float
    expectancy_r: float
    long_trades: int
    short_trades: int
    start_utc: str
    end_utc: str


# ------------------------------------------
# Strategy rules
# ------------------------------------------

def bullish_retracement(df: pd.DataFrame, index: int) -> bool:
    if index < 2:
        return False
    c1 = df.iloc[index - 1]
    c2 = df.iloc[index - 2]
    return c1["close"] < c1["open"] and c2["close"] < c2["open"]


def bearish_retracement(df: pd.DataFrame, index: int) -> bool:
    if index < 2:
        return False
    c1 = df.iloc[index - 1]
    c2 = df.iloc[index - 2]
    return c1["close"] > c1["open"] and c2["close"] > c2["open"]


def fibonacci_levels(high: float, low: float) -> Dict[str, float]:
    return {
        "0": low,
        "50": low + (high - low) * 0.5,
        "100": high,
    }


def buy_signal(swing_low: float, swing_high: float) -> Dict[str, float]:
    fib = fibonacci_levels(swing_high, swing_low)
    entry = fib["50"]
    stop = swing_low
    target = swing_high
    return {
        "Direction": "BUY",
        "Entry": entry,
        "StopLoss": stop,
        "TakeProfit": target,
    }


def sell_signal(swing_high: float, swing_low: float) -> Dict[str, float]:
    fib = fibonacci_levels(swing_high, swing_low)
    entry = fib["50"]
    stop = swing_high
    target = swing_low
    return {
        "Direction": "SELL",
        "Entry": entry,
        "StopLoss": stop,
        "TakeProfit": target,
    }


def calculate_position_size(balance: float, entry: float, stop: float) -> float:
    risk_amount = balance * RISK_PER_TRADE
    stop_distance = abs(entry - stop)
    if stop_distance == 0:
        return 0.0
    return risk_amount / stop_distance


def move_to_breakeven(direction: str, entry: float, current_price: float, stop: float) -> float:
    if direction == "BUY":
        progress = (current_price - entry) / entry
        if progress >= BREAKEVEN_TRIGGER:
            stop = entry
    elif direction == "SELL":
        progress = (entry - current_price) / entry
        if progress >= BREAKEVEN_TRIGGER:
            stop = entry
    return stop


# ------------------------------------------
# Data helpers
# ------------------------------------------

def read_week_csv(week: int, timeframe: str) -> pd.DataFrame:
    path = ROOT / f"Week_{week}-6" / f"{timeframe}.csv"
    df = pd.read_csv(path)
    df = df.rename(columns={"open_time": "timestamp_ms"})
    df = df.sort_values("timestamp_ms").reset_index(drop=True)
    df["datetime"] = pd.to_datetime(df["timestamp_ms"], unit="ms", utc=True)
    return df


def concat_weeks(timeframe: str) -> Tuple[pd.DataFrame, int]:
    parts = [read_week_csv(week, timeframe) for week in WEEKS]
    week4_start = int(parts[3]["timestamp_ms"].min())
    data = pd.concat(parts, ignore_index=True)
    data = data.sort_values("timestamp_ms").reset_index(drop=True)
    week4_index = int(np.searchsorted(data["timestamp_ms"].values, week4_start))
    return data, week4_index


def make_signal_rows(df: pd.DataFrame) -> List[Dict[str, object]]:
    signals: List[Dict[str, object]] = []
    for index in range(2, len(df) - 1):
        if bullish_retracement(df, index):
            swing_low = float(df.loc[index - 2:index - 1, "low"].min())
            swing_high = float(df.loc[index - 2:index - 1, "high"].max())
            signal = buy_signal(swing_low, swing_high)
        elif bearish_retracement(df, index):
            swing_high = float(df.loc[index - 2:index - 1, "high"].max())
            swing_low = float(df.loc[index - 2:index - 1, "low"].min())
            signal = sell_signal(swing_high, swing_low)
        else:
            continue

        if signal["Entry"] == signal["StopLoss"]:
            continue

        signals.append({
            "index": index,
            "direction": signal["Direction"],
            "entry": signal["Entry"],
            "stop": signal["StopLoss"],
            "target": signal["TakeProfit"],
        })
    return signals


def run_backtest(df: pd.DataFrame, trade_window: Tuple[int, int], week4_index: int) -> Tuple[List[Trade], Metrics]:
    start_index, end_index = trade_window
    equity = INITIAL_CAPITAL
    peak_equity = equity
    max_drawdown_pct = 0.0
    trades: List[Trade] = []
    trade_id = 0
    active = False
    current_index = start_index

    signals = make_signal_rows(df.iloc[start_index:end_index].reset_index(drop=True))
    offset = start_index

    for entry_signal in signals:
        signal_index = int(entry_signal["index"] + offset)
        entry_bar = signal_index + 1
        if entry_bar >= end_index:
            break
        if active:
            continue
        direction = entry_signal["direction"]
        entry_price = float(df.at[entry_bar, "open"])
        stop_price = float(entry_signal["stop"])
        target_price = float(entry_signal["target"])
        position_size = calculate_position_size(equity, entry_price, stop_price)
        if position_size <= 0:
            continue

        equity_before = equity
        trade_exited = False
        exit_index = entry_bar
        exit_price = entry_price
        exit_reason = "End of period"
        bars_held = 0

        for test_index in range(entry_bar, end_index):
            row = df.iloc[test_index]
            low = float(row["low"])
            high = float(row["high"])
            current_price = float(row["close"])
            stop_price = move_to_breakeven(direction, entry_price, current_price, stop_price)

            if direction == "BUY":
                stop_hit = low <= stop_price
                target_hit = high >= target_price
                if stop_hit and target_hit:
                    exit_price = stop_price
                    exit_reason = "Stop loss (both touched)"
                    exit_index = test_index
                    trade_exited = True
                    break
                if stop_hit:
                    exit_price = stop_price
                    exit_reason = "Stop loss"
                    exit_index = test_index
                    trade_exited = True
                    break
                if target_hit:
                    exit_price = target_price
                    exit_reason = "Take profit"
                    exit_index = test_index
                    trade_exited = True
                    break
            else:
                stop_hit = high >= stop_price
                target_hit = low <= target_price
                if stop_hit and target_hit:
                    exit_price = stop_price
                    exit_reason = "Stop loss (both touched)"
                    exit_index = test_index
                    trade_exited = True
                    break
                if stop_hit:
                    exit_price = stop_price
                    exit_reason = "Stop loss"
                    exit_index = test_index
                    trade_exited = True
                    break
                if target_hit:
                    exit_price = target_price
                    exit_reason = "Take profit"
                    exit_index = test_index
                    trade_exited = True
                    break

            bars_held += 1

        if not trade_exited:
            exit_index = end_index - 1
            exit_price = float(df.iloc[-1]["close"])
            exit_reason = "End of period"
            bars_held = (end_index - 1) - entry_bar

        if direction == "BUY":
            pnl = position_size * (exit_price - entry_price)
        else:
            pnl = position_size * (entry_price - exit_price)

        equity += pnl
        peak_equity = max(peak_equity, equity)
        drawdown_pct = 0.0 if peak_equity == 0.0 else (peak_equity - equity) / peak_equity * 100.0
        max_drawdown_pct = max(max_drawdown_pct, drawdown_pct)

        week_number = int(df.at[entry_bar, "timestamp_ms"])
        week = 4 if entry_bar >= week4_index else 3
        section = "Week 4 validation" if entry_bar >= week4_index else "Weeks 1-3 development"

        trade_id += 1
        trades.append(
            Trade(
                trade_id=trade_id,
                week=week,
                section=section,
                direction=direction,
                entry_index=entry_bar,
                entry_time=df.at[entry_bar, "datetime"],
                entry_price=entry_price,
                stop_price=stop_price,
                target_price=target_price,
                exit_index=exit_index,
                exit_time=df.at[exit_index, "datetime"],
                exit_price=exit_price,
                exit_reason=exit_reason,
                pnl_usd=pnl,
                pnl_pct=100.0 * pnl / equity_before if equity_before else 0.0,
                position_size=position_size,
                equity_before=equity_before,
                equity_after=equity,
                duration_bars=exit_index - entry_bar,
            )
        )
        active = False

    metrics = summarize_metrics(trades, INITIAL_CAPITAL, df.iloc[start_index]["datetime"], df.iloc[end_index - 1]["datetime"], max_drawdown_pct)
    return trades, metrics


def summarize_metrics(trades: List[Trade], initial_capital: float, start_ts: pd.Timestamp, end_ts: pd.Timestamp, max_drawdown_pct: float) -> Metrics:
    if not trades:
        return Metrics(
            section="No trades",
            net_return_pct=0.0,
            net_pnl_usdt=0.0,
            trades=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            max_drawdown_pct=0.0,
            avg_trade_pct=0.0,
            expectancy_r=0.0,
            long_trades=0,
            short_trades=0,
            start_utc=str(start_ts),
            end_utc=str(end_ts),
        )

    pnl_values = np.array([t.pnl_usd for t in trades], dtype=float)
    wins = pnl_values[pnl_values > 0.0]
    losses = pnl_values[pnl_values <= 0.0]
    win_rate = 100.0 * len(wins) / len(trades)
    profit_factor = float(wins.sum() / -losses.sum()) if losses.sum() < 0.0 else float("inf")
    avg_trade_pct = float(np.mean([t.pnl_pct for t in trades]))
    avg_win_pct = float(np.mean([t.pnl_pct for t in trades if t.pnl_pct > 0.0])) if len(wins) else 0.0
    avg_loss_pct = float(np.mean([t.pnl_pct for t in trades if t.pnl_pct <= 0.0])) if len(losses) else 0.0
    expectancy_r = avg_win_pct * (win_rate / 100.0) + avg_loss_pct * (1.0 - win_rate / 100.0)

    return Metrics(
        section="Weeks 1-4 full" if start_ts != end_ts else "Summary",
        net_return_pct=100.0 * (trades[-1].equity_after - initial_capital) / initial_capital,
        net_pnl_usdt=trades[-1].equity_after - initial_capital,
        trades=len(trades),
        win_rate_pct=win_rate,
        profit_factor=profit_factor,
        max_drawdown_pct=max_drawdown_pct,
        avg_trade_pct=avg_trade_pct,
        expectancy_r=expectancy_r,
        long_trades=sum(1 for t in trades if t.direction == "BUY"),
        short_trades=sum(1 for t in trades if t.direction == "SELL"),
        start_utc=str(start_ts),
        end_utc=str(end_ts),
    )


def build_report(metrics_list: List[Metrics]) -> str:
    lines = ["# Fibonacci 50% Retracement 15m Backtest", "", "## Summary Metrics", ""]
    for m in metrics_list:
        lines.append(f"### {m.section}")
        lines.append(f"- Net return: {m.net_return_pct:.2f}%")
        lines.append(f"- Net PnL: ${m.net_pnl_usdt:.2f}")
        lines.append(f"- Trades: {m.trades}")
        lines.append(f"- Win rate: {m.win_rate_pct:.2f}%")
        lines.append(f"- Profit factor: {m.profit_factor:.2f}")
        lines.append(f"- Max drawdown: {m.max_drawdown_pct:.2f}%")
        lines.append(f"- Avg trade: {m.avg_trade_pct:.2f}%")
        lines.append(f"- Expectancy R: {m.expectancy_r:.2f}")
        lines.append(f"- Long trades: {m.long_trades}")
        lines.append(f"- Short trades: {m.short_trades}")
        lines.append(f"- Period: {m.start_utc} to {m.end_utc}")
        lines.append("")
    return "\n".join(lines)


def trades_to_dataframe(trades: List[Trade]) -> pd.DataFrame:
    rows = [
        {
            "trade_id": t.trade_id,
            "week": t.week,
            "section": t.section,
            "direction": t.direction,
            "entry_time": t.entry_time,
            "entry_price": t.entry_price,
            "stop_price": t.stop_price,
            "target_price": t.target_price,
            "exit_time": t.exit_time,
            "exit_price": t.exit_price,
            "exit_reason": t.exit_reason,
            "pnl_usd": t.pnl_usd,
            "pnl_pct": t.pnl_pct,
            "position_size": t.position_size,
            "equity_before": t.equity_before,
            "equity_after": t.equity_after,
            "duration_bars": t.duration_bars,
        }
        for t in trades
    ]
    return pd.DataFrame(rows)


def save_metrics(metrics: List[Metrics], report_path: Path, csv_path: Path) -> None:
    report_path.write_text(build_report(metrics), encoding="utf-8")
    rows = [asdict(m) for m in metrics]
    pd.DataFrame(rows).to_csv(csv_path, index=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Fibonacci 50% retracement backtest on 15m data for Weeks 1-4.")
    parser.add_argument("--timeframe", default=TIMEFRAME, help="Timeframe to backtest.")
    args = parser.parse_args()

    df, week4_index = concat_weeks(args.timeframe)
    trades, metrics = run_backtest(df, (0, len(df)), week4_index)
    if len(trades):
        dev_trades = [t for t in trades if t.entry_index < week4_index]
        val_trades = [t for t in trades if t.entry_index >= week4_index]
    else:
        dev_trades = []
        val_trades = []

    full_metrics = summarize_metrics(trades, INITIAL_CAPITAL, df.iloc[0]["datetime"], df.iloc[-1]["datetime"], metrics.max_drawdown_pct)
    development_metrics = summarize_metrics(dev_trades, INITIAL_CAPITAL, df.iloc[0]["datetime"], df.iloc[week4_index - 1]["datetime"], metrics.max_drawdown_pct)
    validation_metrics = summarize_metrics(val_trades, INITIAL_CAPITAL, df.iloc[week4_index]["datetime"], df.iloc[-1]["datetime"], metrics.max_drawdown_pct)

    ledger_path = OUTPUT_DIR / "fibonacci_15m_trade_ledger.csv"
    report_path = OUTPUT_DIR / "fibonacci_15m_backtest_report.md"
    metrics_path = OUTPUT_DIR / "fibonacci_15m_backtest_metrics.csv"

    trades_to_dataframe(trades).to_csv(ledger_path, index=False)
    save_metrics([development_metrics, validation_metrics, full_metrics], report_path, metrics_path)

    print(f"Backtest complete")
    print(f"Trade ledger: {ledger_path}")
    print(f"Metrics CSV: {metrics_path}")
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()
