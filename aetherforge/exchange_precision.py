from __future__ import annotations
from decimal import Decimal, ROUND_DOWN

DEFAULTS = {
    "XRPUSDT": {"step": Decimal("0.1"), "tick": Decimal("0.0001"), "minQty": Decimal("0.1"), "minNotional": Decimal("5")},
}


def configure_symbol(symbol: str, *, step: str, tick: str, min_qty: str, min_notional: str) -> None:
    if symbol != "XRPUSDT":
        raise ValueError(f"unsupported symbol {symbol}")
    values = {
        "step": Decimal(step),
        "tick": Decimal(tick),
        "minQty": Decimal(min_qty),
        "minNotional": Decimal(min_notional),
    }
    if any(value <= 0 for value in values.values()):
        raise ValueError("exchange precision filters must be positive")
    DEFAULTS[symbol] = values


def _filters_for(symbol: str) -> dict[str, Decimal]:
    try:
        return DEFAULTS[symbol]
    except KeyError as exc:
        raise ValueError(f"unknown symbol {symbol}") from exc


def quantize_qty(symbol: str, qty: float) -> float:
    cfg = _filters_for(symbol)
    step = cfg["step"]
    d = (Decimal(str(qty)) / step).to_integral_value(rounding=ROUND_DOWN) * step
    return float(d)


def quantize_price(symbol: str, price: float) -> float:
    cfg = _filters_for(symbol)
    tick = cfg["tick"]
    d = (Decimal(str(price)) / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    return float(d)


def validate(symbol: str, qty: float, price: float) -> tuple[bool, str]:
    cfg = _filters_for(symbol)
    if qty < float(cfg["minQty"]) - 1e-9:
        return False, f"qty {qty} below minQty {cfg['minQty']}"
    if qty * price < float(cfg["minNotional"]) - 1e-9:
        return False, f"notional {qty*price:.2f} below min {cfg['minNotional']}"
    return True, "ok"
