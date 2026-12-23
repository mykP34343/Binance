"""Dynamic position sizing helpers: ATR volatility scaling and drawdown throttling."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DynamicSizingResult:
    base_risk_pct: float
    effective_risk_pct: float
    volatility_multiplier: float
    drawdown_multiplier: float
    reason: str


def drawdown_throttle_multiplier(
    current_drawdown_pct: float,
    *,
    warn_drawdown_pct: float = 5.0,
    severe_drawdown_pct: float = 10.0,
    halt_drawdown_pct: float = 15.0,
) -> float:
    """Gradually reduce risk as account drawdown deepens; 0.0 halts new entries."""
    dd = max(0.0, float(current_drawdown_pct))
    if dd >= halt_drawdown_pct:
        return 0.0
    if dd >= severe_drawdown_pct:
        return 0.25
    if dd >= warn_drawdown_pct:
        return 0.5
    return 1.0


def atr_volatility_multiplier(
    current_atr: float | None,
    baseline_atr: float | None,
    *,
    min_multiplier: float = 0.5,
    max_multiplier: float = 1.25,
) -> float:
    """Scale risk inversely with ATR relative to its baseline (bounded)."""
    if not current_atr or not baseline_atr or current_atr <= 0 or baseline_atr <= 0:
        return 1.0
    raw = baseline_atr / current_atr
    return max(min_multiplier, min(max_multiplier, raw))


def compute_dynamic_risk_pct(
    base_risk_pct: float,
    *,
    current_drawdown_pct: float = 0.0,
    current_atr: float | None = None,
    baseline_atr: float | None = None,
    warn_drawdown_pct: float = 5.0,
    severe_drawdown_pct: float = 10.0,
    halt_drawdown_pct: float = 15.0,
) -> DynamicSizingResult:
    if base_risk_pct <= 0:
        return DynamicSizingResult(base_risk_pct, 0.0, 1.0, 0.0, "base risk <= 0")
    dd_mult = drawdown_throttle_multiplier(
        current_drawdown_pct,
        warn_drawdown_pct=warn_drawdown_pct,
        severe_drawdown_pct=severe_drawdown_pct,
        halt_drawdown_pct=halt_drawdown_pct,
    )
    vol_mult = atr_volatility_multiplier(current_atr, baseline_atr)
    effective = base_risk_pct * dd_mult * vol_mult
    if dd_mult == 0.0:
        reason = f"drawdown {current_drawdown_pct:.2f}% >= halt threshold {halt_drawdown_pct:.2f}%"
    elif dd_mult < 1.0:
        reason = f"drawdown throttled ({dd_mult:.2f}x) and volatility scaled ({vol_mult:.2f}x)"
    else:
        reason = f"normal risk with volatility scale {vol_mult:.2f}x"
    return DynamicSizingResult(
        base_risk_pct=base_risk_pct,
        effective_risk_pct=effective,
        volatility_multiplier=vol_mult,
        drawdown_multiplier=dd_mult,
        reason=reason,
    )
