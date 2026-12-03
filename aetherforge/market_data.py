"""Validated candle models and indicator calculations over completed candles."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    closed: bool = True


def validate_candles(candles: list[Candle]) -> list[Candle]:
    ordered = sorted(candles, key=lambda candle: candle.timestamp)
    if len({c.timestamp for c in ordered}) != len(ordered):
        raise ValueError("duplicate candle timestamps")
    for candle in ordered:
        if not candle.closed:
            raise ValueError("forming candles are not valid for signals")
        if candle.low <= 0 or candle.high < candle.low or candle.open <= 0 or candle.close <= 0:
            raise ValueError("invalid OHLC values")
        if candle.volume < 0:
            raise ValueError("invalid volume")
    return ordered
