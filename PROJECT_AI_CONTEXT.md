# AetherForge Project Context

## Current system

- One active strategy: `HTF_SWEEP_CISD_SAFE`, version `1.0`.
- One instrument/timeframe: XRPUSDT, completed 15-minute Binance USD-M Futures candles.
- Live trading is gated by ordered startup, successful broker reconciliation, persisted strategy state, and a shared account lease.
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
- For LIVE, use one central server with the same PostgreSQL database and `TRADING_ACCOUNT_ID` on every server instance. Connect mobile devices to the dashboard only.
- Keep the dashboard behind a VPN/private network and firewall; the HTTP dashboard is not an authentication layer.
- Stop all legacy deployments before upgrading. Old local strategy state is retained under `legacy_strategy_state_archive/` for review; broker history is not deleted.
- `TESTNET` is explicitly unsupported by the current exchange adapter and is rejected.
- Use `python -m unittest -v test_trading_safety_runtime test_aetherforge_core test_aetherforge_safety test_endpoints` for focused checks.
