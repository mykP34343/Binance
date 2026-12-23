"""Deterministic candle replay with isolated, simulated execution."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AppConfig, ROOT, SymbolConfig, TradingMode
from .htf_sweep_cisd import (
    COMMISSION_PCT,
    PEND_EXPIRY,
    STRATEGY_ID,
    STRATEGY_VERSION,
    SYMBOL,
    HtfSweepCisdStrategy,
)
from .market_data import Candle, validate_candles
from .models import Signal
from .risk import RiskEngine

BAR_MILLISECONDS = 15 * 60 * 1000


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity: float = 10_000.0
    risk_per_trade: float = 0.01
    max_notional_usdt: float = 1_000.0
    quantity_step: float = 0.1
    min_notional_usdt: float = 5.0
    daily_loss_limit: float = 0.03
    max_daily_trades: int = 20
    max_consecutive_losses: int = 3
    maker_fee_rate: float = COMMISSION_PCT
    taker_fee_rate: float = COMMISSION_PCT
    slippage_bps: float = 1.0
    funding_rate_per_event: float = 0.0
    pending_expiry_bars: int = PEND_EXPIRY

    def __post_init__(self) -> None:
        numeric = (
            self.initial_equity, self.risk_per_trade, self.max_notional_usdt,
            self.quantity_step, self.min_notional_usdt,
            self.daily_loss_limit, self.maker_fee_rate, self.taker_fee_rate,
            self.slippage_bps, self.funding_rate_per_event,
        )
        if not all(math.isfinite(value) for value in numeric):
            raise ValueError("backtest configuration values must be finite")
        if min(self.initial_equity, self.max_notional_usdt, self.quantity_step, self.min_notional_usdt) <= 0:
            raise ValueError("equity, notionals, and quantity step must be positive")
        if not 0 < self.risk_per_trade <= 0.01:
            raise ValueError("risk per trade must be greater than 0 and no more than 1%")
        if not 0 < self.daily_loss_limit <= 1:
            raise ValueError("daily loss limit must be greater than 0 and no more than 100%")
        if self.max_daily_trades < 1 or self.max_consecutive_losses < 1:
            raise ValueError("trade and loss limits must be positive")
        if min(self.maker_fee_rate, self.taker_fee_rate, self.slippage_bps) < 0:
            raise ValueError("fees and slippage cannot be negative")
        if max(self.maker_fee_rate, self.taker_fee_rate) >= 1 or self.slippage_bps >= 10_000:
            raise ValueError("fees must be below 100% and slippage below 10000 basis points")
        if self.pending_expiry_bars < 1:
            raise ValueError("pending expiry must be positive")


class BacktestRunner:
    """Replays closed bars without routing orders to an exchange."""

    def __init__(self, config: BacktestConfig | None = None, strategy: Any = None):
        self.config = config or BacktestConfig()
        self._strategy_override = strategy
        self.strategy = strategy or HtfSweepCisdStrategy()
        self.risk = RiskEngine(AppConfig(
            mode=TradingMode.PAPER,
            symbols=(SymbolConfig(SYMBOL, STRATEGY_ID),),
            risk_per_trade=self.config.risk_per_trade,
            daily_loss_limit=self.config.daily_loss_limit,
            max_daily_trades=self.config.max_daily_trades,
            max_notional_usdt=self.config.max_notional_usdt,
            max_consecutive_losses=self.config.max_consecutive_losses,
        ))

    def run(self, candles: list[Candle], *, data_hash: str | None = None) -> dict[str, Any]:
        self.strategy = self._strategy_override or HtfSweepCisdStrategy()
        ordered = validate_candles(candles)
        if len(ordered) < 2:
            raise ValueError("backtest requires at least two completed candles")
        for candle in ordered:
            values = (candle.open, candle.high, candle.low, candle.close, candle.volume)
            if candle.timestamp <= 0 or not all(math.isfinite(value) for value in values):
                raise ValueError("candles must have positive timestamps and finite OHLCV values")
        if any(
            current.timestamp - previous.timestamp != BAR_MILLISECONDS
            for previous, current in zip(ordered, ordered[1:])
        ):
            raise ValueError("15-minute replay data must be contiguous with no missing bars")

        equity = self.config.initial_equity
        peak_equity = equity
        max_drawdown = 0.0
        daily_pnl: dict[str, float] = {}
        daily_trades: dict[str, int] = {}
        consecutive_losses = 0
        position: dict[str, Any] | None = None
        pending: dict[str, Any] | None = None
        trades: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        fees_paid = 0.0
        funding_paid = 0.0

        for index, candle in enumerate(ordered):
            day = datetime.fromtimestamp(candle.timestamp / 1000, tz=timezone.utc).date().isoformat()

            if position is None and pending is not None:
                age = index - pending["signal_index"]
                if age > self.config.pending_expiry_bars:
                    events.append({"timestamp": candle.timestamp, "type": "ENTRY_EXPIRED"})
                    pending = None
                elif self._entry_touched(pending, candle):
                    entry_price = self._entry_fill(pending, candle)
                    signal: dict[str, Any] = pending["signal"]
                    decision = self.risk.approve(
                        Signal(
                            symbol=SYMBOL, strategy_id=STRATEGY_ID,
                            side=signal["side"], candle_timestamp=signal["timestamp"],
                            reason="historical replay", metadata=signal,
                            strategy_version=STRATEGY_VERSION,
                        ),
                        equity=equity,
                        entry_price=entry_price,
                        stop_price=float(signal["stop_price"]),
                        open_positions=0,
                        daily_pnl=daily_pnl.get(day, 0.0),
                        daily_trades=daily_trades.get(day, 0),
                        data_fresh=True,
                        reconciliation_healthy=True,
                        consecutive_losses=consecutive_losses,
                        round_trip_fee_rate=(
                            self.config.taker_fee_rate + self.config.slippage_bps / 10_000
                        ),
                    )
                    quantity = self._round_quantity(decision.quantity) if decision.approved else 0.0
                    if quantity * entry_price < self.config.min_notional_usdt:
                        quantity = 0.0
                    if quantity:
                        direction = 1 if signal["side"] == "LONG" else -1
                        entry_fee = quantity * entry_price * (
                            self.config.taker_fee_rate if signal["market_entry"]
                            else self.config.maker_fee_rate
                        )
                        position = {
                            "trade_id": len(trades) + 1,
                            "side": signal["side"],
                            "direction": direction,
                            "quantity": quantity,
                            "remaining": quantity,
                            "entry_price": entry_price,
                            "stop_price": float(signal["stop_price"]),
                            "targets": [float(x) for x in signal["take_profit_prices"]],
                            "target_index": 0,
                            "entry_time": candle.timestamp,
                            "signal_time": signal["timestamp"],
                            "gross_pnl": 0.0,
                            "net_pnl": -entry_fee,
                            "fees": entry_fee,
                            "funding": 0.0,
                            "exit_fills": [],
                        }
                        equity -= entry_fee
                        fees_paid += entry_fee
                        daily_trades[day] = daily_trades.get(day, 0) + 1
                        events.append({
                            "timestamp": candle.timestamp, "type": "ENTRY_FILLED",
                            "side": signal["side"], "price": entry_price, "quantity": quantity,
                        })
                    else:
                        events.append({
                            "timestamp": candle.timestamp, "type": "ENTRY_REJECTED",
                            "reason": decision.reason if not decision.approved else "below minimum notional",
                        })
                    pending = None

            if position is not None:
                if self._is_funding_time(candle.timestamp):
                    funding = (
                        position["remaining"] * candle.close
                        * self.config.funding_rate_per_event * position["direction"]
                    )
                    position["funding"] += funding
                    position["net_pnl"] -= funding
                    equity -= funding
                    funding_paid += funding

                exit_fill = self._resolve_exit(position, candle)
                if exit_fill is not None:
                    price, quantity, reason, taker = exit_fill
                    gross = (price - position["entry_price"]) * quantity * position["direction"]
                    fee_rate = self.config.taker_fee_rate if taker else self.config.maker_fee_rate
                    fee = quantity * price * fee_rate
                    position["gross_pnl"] += gross
                    position["net_pnl"] += gross - fee
                    position["fees"] += fee
                    position["remaining"] -= quantity
                    position["exit_fills"].append({
                        "timestamp": candle.timestamp, "price": price,
                        "quantity": quantity, "reason": reason,
                    })
                    equity += gross - fee
                    fees_paid += fee
                    events.append({
                        "timestamp": candle.timestamp, "type": reason,
                        "price": price, "quantity": quantity,
                    })
                    if position["remaining"] <= max(1e-10, position["quantity"] * 1e-9):
                        trade = self._finalize_trade(position, candle.timestamp)
                        trades.append(trade)
                        daily_pnl[day] = daily_pnl.get(day, 0.0) + trade["net_pnl"]
                        consecutive_losses = consecutive_losses + 1 if trade["net_pnl"] < 0 else 0
                        position = None

            if position is not None:
                mark = candle.low if position["direction"] > 0 else candle.high
                unrealized = (mark - position["entry_price"]) * position["remaining"] * position["direction"]
                adverse_equity = equity + unrealized
            else:
                adverse_equity = equity
            peak_equity = max(peak_equity, adverse_equity)
            if peak_equity > 0:
                max_drawdown = max(max_drawdown, (peak_equity - adverse_equity) / peak_equity)

            result = self.strategy.process(candle)
            if position is None and pending is None and result and result.get("kind") == "SIGNAL":
                pending = {"signal": result, "signal_index": index}
                events.append({
                    "timestamp": candle.timestamp, "type": "SIGNAL",
                    "side": result["side"], "market_entry": bool(result["market_entry"]),
                })

        if position is not None:
            last = ordered[-1]
            price = self._slipped(last.close, position["direction"], is_entry=False)
            quantity = position["remaining"]
            gross = (price - position["entry_price"]) * quantity * position["direction"]
            fee = quantity * price * self.config.taker_fee_rate
            position["gross_pnl"] += gross
            position["net_pnl"] += gross - fee
            position["fees"] += fee
            position["remaining"] = 0.0
            position["exit_fills"].append({
                "timestamp": last.timestamp, "price": price,
                "quantity": quantity, "reason": "END_OF_DATA",
            })
            equity += gross - fee
            fees_paid += fee
            trades.append(self._finalize_trade(position, last.timestamp))
            peak_equity = max(peak_equity, equity)
            if peak_equity > 0:
                max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity)
        if pending is not None:
            events.append({
                "timestamp": ordered[-1].timestamp,
                "type": "ENTRY_UNFILLED_AT_END",
                "signal_timestamp": pending["signal"]["timestamp"],
            })

        gross_wins = sum(max(0.0, trade["net_pnl"]) for trade in trades)
        gross_losses = abs(sum(min(0.0, trade["net_pnl"]) for trade in trades))
        config_data = asdict(self.config)
        config_hash = hashlib.sha256(
            json.dumps(config_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        resolved_data_hash = data_hash or self._hash_candles(ordered)
        run_id = hashlib.sha256(
            f"{resolved_data_hash}:{config_hash}:{STRATEGY_ID}:{STRATEGY_VERSION}".encode("utf-8")
        ).hexdigest()[:20]
        return {
            "run_id": run_id,
            "strategy_id": STRATEGY_ID,
            "strategy_version": STRATEGY_VERSION,
            "symbol": SYMBOL,
            "timeframe": "15m",
            "data_hash": resolved_data_hash,
            "config_hash": config_hash,
            "assumptions": config_data,
            "execution_model": {
                "signal_at_bar_close": True,
                "entries_begin_on_next_bar": True,
                "same_bar_stop_and_target": "stop first",
                "partial_take_profits": [1 / 3, 1 / 3, 1 / 3],
                "funding_timestamps": "UTC 00:00, 08:00, 16:00",
                "end_of_data": "close any open position at final close with taker fee and configured slippage",
            },
            "bars": len(ordered),
            "start_timestamp": ordered[0].timestamp,
            "end_timestamp": ordered[-1].timestamp,
            "metrics": {
                "initial_equity": self.config.initial_equity,
                "final_equity": equity,
                "net_pnl": equity - self.config.initial_equity,
                "return_pct": (equity / self.config.initial_equity - 1) * 100,
                "max_drawdown_pct": max_drawdown * 100,
                "trades": len(trades),
                "wins": sum(trade["net_pnl"] > 0 for trade in trades),
                "losses": sum(trade["net_pnl"] < 0 for trade in trades),
                "win_rate_pct": (
                    sum(trade["net_pnl"] > 0 for trade in trades) / len(trades) * 100
                    if trades else 0.0
                ),
                "profit_factor": gross_wins / gross_losses if gross_losses else None,
                "fees_paid": fees_paid,
                "funding_paid": funding_paid,
            },
            "trades": trades,
            "events": events,
        }

    def _entry_touched(self, pending: dict[str, Any], candle: Candle) -> bool:
        signal = pending["signal"]
        if signal["market_entry"]:
            return True
        entry = float(signal["entry_price"])
        return candle.low <= entry if signal["side"] == "LONG" else candle.high >= entry

    def _entry_fill(self, pending: dict[str, Any], candle: Candle) -> float:
        signal = pending["signal"]
        if signal["market_entry"]:
            return self._slipped(candle.open, 1 if signal["side"] == "LONG" else -1, True)
        entry = float(signal["entry_price"])
        if signal["side"] == "LONG":
            return min(candle.open, entry)
        return max(candle.open, entry)

    def _resolve_exit(self, position: dict[str, Any], candle: Candle) -> tuple[float, float, str, bool] | None:
        direction = position["direction"]
        stop = position["stop_price"]
        stop_hit = candle.low <= stop if direction > 0 else candle.high >= stop
        targets = position["targets"]
        target_index = position["target_index"]
        next_target_hit = (
            target_index < len(targets)
            and (candle.high >= targets[target_index] if direction > 0 else candle.low <= targets[target_index])
        )
        if stop_hit:
            stop_price = min(candle.open, stop) if direction > 0 else max(candle.open, stop)
            return self._slipped(stop_price, direction, False), position["remaining"], "STOP_LOSS", True
        if next_target_hit:
            target = targets[target_index]
            price = max(candle.open, target) if direction > 0 else min(candle.open, target)
            if target_index == 0:
                quantity = min(position["remaining"], position["quantity"] / 3)
            elif target_index == 1:
                quantity = min(position["remaining"], position["quantity"] / 2)
            else:
                quantity = position["remaining"]
            position["target_index"] += 1
            return price, quantity, f"TAKE_PROFIT_{target_index + 1}", False
        return None

    def _slipped(self, price: float, direction: int, is_entry: bool) -> float:
        sign = direction if is_entry else -direction
        return price * (1 + sign * self.config.slippage_bps / 10_000)

    def _round_quantity(self, quantity: float) -> float:
        step = self.config.quantity_step
        return math.floor((quantity + 1e-12) / step) * step

    @staticmethod
    def _is_funding_time(timestamp: int) -> bool:
        value = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
        return value.minute == 0 and value.second == 0 and value.hour in {0, 8, 16}

    @staticmethod
    def _finalize_trade(position: dict[str, Any], closed_at: int) -> dict[str, Any]:
        return {
            "trade_id": position["trade_id"],
            "side": position["side"],
            "signal_time": position["signal_time"],
            "entry_time": position["entry_time"],
            "closed_at": closed_at,
            "entry_price": position["entry_price"],
            "quantity": position["quantity"],
            "gross_pnl": position["gross_pnl"],
            "net_pnl": position["net_pnl"],
            "fees": position["fees"],
            "funding": position["funding"],
            "exit_fills": position["exit_fills"],
        }

    @staticmethod
    def _hash_candles(candles: list[Candle]) -> str:
        payload = [
            [c.timestamp, c.open, c.high, c.low, c.close, c.volume]
            for c in candles
        ]
        return hashlib.sha256(
            json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()


def load_csv_candles(path: Path) -> tuple[list[Candle], str]:
    raw = path.read_bytes()
    data_hash = hashlib.sha256(raw).hexdigest()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("CSV file has no header")
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        timestamp_field = next(
            (fields[name] for name in ("timestamp", "time", "datetime", "date") if name in fields),
            None,
        )
        required = ("open", "high", "low", "close")
        if timestamp_field is None or any(name not in fields for name in required):
            raise ValueError("CSV must have timestamp/time and open, high, low, close columns")
        candles = []
        for row_number, row in enumerate(reader, start=2):
            try:
                timestamp = _parse_timestamp(row[timestamp_field])
                candles.append(Candle(
                    timestamp=timestamp,
                    open=float(row[fields["open"]]),
                    high=float(row[fields["high"]]),
                    low=float(row[fields["low"]]),
                    close=float(row[fields["close"]]),
                    volume=float(row[fields["volume"]]) if "volume" in fields and row.get(fields["volume"]) else 0.0,
                ))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"invalid candle row {row_number}: {exc}") from exc
    return validate_candles(candles), data_hash


def _parse_timestamp(raw: str) -> int:
    value = raw.strip()
    try:
        numeric = float(value)
    except ValueError:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    if numeric < 0:
        raise ValueError("timestamp cannot be negative")
    return int(numeric if numeric >= 100_000_000_000 else numeric * 1000)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run an isolated AetherForge historical replay.")
    parser.add_argument("--csv", required=True, type=Path, help="CSV with timestamp/open/high/low/close columns")
    parser.add_argument("--output", type=Path, default=ROOT / "backtest-results")
    args = parser.parse_args()
    candles, data_hash = load_csv_candles(args.csv)
    result = BacktestRunner().run(candles, data_hash=data_hash)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / f"{result['run_id']}.json").write_text(
        json.dumps(result, indent=2, allow_nan=False), encoding="utf-8"
    )
    print(json.dumps({"run_id": result["run_id"], "metrics": result["metrics"]}, indent=2))


if __name__ == "__main__":
    main()
