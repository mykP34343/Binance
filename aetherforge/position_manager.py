from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from .execution import ExchangeClient

@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: float
    side: str
    entry_price: float
    mark_price: float
    unrealized_pnl: float
    leverage: int = 0

class PositionManager:
    def __init__(self, exchange: ExchangeClient):
        self.exchange = exchange

    def fetch(self, symbol: str, side: str | None = None) -> Position | None:
        try:
            if side and hasattr(self.exchange, "position"):
                try:
                    p = self.exchange.position(symbol, side=side)
                except TypeError:
                    p = self.exchange.position(symbol)
            else:
                p = self.exchange.position(symbol)
        except Exception as exc:
            raise RuntimeError(f"position lookup failed for {symbol}: {exc}") from exc
        if isinstance(p, list):
            matching = [
                item for item in p
                if isinstance(item, dict)
                and item.get("symbol", symbol) == symbol
                and float(item.get("positionAmt", 0) or 0) != 0
                and (side is None or item.get("positionSide") == side)
            ]
            if len(matching) > 1:
                raise RuntimeError(f"multiple positions returned for {symbol} {side or 'account'}")
            p = matching[0] if matching else {"symbol": symbol, "positionAmt": "0"}
        if not isinstance(p, dict) or p.get("error"):
            raise RuntimeError(f"position lookup returned invalid state for {symbol}: {p!r}")
        amt = float(p.get("positionAmt", 0) or 0)
        pos_side = p.get("positionSide") or ("LONG" if amt > 0 else "SHORT")
        if side and pos_side != side:
            return None
        if amt == 0:
            return None
        pnl = float(p.get("unrealizedProfit") or p.get("unRealizedProfit") or 0)
        return Position(symbol=symbol, quantity=abs(amt), side=pos_side, entry_price=float(p.get("entryPrice", 0) or 0), mark_price=float(p.get("markPrice", 0) or 0), unrealized_pnl=pnl, leverage=int(p.get("leverage", 20) or 20))

    def fetch_all(self, symbols: list[str]) -> dict[str, list[Position]]:
        result = {}
        for s in symbols:
            positions = []
            for s_side in ("LONG", "SHORT"):
                pos = self.fetch(s, side=s_side)
                if pos:
                    positions.append(pos)
            result[s] = positions
        return result

    def is_flat(self, symbol: str) -> bool:
        return self.fetch(symbol) is None

    def verify_zero(self, symbol: str) -> bool:
        pos = self.fetch(symbol)
        return pos is None
