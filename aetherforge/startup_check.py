"""One-shot startup safety verification. Importable, callable, testable.

Run via ``python -m aetherforge.startup_check`` or call ``run()`` from your
process. The check never raises for normal operation; it returns a structured
report and only raises if LIVE mode is requested while the code gate is closed
AND the caller asked for strict mode.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .config import TradingMode
from .runtime import TradingRuntime
from .safety import evaluate_safety


@dataclass
class StartupReport:
    mode: str
    live_armed: bool
    live_trading_allowed: bool
    block_reason: str
    new_entries_halted: bool
    symbols: list[str]
    risk_limits: dict[str, float]

    def to_dict(self) -> dict:
        return asdict(self)


def run(*, strict: bool = False) -> StartupReport:
    runtime = TradingRuntime()
    safety = evaluate_safety(runtime.config.mode.value)
    snapshot = runtime.snapshot()
    report = StartupReport(
        mode=safety.trading_mode,
        live_armed=safety.live_armed,
        live_trading_allowed=safety.live_trading_allowed,
        block_reason=safety.block_reason,
        new_entries_halted=snapshot["new_entries_halted"],
        symbols=[item["symbol"] for item in snapshot["symbols"]],
        risk_limits={
            "risk_per_trade": runtime.config.risk_per_trade,
            "daily_loss_limit": runtime.config.daily_loss_limit,
            "max_notional_usdt": runtime.config.max_notional_usdt,
            "max_daily_trades": runtime.config.max_daily_trades,
            "max_portfolio_risk": runtime.config.max_portfolio_risk,
        },
    )
    if strict and report.mode == TradingMode.LIVE.value and not report.live_armed:
        raise RuntimeError(
            "LIVE mode requested but aetherforge.safety.LIVE_ARMED is False. "
            "Edit aetherforge/safety.py and set LIVE_ARMED=True to arm live trading."
        )
    return report


def banner(report: StartupReport) -> str:
    armed = "ARMED" if report.live_trading_allowed else "BLOCKED"
    lines = [
        "====================================================================",
        "  AETHERFORGE STARTUP",
        "====================================================================",
        f"  Mode:                    {report.mode}",
        f"  Live trading:            {armed}",
        f"  Block reason:            {report.block_reason}",
        f"  New entries halted:      {report.new_entries_halted}",
        f"  Symbols:                 {', '.join(report.symbols)}",
        f"  Risk per trade:          {report.risk_limits['risk_per_trade']}",
        f"  Daily loss limit:        {report.risk_limits['daily_loss_limit']}",
        f"  Max notional (USDT):     {report.risk_limits['max_notional_usdt']}",
        f"  Max daily trades:        {report.risk_limits['max_daily_trades']}",
        f"  Max portfolio risk:      {report.risk_limits['max_portfolio_risk']}",
        "====================================================================",
    ]
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    print(banner(run()))
