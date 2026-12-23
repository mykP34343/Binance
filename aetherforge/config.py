"""Central configuration. Runtime defaults are deliberately paper-first."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STRATEGY_ID = "HTF_SWEEP_CISD_SAFE"
STRATEGY_VERSION = "1.0"


class TradingMode(StrEnum):
    PAPER = "PAPER"
    TESTNET = "TESTNET"
    LIVE = "LIVE"


def env_value(name: str, default: str) -> str:
    value = os.getenv(name)
    if value:
        return value.strip().strip('"').strip("'")
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, candidate = line.split("=", 1)
                if key.strip() == name:
                    return candidate.strip().strip('"').strip("'")
    return default


@dataclass(frozen=True)
class SymbolConfig:
    symbol: str
    strategy_id: str
    timeframe: str = "15m"
    enabled: bool = True


@dataclass(frozen=True)
class AppConfig:
    mode: TradingMode
    symbols: tuple[SymbolConfig, ...]
    account_id: str = ""
    database_url: str = ""
    paper_starting_equity: float = 10000.0
    risk_per_trade: float = 0.01
    daily_loss_limit: float = 0.03
    max_portfolio_risk: float = 0.05
    max_concurrent_positions: int = 2
    max_daily_trades: int = 20
    max_notional_usdt: float = 1000.0
    data_stale_seconds: int = 120
    max_consecutive_losses: int = 3
    lease_ttl_seconds: int = 30
    lease_heartbeat_seconds: int = 5
    strategy1_allocation_pct: float = 0.5
    strategy2_allocation_pct: float = 0.5
    strategy2_leverage_cap: float = 3.0
    strategy2_live_confirmation: bool = False
    strategy2_stop_unvalidated_ack: bool = False
    combined_max_daily_loss_pct: float = 2.0
    max_drawdown_halt_pct: float = 15.0
    recv_window_ms: int = 5000
    enable_auto_backup: bool = True
    backup_interval_seconds: int = 3600


def load_config() -> AppConfig:
    mode = TradingMode(env_value("TRADING_MODE", "PAPER").upper())
    return AppConfig(
        mode=mode,
        symbols=(SymbolConfig("XRPUSDT", STRATEGY_ID, "15m"),),
        account_id=env_value("TRADING_ACCOUNT_ID", ""),
        database_url=env_value("DATABASE_URL", ""),
        paper_starting_equity=float(env_value("PAPER_INITIAL_EQUITY", "10000")),
        risk_per_trade=float(env_value("RISK_PER_TRADE", "0.01")),
        daily_loss_limit=float(env_value("DAILY_LOSS_LIMIT", "0.03")),
        max_portfolio_risk=float(env_value("MAX_PORTFOLIO_RISK", "0.05")),
        max_concurrent_positions=int(env_value("MAX_CONCURRENT_POSITIONS", "2")),
        max_daily_trades=int(env_value("MAX_DAILY_TRADES", "20")),
        max_notional_usdt=float(env_value("MAX_NOTIONAL_USDT", "1000")),
        data_stale_seconds=int(env_value("DATA_STALE_SECONDS", "120")),
        max_consecutive_losses=int(env_value("MAX_CONSECUTIVE_LOSSES", "3")),
        lease_ttl_seconds=int(env_value("LEASE_TTL_SECONDS", "30")),
        lease_heartbeat_seconds=int(env_value("LEASE_HEARTBEAT_SECONDS", "5")),
        strategy1_allocation_pct=float(env_value("STRATEGY1_ALLOCATION_PCT", "0.5")),
        strategy2_allocation_pct=float(env_value("STRATEGY2_ALLOCATION_PCT", "0.5")),
        strategy2_leverage_cap=float(env_value("STRATEGY2_LEVERAGE_CAP", "3.0")),
        strategy2_live_confirmation=env_value("STRATEGY2_LIVE_CONFIRMATION", "false").lower() == "true",
        strategy2_stop_unvalidated_ack=env_value("STRATEGY2_STOP_UNVALIDATED_ACK", "false").lower() == "true",
        combined_max_daily_loss_pct=float(env_value("COMBINED_MAX_DAILY_LOSS_PCT", "2.0")),
        max_drawdown_halt_pct=float(env_value("MAX_DRAWDOWN_HALT_PCT", "15.0")),
        recv_window_ms=int(env_value("BINANCE_RECV_WINDOW_MS", "5000")),
        enable_auto_backup=env_value("ENABLE_AUTO_BACKUP", "true").lower() == "true",
        backup_interval_seconds=int(env_value("BACKUP_INTERVAL_SECONDS", "3600")),
    )


def validate_live_environment(config: AppConfig) -> None:
    if config.mode is not TradingMode.LIVE:
        return
    required = ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    missing = [name for name in required if not env_value(name, "")]
    if not config.database_url:
        missing.append("DATABASE_URL")
    if not config.account_id:
        missing.append("TRADING_ACCOUNT_ID")
    if missing:
        raise RuntimeError("live startup missing required configuration: " + ", ".join(missing))
    if env_value("ENABLE_LIVE_TRADING", "false").lower() != "true":
        raise RuntimeError("live startup requires ENABLE_LIVE_TRADING=true")
    if env_value("LIVE_CONFIRMATION", "false").lower() != "true":
        raise RuntimeError("live startup requires LIVE_CONFIRMATION=true")
    if config.lease_ttl_seconds < 15 or config.lease_heartbeat_seconds < 5 or config.lease_heartbeat_seconds >= config.lease_ttl_seconds:
        raise RuntimeError("lease timing must use a TTL of at least 15s and a heartbeat of at least 5s below the TTL")
    if config.max_consecutive_losses < 1:
        raise RuntimeError("MAX_CONSECUTIVE_LOSSES must be at least 1")
    if not 0 < config.risk_per_trade <= 0.01:
        raise RuntimeError("RISK_PER_TRADE must be greater than 0 and no more than 1%")
