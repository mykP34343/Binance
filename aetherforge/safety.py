"""Hard-coded safety gate. No live order can ever be placed unless this flag is True.

This module exists to make "live trading disabled" a property of the source code,
not just an environment variable. A bug in env loading, a leaked .env file, or
a hostile environment override must NEVER be sufficient to arm live trading.

To arm live trading you must:
  1. Set TRADING_MODE=LIVE in .env
  2. Set ENABLE_LIVE_TRADING=true in .env
  3. Set LIVE_CONFIRMATION=true in .env
  4. Edit this file and change ``LIVE_ARMED`` to True
  5. Restart the application

Until all five steps are completed the order path is unconditionally blocked.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import env_value


# HARD KILL SWITCH.
# Source-of-truth gate. Default is False. Do not set this to True by accident.
LIVE_ARMED: bool = False


@dataclass(frozen=True)
class SafetyReport:
    """Snapshot of every gate that controls whether a live order is allowed."""

    live_armed: bool
    trading_mode: str
    enable_live_trading: bool
    live_confirmation: bool
    live_trading_allowed: bool
    block_reason: str


def evaluate_safety(mode_value: str) -> SafetyReport:
    """Return the live-trading verdict. Pure function, easy to unit test."""
    mode = (mode_value or "PAPER").upper()
    enable_flag = env_value("ENABLE_LIVE_TRADING", "false").lower() == "true"
    confirm_flag = env_value("LIVE_CONFIRMATION", "false").lower() == "true"
    allowed = LIVE_ARMED and mode == "LIVE" and enable_flag and confirm_flag
    if LIVE_ARMED and not allowed:
        reason = (
            f"LIVE_ARMED=True but env gates are incomplete "
            f"(mode={mode}, enable={enable_flag}, confirm={confirm_flag})"
        )
    elif not LIVE_ARMED and mode == "LIVE":
        reason = "LIVE trades are blocked: aetherforge.safety.LIVE_ARMED is False"
    elif not LIVE_ARMED:
        reason = "LIVE trades are blocked: aetherforge.safety.LIVE_ARMED is False"
    else:
        reason = "all gates satisfied"
    return SafetyReport(
        live_armed=LIVE_ARMED,
        trading_mode=mode,
        enable_live_trading=enable_flag,
        live_confirmation=confirm_flag,
        live_trading_allowed=allowed,
        block_reason=reason,
    )


class LiveArmedError(RuntimeError):
    """Raised when an order path was asked to act on LIVE mode while LIVE_ARMED is False."""


def assert_can_submit_live(mode_value: str) -> None:
    """Raise if a live order would be submitted while the gate is closed."""
    report = evaluate_safety(mode_value)
    if not report.live_trading_allowed:
        raise LiveArmedError(report.block_reason)
