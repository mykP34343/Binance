"""Offline hourly-candle backtest for the Friday 24-hour long strategy."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

STRATEGY_ID = "FRIDAY_24H_LONG_BACKTEST"
STRATEGY_VERSION = "1.0"
INITIAL_CAPITAL = 1_000.0
FEE_PCT = 0.04
BASELINE_SIZE = 100.0
CONTINUATION_SIZE = 50.0
HOLD_HOURS = 24
ENTRY_WEEKDAY = 4
ENTRY_HOUR_UTC = 19
TIME_TRIGGER_HOUR = 1
THRESHOLD_PCT = 4.0
STOP_LEVELS: tuple[float | None, ...] = (None, 3.0, 5.0, 7.0, 10.0)
CONTINUATIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("baseline_only", ()),
    ("baseline+time_1h", ("time_1h",)),
    ("baseline+both", ("time_1h", "threshold_4pct")),
)
HOUR_MS = 60 * 60 * 1000


@dataclass(frozen=True)
class HourBar:
    timestamp: int
    open: float
    high: float
    low: float
    close: float


def _timestamp_ms(value: str, line_number: int) -> int:
    value = value.strip()
    if not value:
        raise ValueError(f"CSV line {line_number} has an empty timestamp")
    try:
        numeric = float(value)
    except ValueError:
        numeric = math.nan
    if math.isfinite(numeric):
        if not numeric.is_integer():
            raise ValueError(f"CSV line {line_number} has a non-integer epoch timestamp")
        stamp = int(numeric)
        if stamp < 100_000_000_000:
            stamp *= 1000
        if stamp <= 0:
            raise ValueError(f"CSV line {line_number} has an invalid timestamp")
        return stamp
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"CSV line {line_number} has an invalid timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def load_hourly_csv(csv_text: str) -> tuple[list[HourBar], str]:
    if not csv_text.strip():
        raise ValueError("CSV is empty")
    content = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(content))
    headers = reader.fieldnames or []
    if not headers:
        raise ValueError("CSV is missing a header row")
    normalized = {header.strip().lower(): header for header in headers if header}
    aliases = {
        "timestamp": ("timestamp", "time", "datetime", "date"),
        "open": ("open", "o"),
        "high": ("high", "h"),
        "low": ("low", "l"),
        "close": ("close", "c"),
    }
    time_header = next(
        (normalized[name] for name in aliases["timestamp"] if name in normalized),
        headers[0],
    )
    value_headers: dict[str, str] = {}
    for field, names in aliases.items():
        if field == "timestamp":
            continue
        header = next((normalized[name] for name in names if name in normalized), None)
        if header is None:
            raise ValueError(f"CSV is missing an {field} column")
        value_headers[field] = header

    bars: list[HourBar] = []
    for line_number, row in enumerate(reader, 2):
        if not row or not any((value or "").strip() for value in row.values()):
            continue
        try:
            timestamp = _timestamp_ms(row.get(time_header) or "", line_number)
            if timestamp % HOUR_MS:
                raise ValueError("timestamp is not aligned to a UTC hourly candle")
            values = {
                name: float(row.get(header) or "")
                for name, header in value_headers.items()
            }
        except (TypeError, ValueError) as exc:
            raise ValueError(f"CSV line {line_number}: {exc}") from exc
        if not all(math.isfinite(value) for value in values.values()):
            raise ValueError(f"CSV line {line_number} has non-finite OHLC values")
        open_price, high, low, close = (
            values["open"], values["high"], values["low"], values["close"]
        )
        if min(open_price, high, low, close) <= 0:
            raise ValueError(f"CSV line {line_number} has non-positive OHLC values")
        if high < max(open_price, close, low) or low > min(open_price, close, high):
            raise ValueError(f"CSV line {line_number} has inconsistent OHLC values")
        bars.append(HourBar(timestamp, open_price, high, low, close))
    if not bars:
        raise ValueError("CSV contains no OHLC rows")
    if len({bar.timestamp for bar in bars}) != len(bars):
        raise ValueError("CSV contains duplicate timestamps")
    bars.sort(key=lambda bar: bar.timestamp)
    return bars, hashlib.sha256(content.encode("utf-8")).hexdigest()


def _event_windows(bars: list[HourBar]) -> tuple[list[list[HourBar]], int]:
    by_timestamp = {bar.timestamp: bar for bar in bars}
    windows: list[list[HourBar]] = []
    incomplete = 0
    for bar in bars:
        entry_dt = datetime.fromtimestamp(bar.timestamp / 1000, tz=timezone.utc)
        if entry_dt.weekday() != ENTRY_WEEKDAY or entry_dt.hour != ENTRY_HOUR_UTC:
            continue
        expected = [bar.timestamp + offset * HOUR_MS for offset in range(HOLD_HOURS + 1)]
        if not all(timestamp in by_timestamp for timestamp in expected):
            incomplete += 1
            continue
        windows.append([by_timestamp[timestamp] for timestamp in expected])
    return windows, incomplete


def _simulate_trade(
    bars: list[HourBar],
    entry_price: float,
    stop_loss_pct: float | None,
    *,
    stop_check_from: int = 0,
) -> dict[str, Any]:
    exit_bar = bars[-1]
    exit_price = exit_bar.open
    exit_reason = "TIME"
    stop_price = entry_price * (1 - stop_loss_pct / 100) if stop_loss_pct else None
    if stop_price is not None:
        for bar in bars[stop_check_from:-1]:
            if bar.low <= stop_price:
                exit_price = min(bar.open, stop_price)
                exit_reason = "SL"
                break
    gross_return_pct = (exit_price / entry_price - 1) * 100
    return {
        "gross_return_pct": gross_return_pct,
        "net_return_pct": gross_return_pct - FEE_PCT,
        "exit_reason": exit_reason,
    }


def _run_event(
    window: list[HourBar],
    continuation_names: tuple[str, ...],
    stop_loss_pct: float | None,
) -> list[dict[str, Any]]:
    trades = [{
        **_simulate_trade(window, window[0].open, stop_loss_pct),
        "type": "BASELINE",
        "size_pct": BASELINE_SIZE,
    }]
    entry_price = window[0].open
    if "time_1h" in continuation_names and window[TIME_TRIGGER_HOUR].open > entry_price:
        continuation_window = window[TIME_TRIGGER_HOUR:]
        trades.append({
            **_simulate_trade(
                continuation_window,
                continuation_window[0].open,
                stop_loss_pct,
            ),
            "type": "CONT_time_1h",
            "size_pct": CONTINUATION_SIZE,
        })
    if "threshold_4pct" in continuation_names:
        threshold_price = entry_price * (1 + THRESHOLD_PCT / 100)
        trigger_index = next(
            (
                index for index, bar in enumerate(window[1:-1], 1)
                if bar.close >= threshold_price
            ),
            None,
        )
        if trigger_index is not None:
            continuation_window = window[trigger_index:]
            trades.append({
                **_simulate_trade(
                    continuation_window,
                    continuation_window[0].close,
                    stop_loss_pct,
                    stop_check_from=1,
                ),
                "type": "CONT_threshold_4pct",
                "size_pct": CONTINUATION_SIZE,
            })
    return trades


def _metrics(event_returns: list[float], trades: list[dict[str, Any]]) -> dict[str, Any]:
    equity = INITIAL_CAPITAL
    peak = equity
    max_drawdown_pct = 0.0
    for event_return in event_returns:
        equity *= 1 + event_return / 100
        peak = max(peak, equity)
        if peak:
            max_drawdown_pct = max(max_drawdown_pct, (peak - equity) / peak * 100)
    event_wins = [value for value in event_returns if value > 0]
    trade_returns = [trade["net_return_pct"] for trade in trades]
    trade_wins = [value for value in trade_returns if value > 0]
    trade_losses = [value for value in trade_returns if value < 0]
    years = len(event_returns) / 52.0
    cagr_pct = (
        ((equity / INITIAL_CAPITAL) ** (1 / years) - 1) * 100
        if years and equity > 0 else None
    )
    avg_win = sum(trade_wins) / len(trade_wins) if trade_wins else 0.0
    avg_loss = sum(trade_losses) / len(trade_losses) if trade_losses else 0.0
    return {
        "events": len(event_returns),
        "trades": len(trades),
        "total_return_pct": (equity / INITIAL_CAPITAL - 1) * 100,
        "final_equity": equity,
        "cagr_pct": cagr_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "event_win_rate_pct": len(event_wins) / len(event_returns) * 100 if event_returns else 0.0,
        "trade_win_rate_pct": len(trade_wins) / len(trade_returns) * 100 if trade_returns else 0.0,
        "trade_avg_win_pct": avg_win,
        "trade_avg_loss_pct": avg_loss,
        "win_loss_ratio": abs(avg_win / avg_loss) if avg_loss else None,
        "stop_exits": sum(trade["exit_reason"] == "SL" for trade in trades),
        "time_exits": sum(trade["exit_reason"] == "TIME" for trade in trades),
    }


def run_friday_research(csv_text: str) -> dict[str, Any]:
    bars, data_hash = load_hourly_csv(csv_text)
    windows, incomplete_windows = _event_windows(bars)
    results: list[dict[str, Any]] = []
    for stop_loss_pct in STOP_LEVELS:
        for config_name, continuation_names in CONTINUATIONS:
            trades: list[dict[str, Any]] = []
            event_returns: list[float] = []
            for window in windows:
                event_trades = _run_event(window, continuation_names, stop_loss_pct)
                event_returns.append(sum(
                    trade["net_return_pct"] * trade["size_pct"] / 100
                    for trade in event_trades
                ))
                trades.extend(event_trades)
            result = _metrics(event_returns, trades)
            if any(
                isinstance(value, float) and not math.isfinite(value)
                for value in result.values()
            ):
                raise ValueError("CSV prices produce non-finite backtest results")
            result.update({
                "stop_loss_pct": stop_loss_pct,
                "config": config_name,
            })
            results.append(result)
    results.sort(key=lambda result: result["total_return_pct"], reverse=True)
    assumptions = {
        "initial_capital": INITIAL_CAPITAL,
        "fee_pct_per_trade": FEE_PCT,
        "baseline_size_pct": BASELINE_SIZE,
        "continuation_size_pct": CONTINUATION_SIZE,
        "entry": "Friday 19:00 UTC at hourly bar open",
        "time_exit": "24 hours after entry at hourly bar open",
        "stop_execution": "Stop on pre-exit bars; gap-through stops fill at bar open",
        "threshold_entry": "4% threshold at hourly bar close; stop checks start next bar",
        "stop_loss_levels_pct": list(STOP_LEVELS),
        "continuation_configurations": [
            {"name": name, "triggers": list(triggers)}
            for name, triggers in CONTINUATIONS
        ],
    }
    config_hash = hashlib.sha256(
        json.dumps(assumptions, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    run_id = hashlib.sha256(
        f"{data_hash}:{config_hash}:{STRATEGY_ID}:{STRATEGY_VERSION}".encode("utf-8")
    ).hexdigest()[:20]
    return {
        "run_id": run_id,
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "name": "Strategy 2: Friday 24h Long Research",
        "timeframe": "1h",
        "bars": len(bars),
        "complete_events": len(windows),
        "skipped_incomplete_windows": incomplete_windows,
        "data_hash": data_hash,
        "config_hash": config_hash,
        "assumptions": assumptions,
        "configs": results,
        "best_config": results[0] if windows else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the offline Friday 24-hour long research backtest")
    parser.add_argument("--csv", required=True, help="Hourly OHLC CSV input")
    args = parser.parse_args(argv)
    try:
        with open(args.csv, "r", encoding="utf-8-sig", newline="") as handle:
            report = run_friday_research(handle.read())
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
