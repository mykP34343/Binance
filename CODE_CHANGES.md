# Code Changes Report

This report documents the code and documentation changes made to the Binance trading application.

## Strategy replacement

- Replaced legacy trading strategy usage with **Strategy 1: HTF Sweep CISD** (`HTF_SWEEP_CISD_SAFE`), version `1.0`.
- Added [aetherforge/htf_sweep_cisd.py](aetherforge/htf_sweep_cisd.py) as the incremental 15-minute XRPUSDT strategy engine.
- The strategy uses completed 15-minute candles, 4-hour HTF context, sweep and CISD setup logic, score thresholding, 1R/2R/3R targets, 60-bar pending expiry, 20-bar cooldown, and the configured three-consecutive-loss halt.
- Added persisted strategy snapshots so candle progress and internal strategy state can resume exactly after restart.
- Added **Strategy 2: Friday 24h Long Research** as an isolated XRPUSDT 1h CSV backtester based on the provided source. It evaluates all 15 stop-loss/continuation configurations from the Strategy 2 tab or CLI and cannot submit orders.

## Live execution

- Added [aetherforge/live_strategy.py](aetherforge/live_strategy.py) for persisted signal processing, entry protection, target orders, stop orders, pending actions, trade state, and partial-exit reconciliation.
- Added deterministic client order IDs derived from the strategy namespace, candle timestamp, and order role.
- Added order reservation and replay protection in [aetherforge/execution.py](aetherforge/execution.py).
- Added protective-order verification before continuing with an active trade.
- Updated partial take-profit handling to persist the remaining broker position quantity.
- Exit cleanup now cancels only strategy-owned protective orders that are still open.
- Added duplicate order suppression and broker order-status verification.

## Persistence

- Added [aetherforge/postgres_store.py](aetherforge/postgres_store.py) for shared PostgreSQL runtime state, trade history, order state, strategy state, lease state, and audit events.
- Updated [aetherforge/store.py](aetherforge/store.py) with SQLite runtime persistence, runtime archiving, signal commits, and order reservation.
- Strategy state uses the namespace `strategy:{strategy_id}:{strategy_version}:{account_id}`.
- Runtime state for obsolete strategy IDs or versions is archived rather than deleting broker trade history.

## Distributed single-active-instance lease

- Added [aetherforge/lease.py](aetherforge/lease.py).
- Each server or process has a unique instance ID.
- Account leases use persistent storage with a 30-second TTL and 5-second heartbeat.
- Standby instances cannot submit orders.
- A lost lease disables trading and starts the strategy stop/recovery path.
- Graceful shutdown releases the lease.

## Startup and reconciliation

- Added [aetherforge/startup.py](aetherforge/startup.py) for ordered fail-closed startup.
- Startup now runs configuration validation, logging/storage initialization, broker credential verification, reconciliation, state restoration, warm-up, and lease acquisition before enabling trading.
- Updated [server.py](server.py) so startup failures leave the dashboard in read-only mode.
- Added broker-wide reconciliation that blocks trading for unmanaged XRP or non-XRP positions and open orders.
- Added recovery mode behavior that prevents new entries until reconciliation succeeds.

## Server and dashboard

- Updated [server.py](server.py) to integrate the replacement strategy, startup coordinator, shared persistence, reconciliation loop, lease manager, and live strategy service.
- Removed active legacy strategy imports and manual trading paths.
- Disabled manual order placement, external signal injection, panic-close, and legacy bot endpoints.
- Added a persistent local PAPER broker with virtual market/limit fills, protective stop/target orders, partial exits, fee-aware equity/PnL, and order/position/trade reconciliation.
- Enabled Strategy 1 in PAPER mode after successful startup checks; stopping new entries keeps existing virtual protective exits running.
- Added sync timeout/retry/last-success diagnostics, separate signal/execution labels, and a timestamped Error Center with suggested actions.
- Updated [app.js](app.js), [index.html](index.html), and [styles.css](styles.css) for the single XRPUSDT runtime dashboard and separate Strategy 2 research runner.
- Preserved unrelated UI shell and infrastructure.

## Old strategy cleanup

- Removed active legacy strategy modules and bot entry files, including:
  - `fibonacci_live_bot.py`
  - `xrp_hmm_live_bot.py`
  - `aetherforge/strategy_runner.py`
  - `aetherforge/xrp_hmm.py`
  - `aetherforge/strategies.py`
  - `aetherforge/registry.py`
  - `aetherforge/symbol_engine.py`
  - `aetherforge/trade_manager.py`
- Removed the old Fibonacci backtest executable and XRP HMM strategy test.
- Moved legacy JSON state and the old XRP HMM model into [legacy_strategy_state_archive/](legacy_strategy_state_archive/) for review.
- Historical bot logs and backtest reports were retained.

## Tests

- Updated [test_trading_safety_runtime.py](test_trading_safety_runtime.py) for startup gates, lease behavior, runtime state archiving, snapshot restoration, idempotency, and partial take-profit reconciliation.
- Updated [test_endpoints.py](test_endpoints.py) to verify legacy endpoints are gone, PAPER risk uses virtual equity, PAPER startup can start the strategy, and private account reads are not used in PAPER mode.
- Added [test_paper_broker.py](test_paper_broker.py) for persisted fills, limit triggers, protective stop-first handling, partial exits, and complete Strategy 1 virtual trade closure.
- Updated core and safety tests for the one-strategy architecture.
- Added [test_aetherforge_friday_research.py](test_aetherforge_friday_research.py) for Strategy 2 simulation, data validation, determinism, and stop-handling checks.
- Validation completed:
  - All 62 Python tests passed on the final review (28 passed at the initial implementation).
  - Python compile checks passed.
  - JavaScript syntax check passed.
  - `git diff --check` passed.
  - Browser verification confirmed Strategy 1 as XRPUSDT 15m and Strategy 2 as XRPUSDT 1h, research-only. The supplied CSV run processed 59,873 bars, 355 complete events, and all 15 configurations; the CSV symbol itself is not validated.
  - Verification used an isolated PAPER server with live trading disabled and private account reads stubbed.

## Follow-up completeness review

- The website now lists and runs Strategy 2 only as an offline historical backtest. It is not a second live strategy runner or a PAPER execution engine.
- No live exchange orders, credentials, or account reads are used by the Strategy 2 research runner.

## Remaining external verification

The following require credentials or infrastructure and were not claimed as completed:

- A real PostgreSQL database was not used for integration verification.
- Binance credentials and exchange filters were not verified through a live account.
- No live Binance orders were submitted.
- Multi-phone and multi-server failover were not executed against live infrastructure.
