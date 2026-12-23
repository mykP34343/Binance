# Binance

# AetherForge Project Context

## Current system

- **Strategy 1: HTF Sweep CISD** (`HTF_SWEEP_CISD_SAFE`), version `1.0`, is the only runtime strategy.
- **Strategy 2: Friday 24h Long Research** is an offline XRPUSDT 1h backtest. Upload hourly OHLC CSV from the Strategy 2 tab to run all 15 stop-loss/continuation configurations; the CSV symbol is not validated, and results are research-only—not connected to live or paper execution.
- One instrument/timeframe: XRPUSDT, completed 15-minute Binance USD-M Futures candles.
- Live trading is gated by ordered startup, successful broker reconciliation, persisted strategy state, and a shared account lease.
- PAPER mode runs Strategy 1 against a persistent virtual account; it never reads private Binance account/position/order endpoints or submits exchange orders. The default starting equity is `$10,000` and can be set with `PAPER_INITIAL_EQUITY` for a new paper account.
- PAPER market entries fill at the signal candle close; limit entries fill when a later completed candle crosses the limit (with an open-price improvement on gaps). Protective stop/target orders are virtual; if both stop and target touch in one candle, stop wins. Gap-through exits fill at the candle open. Fees are modeled at 0.05% per fill; slippage and funding are not modeled.
- Stopping PAPER entries does not abandon an open virtual position: the loop keeps processing its protective orders until the trade closes. Strategy 2 remains research-only.
- Phones are read-only dashboard clients. They must not run strategy processes or use manual order endpoints.
- Production multi-server state and lease storage use PostgreSQL. SQLite is for local development and tests only.

## Key modules

| Module | Responsibility |
| --- | --- |
| `server.py` | HTTP dashboard, exchange access, broker-wide startup reconciliation, and startup wiring. |
| `aetherforge/htf_sweep_cisd.py` | Incremental, snapshot-capable strategy logic and its fixed parameters. |
| `aetherforge/live_strategy.py` | Persisted signal processing, risk sizing, idempotent entry/protection orders, and recovery behavior. |
| `aetherforge/store.py` | SQLite development/test schema and transactional runtime, signal, order, and lease records. |
| `aetherforge/postgres_store.py` | Shared production persistence, signal/order reservations, runtime archive, and account lease. |
| `aetherforge/lease.py` | Instance identity, lease renewal, and process-local fail-closed trading gate. |
| `aetherforge/startup.py` | Required startup ordering and fail-closed activation. |
| `aetherforge/execution.py` | Exchange order boundary and deterministic client-order-ID idempotency. |
| `aetherforge/reconciliation.py` | Conservative local-versus-broker position/order reconciliation. |
| `aetherforge/risk.py` | Risk approval, limits, and loss-streak guard. |
| `aetherforge/config.py` | Single strategy/account configuration and LIVE environment validation. |
| `index.html`, `app.js`, `styles.css` | Browser dashboard; no trading logic runs in the browser. |

## Startup order

1. Load and validate mode/account/credentials/shared database configuration.
2. Initialize logging and persistent storage.
3. Verify Binance credentials and load live XRPUSDT exchange filters.
4. Reconcile all broker positions and orders; unmanaged state blocks startup.
5. Restore the current strategy namespace and archive obsolete runtime snapshots.
6. Warm up from completed candles and validate cursor continuity and data freshness.
7. Acquire/renew the persistent account lease.
8. Enable the gate and start the strategy only after all previous steps succeed.

Any error leaves live trading disabled. Unknown broker state and candle gaps require operator review; never bypass recovery by clearing state or replaying orders.

## Safe operations

- Start with `python server.py`.
- Live order execution is hard-disabled in source by default (`aetherforge/safety.py`). The dashboard reports LIVE only when the hard gate, startup gate, mode, and confirmation flags all agree.
- PAPER is a local simulation, not an exchange account or a prediction of live fills. It requires public market data and reports virtual account state only.
- Historical candle replay is available separately: `python -m aetherforge.backtest --csv path\to\15m-candles.csv`. CSV columns must include `timestamp` (or `time`/`datetime`/`date`), `open`, `high`, `low`, and `close`; data must be contiguous 15-minute candles. Reports are written under `backtest-results\` and the dashboard displays the latest report summary.
- Strategy 2 is based on `D:\SOL_REGIME - Copy\strategy - 2\completed final.py` and is available in the dedicated Strategy 2 tab and as `python -m aetherforge.friday_research --csv path\to\hourly-candles.csv`. It accepts UTF-8 OHLC CSV with timestamp/time/date and open/high/low/close columns, supports epoch seconds/milliseconds or ISO timestamps, and processes uploads without storing the source file. It is not a live strategy or PAPER simulator and cannot place orders.
- Replay signals are evaluated at candle close and entries begin on the next bar. If a bar touches both stop and target, the stop is assumed first. Fee, slippage, funding, risk, and equity assumptions are stored with each run; input and configuration SHA-256 hashes make identical runs reproducible. These estimates are not evidence of future performance.
- `aetherforge.portfolio.IsolatedPortfolio` provides fixed capital allocations with no borrowing or automatic rebalancing. Only the existing XRPUSDT strategy is connected; multiple independent strategy runners are not yet enabled.
- Local PAPER SQLite state can be backed up and checked with `python -m aetherforge.backup --source aetherforge.db --output-dir backups` and `python -m aetherforge.backup --verify backups\backup-name.sqlite`. The command refuses to overwrite an existing backup and verifies SQLite integrity plus required tables. Protect these files as sensitive operational data. Production PostgreSQL backups must use the organization's database backup process; this utility does not restore databases.
- For isolated local PAPER runs, `AETHERFORGE_SQLITE_PATH` can point the app at a separate SQLite file; without it the app uses `aetherforge.db` in the project root.
- The emergency entry halt is a POST action. A GET request cannot change trading state.
- Trading-control POST requests are loopback-only by default. Remote dashboard devices are read-only; any deliberate remote controls require a configured `DASHBOARD_CONTROL_TOKEN`.
- For LIVE, use one central server with the same PostgreSQL database and `TRADING_ACCOUNT_ID` on every server instance. Connect mobile devices to the dashboard only.
- Keep the dashboard behind a VPN/private network and firewall; the HTTP dashboard is not an authentication layer.
- Stop all legacy deployments before upgrading. Old local strategy state is retained under `legacy_strategy_state_archive/` for review; broker history is not deleted.
- `TESTNET` is explicitly unsupported by the current exchange adapter and is rejected.
- Use `python -m unittest -v test_trading_safety_runtime test_aetherforge_core test_aetherforge_safety test_endpoints test_aetherforge_backtest test_aetherforge_friday_research test_aetherforge_portfolio test_aetherforge_backup` for focused checks.
