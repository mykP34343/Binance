# AetherForge Trading Service

## Scope

AetherForge runs **Strategy 1: HTF Sweep CISD** (`HTF_SWEEP_CISD_SAFE` v1.0) on XRPUSDT 15-minute completed candles. The browser dashboard is an operator monitor, not a trading client. Trading is fail-closed until startup validation, broker reconciliation, state recovery, warm-up, and account-lease acquisition all succeed.

The dashboard also lists **Strategy 2: Friday 24h Long Research**, an XRPUSDT 1h offline backtest. It can run its 15 stop-loss/continuation research configurations from an uploaded OHLC CSV; the CSV's market symbol is not validated, and the strategy is not connected to live or paper execution.

## Runtime components

- `server.py` serves the dashboard and coordinates startup.
- `aetherforge/htf_sweep_cisd.py` contains the incremental strategy and serializable state.
- `aetherforge/live_strategy.py` handles persisted signal cursors, risk checks, deterministic order IDs, and protective exits.
- `aetherforge/paper_broker.py` simulates and persists virtual entries, limit fills, protective exits, positions, fees, and account equity without private exchange calls.
- `aetherforge/execution.py` is the order-management boundary.
- `aetherforge/reconciliation.py` checks local virtual state in PAPER and broker positions/orders in live modes.
- `aetherforge/lease.py` and `aetherforge/startup.py` enforce exclusive account ownership and ordered activation.
- `aetherforge/postgres_store.py` is shared production persistence. `aetherforge/store.py` is SQLite for development/tests.

## Startup and recovery

Startup performs these steps strictly in order:

1. Load and validate configuration.
2. Initialize logging and persistent storage.
3. Verify Binance Futures credentials and load current XRPUSDT exchange filters.
4. Reconcile all broker positions and open orders. Any non-XRP position/order or unmatched XRP state blocks live trading for manual review.
5. Restore the active strategy namespace and archive obsolete runtime snapshots without deleting trade history.
6. Warm the strategy with completed candles and validate state-cursor continuity/freshness.
7. Acquire the shared account lease.
8. Enable the trading gate and start the strategy.

Startup failures leave a read-only dashboard. A candle gap, unknown broker order, account mismatch, persistent halt, or lease loss blocks new entries. The API does not provide a manual resume bypass.

## Production deployment

Use one central server, shared PostgreSQL, a stable `TRADING_ACCOUNT_ID`, Binance Futures credentials, and explicit `TRADING_MODE=LIVE`, `ENABLE_LIVE_TRADING=true`, and `LIVE_CONFIRMATION=true`. Put the server behind a private network/VPN and firewall. Never run the trading server on phones; phones connect as dashboard clients.

All old server processes must be stopped before upgrading. Existing legacy state files have been moved to `legacy_strategy_state_archive/` for operator review. Broker trade history is not deleted. Unmatched broker state remains a hard startup block.

The lease defaults to a 30-second TTL and a 5-second heartbeat. A standby instance cannot place orders. After a primary crash, a standby may take over only after lease expiry and a successful full preflight. Never use separate databases for server instances trading the same account.

`PAPER` mode runs Strategy 1 with a persistent virtual account in local SQLite. The default initial equity is `$10,000` (`PAPER_INITIAL_EQUITY`); an existing paper account keeps its stored starting balance. Paper execution uses signal-close market fills, later-candle OHLC limit/stop/target checks, stop-first same-candle resolution, 0.05% fees per fill, and no slippage/funding model. It does not call private Binance account, position, order, cancel, or user-trade endpoints. `TESTNET` is rejected until a dedicated testnet exchange adapter exists.

## Risk and exchange handling

The defaults cap risk at 1% equity per trade, daily loss at 3%, and halt after three consecutive losing trades. Exchange precision is fetched at startup; unsupported symbols are rejected. Entry orders use deterministic client IDs and persistent reservations. If an order outcome is uncertain, the system reconciles rather than blindly resubmitting.

## Tests

Run:

```powershell
python -m unittest -v test_trading_safety_runtime test_aetherforge_core test_aetherforge_safety test_endpoints
```

The tests cover startup ordering/failure, account lease exclusion, persisted-state archival while retaining trade history, order idempotency, and disabled legacy/manual-order routes. Broker integration still requires a controlled exchange environment for live acceptance testing.
