import http.client
import json
import logging
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from aetherforge import safety
from aetherforge.config import AppConfig, SymbolConfig, TradingMode
from aetherforge.execution import OrderManager
from aetherforge.http_client import (
    BinanceHttpClient,
    BinanceRateLimiter,
    DEFAULT_RECV_WINDOW_MS,
    EnvCache,
    ExchangeClock,
    TESTNET_BASE_URL,
    base_url_for_mode,
)
from aetherforge.lease import LeaseManager, TradingGate
from aetherforge.market_data import Candle
from aetherforge.migrations import BackupScheduler, LATEST_SCHEMA_VERSION, apply_sqlite_migrations
from aetherforge.models import Trade, TradeStatus
from aetherforge.observability import MetricsRegistry, configure_structured_logging
from aetherforge.paper_broker import PaperBroker
from aetherforge.pnl_tracker import PnlTracker
from aetherforge.registry import StrategyRegistry, StrategySpec
from aetherforge.risk import RiskEngine
from aetherforge.sizing import compute_dynamic_risk_pct
from aetherforge.store import StateStore
from aetherforge.validation import monte_carlo_bootstrap, walk_forward_split
from aetherforge.ws_streams import (
    BinanceStreamManager,
    TESTNET_WS_BASE,
    parse_kline_event,
    parse_user_data_event,
    ws_base_for_mode,
)
from server import (
    Handler,
    QuietThreadingHTTPServer,
    build_gate_checklist,
    origin_request_allowed,
)


class _RecordingExchange:
    def __init__(self):
        self.created = []

    def create_order(self, **params):
        self.created.append(params)
        return {"orderId": str(len(self.created)), "status": "NEW", "executedQty": "0"}

    def query_order(self, **params):
        return {"orderId": params.get("orderId", "1"), "status": "NEW", "executedQty": "0"}

    def cancel_order(self, **params):
        return {"orderId": params.get("orderId", "1"), "status": "CANCELED"}

    def position(self, symbol):
        return {"symbol": symbol, "positionAmt": "0"}

    def open_orders(self, symbol):
        return []


class UpgradeTests(unittest.TestCase):
    def test_one_way_vs_hedge_mode_order_params(self):
        store = StateStore(":memory:")
        gate = TradingGate()
        gate.enable()
        lease = LeaseManager(store, "acct", "inst", gate)
        self.assertTrue(lease.acquire())
        old_armed = safety.LIVE_ARMED
        safety.LIVE_ARMED = True
        try:
            ex = _RecordingExchange()
            mgr_oneway = OrderManager(ex, TradingMode.TESTNET, store, lease, hedge_mode=False)
            mgr_oneway.submit_order(
                symbol="XRPUSDT", side="SELL", quantity=10.0, order_type="MARKET",
                client_order_id="ow-1", position_side="LONG", is_exit=True, reduce_only=True,
            )
            self.assertEqual(ex.created[-1]["positionSide"], "BOTH")
            self.assertEqual(ex.created[-1]["reduceOnly"], "true")

            mgr_hedge = OrderManager(ex, TradingMode.TESTNET, store, lease, hedge_mode=True)
            mgr_hedge.submit_order(
                symbol="XRPUSDT", side="SELL", quantity=10.0, order_type="MARKET",
                client_order_id="hg-1", position_side="LONG", is_exit=True, reduce_only=True,
            )
            self.assertEqual(ex.created[-1]["positionSide"], "LONG")
            self.assertNotIn("reduceOnly", ex.created[-1])
        finally:
            lease.release()
            store.close()
            safety.LIVE_ARMED = old_armed

    def test_testnet_urls_and_default_recv_window(self):
        self.assertEqual(base_url_for_mode("TESTNET"), TESTNET_BASE_URL)
        self.assertEqual(ws_base_for_mode("TESTNET"), TESTNET_WS_BASE)
        self.assertEqual(DEFAULT_RECV_WINDOW_MS, 5000)
        client = BinanceHttpClient(base_url=TESTNET_BASE_URL)
        self.assertEqual(client.recv_window_ms, 5000)

    def test_rate_limiter_cooldown_and_circuit_breaker(self):
        rl = BinanceRateLimiter(weight_limit_1m=100, soft_cap_ratio=0.8, breaker_threshold=2, breaker_cooldown_s=5.0)
        self.assertTrue(rl.can_request()[0])
        rl.record_response(200, {"X-MBX-USED-WEIGHT-1M": "85"})
        self.assertFalse(rl.can_request()[0])
        rl.record_response(200, {"X-MBX-USED-WEIGHT-1M": "10"})
        rl.record_response(429, {"Retry-After": "3"})
        self.assertFalse(rl.can_request()[0])
        rl.record_response(503, {})
        self.assertTrue(rl.snapshot()["breaker_open"])

    def test_env_cache_reads_and_invalidates(self):
        with tempfile.TemporaryDirectory() as d:
            env_path = Path(d) / ".env"
            env_path.write_text("TRADING_MODE=PAPER\nFOO='bar'\n", encoding="utf-8")
            cache = EnvCache(env_path)
            self.assertEqual(cache.read()["TRADING_MODE"], "PAPER")
            self.assertEqual(cache.read()["FOO"], "bar")
            env_path.write_text("TRADING_MODE=TESTNET\n", encoding="utf-8")
            cache.invalidate()
            self.assertEqual(cache.read()["TRADING_MODE"], "TESTNET")

    def test_clock_snapshot_and_sync_offset(self):
        clock = ExchangeClock(TESTNET_BASE_URL)
        self.assertFalse(clock.snapshot()["synced"])
        with patch("aetherforge.http_client.urllib.request.urlopen") as m_open:
            import io
            m_open.return_value.__enter__.return_value = io.BytesIO(json.dumps({"serverTime": 1_700_000_005_000}).encode())
            with patch("aetherforge.http_client.time.time", return_value=1_700_000_000.0):
                offset = clock.sync()
        self.assertEqual(offset, 5000)
        self.assertFalse(clock.snapshot()["within_limit"])

    def test_ws_stream_parsers_and_paper_fallback(self):
        kline = parse_kline_event({
            "e": "kline", "s": "XRPUSDT",
            "k": {"s": "XRPUSDT", "i": "15m", "t": 1000, "o": "1.0", "h": "1.1", "l": "0.9", "c": "1.05", "v": "50", "x": True},
        })
        self.assertIsNotNone(kline)
        self.assertTrue(kline["closed"])
        user = parse_user_data_event({
            "e": "ORDER_TRADE_UPDATE", "E": 2000,
            "o": {"s": "XRPUSDT", "i": 123, "c": "cid", "X": "FILLED", "S": "BUY", "ps": "LONG", "z": "10", "ap": "1.0", "rp": "0", "n": "0.01", "N": "USDT"},
        })
        self.assertEqual(user["status"], "FILLED")
        mgr = BinanceStreamManager(mode="PAPER")
        self.assertFalse(mgr.start())
        self.assertEqual(mgr.snapshot()["backend"], "rest_fallback")

    def test_dynamic_sizing_and_combined_risk(self):
        s_normal = compute_dynamic_risk_pct(0.01, current_drawdown_pct=1.0, current_atr=0.02, baseline_atr=0.02)
        self.assertAlmostEqual(s_normal.effective_risk_pct, 0.01)
        s_high_vol = compute_dynamic_risk_pct(0.01, current_drawdown_pct=1.0, current_atr=0.04, baseline_atr=0.02)
        self.assertAlmostEqual(s_high_vol.effective_risk_pct, 0.005)
        s_halt = compute_dynamic_risk_pct(0.01, current_drawdown_pct=16.0)
        self.assertEqual(s_halt.effective_risk_pct, 0.0)

        cfg = AppConfig(mode=TradingMode.PAPER, symbols=(SymbolConfig("XRPUSDT", "HTF_SWEEP_CISD_SAFE"),))
        risk = RiskEngine(cfg)
        self.assertFalse(risk.approve_entry(strategy_id="FRIDAY_24H_LONG", symbol="XRPUSDT", notional=100.0, has_conflicting_position=True))
        self.assertFalse(risk.approve_entry(strategy_id="FRIDAY_24H_LONG", symbol="XRPUSDT", notional=100.0, current_drawdown_pct=16.0))

    def test_walk_forward_and_monte_carlo(self):
        pnls = [10, -5, 15, -4, 8, -3, 12, -2, 9, -6, 14, -5]
        wf = walk_forward_split(pnls, train_ratio=0.7, folds=3, starting_equity=1000.0)
        self.assertEqual(len(wf["folds"]), 3)
        self.assertGreater(wf["oos_aggregate"]["trades"], 0)
        mc = monte_carlo_bootstrap(pnls, starting_equity=1000.0, iterations=100, seed=7)
        self.assertEqual(mc["iterations"], 100)
        self.assertIn("p95_max_drawdown_pct", mc)

    def test_migrations_backup_scheduler_and_attribution(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            store = StateStore(db_path)
            try:
                import sqlite3
                from contextlib import closing
                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(apply_sqlite_migrations(conn), 0)
                    ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
                    self.assertEqual(ver, LATEST_SCHEMA_VERSION)
                store.save_trade(Trade(
                    trade_id="t1", symbol="XRPUSDT", strategy_id="FRIDAY_24H_LONG",
                    strategy_version="1.0", status=TradeStatus.CLOSED, side="LONG",
                    signal_time=1000, requested_quantity=10, filled_quantity=10, entry_price=1.0,
                    metadata={"realized_pnl_usdt": 25.0, "closed_at": 2000, "commission_usdt": 0.1},
                ))
                store.record_execution_metric(
                    strategy_id="FRIDAY_24H_LONG", symbol="XRPUSDT",
                    metric_type="SLIPPAGE", slippage_bps=2.5, trade_id="t1",
                )
                store.record_execution_metric(
                    strategy_id="FRIDAY_24H_LONG", symbol="XRPUSDT",
                    metric_type="FUNDING", amount_usdt=-0.05, trade_id="t1",
                )
                attr = PnlTracker(store).attribution(symbol="XRPUSDT", starting_equity=1000.0)
                s2 = attr["strategies"]["FRIDAY_24H_LONG"]
                self.assertAlmostEqual(s2["net_pnl"], 25.0)
                self.assertAlmostEqual(s2["avg_slippage_bps"], 2.5)
                self.assertAlmostEqual(s2["funding_usdt"], -0.05)

                scheduler = BackupScheduler(db_path, Path(d) / "backups", interval_seconds=60, keep_last=2)
                backup = scheduler.run_once()
                self.assertIsNotNone(backup)
                self.assertEqual(backup["integrity"], "ok")
            finally:
                store.close()

    def test_paper_broker_stop_does_not_block_other_strategy_target(self):
        store = StateStore(":memory:")
        try:
            broker = PaperBroker(store, "p1", 10000.0)
            orders = OrderManager(broker, TradingMode.PAPER, store)
            orders.submit_order(
                symbol="XRPUSDT", side="BUY", quantity=10, order_type="MARKET",
                client_order_id="s1-e", strategy_id="HTF_SWEEP_CISD_SAFE", price=1.0, position_side="LONG",
            )
            orders.submit_order(
                symbol="XRPUSDT", side="BUY", quantity=10, order_type="MARKET",
                client_order_id="s2-e", strategy_id="FRIDAY_24H_LONG", price=1.0, position_side="LONG",
            )
            s1_stop = orders.submit_order(
                symbol="XRPUSDT", side="SELL", quantity=10, order_type="STOP_MARKET",
                client_order_id="s1-sl", strategy_id="HTF_SWEEP_CISD_SAFE", stop_price=0.95,
                position_side="LONG", is_exit=True,
            )
            s2_tp = orders.submit_order(
                symbol="XRPUSDT", side="SELL", quantity=10, order_type="TAKE_PROFIT_MARKET",
                client_order_id="s2-tp", strategy_id="FRIDAY_24H_LONG", stop_price=1.05,
                position_side="LONG", is_exit=True,
            )
            # Both S1 stop and S2 target touch in the same candle
            broker.process_candle(Candle(timestamp=5000, open=1.0, high=1.06, low=0.94, close=1.0))
            self.assertEqual(orders.verify_order(symbol="XRPUSDT", order_id=s1_stop.order_id).status, "FILLED")
            self.assertEqual(orders.verify_order(symbol="XRPUSDT", order_id=s2_tp.order_id).status, "FILLED")
        finally:
            store.close()

    def test_registry_metrics_logging_and_server_hardening(self):
        reg = StrategyRegistry()
        reg.register(StrategySpec("S1", "Strat 1", "1.0", "XRPUSDT", "15m"))
        reg.register(StrategySpec("S2", "Strat 2", "1.0", "XRPUSDT", "1h"))
        self.assertEqual(len(reg.status_all()), 2)
        self.assertEqual(reg.symbols(), ["XRPUSDT"])

        m = MetricsRegistry()
        m.record_metric("api_latency_ms", 42.0)
        m.record_metric("api_request", 1.0)
        self.assertEqual(m.snapshot()["counters"]["api_request"], 1.0)
        self.assertEqual(m.snapshot()["distributions"]["api_latency_ms"]["p95"], 42.0)

        self.assertFalse(QuietThreadingHTTPServer.allow_reuse_address)
        self.assertTrue(origin_request_allowed("", "127.0.0.1:8000"))
        self.assertTrue(origin_request_allowed("http://127.0.0.1:8000", "127.0.0.1:8000"))
        self.assertFalse(origin_request_allowed("https://evil.example", "127.0.0.1:8000"))

        with tempfile.TemporaryDirectory() as d:
            log_path = configure_structured_logging(Path(d))
            logging.getLogger("test").info("hello json")
            self.assertTrue(log_path.exists())
            root = logging.getLogger()
            for h in list(root.handlers):
                if isinstance(h, logging.handlers.RotatingFileHandler) and Path(h.baseFilename) == log_path.resolve():
                    root.removeHandler(h)
                    h.close()

    def test_new_http_endpoints_and_csrf_block(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def _req(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            code, gates = _req("GET", "/api/system/gates")
            self.assertEqual(code, 200)
            self.assertIn("gates", gates)

            code, metrics = _req("GET", "/api/metrics")
            self.assertEqual(code, 200)
            self.assertIn("clock", metrics)

            code, reg = _req("GET", "/api/registry")
            self.assertEqual(code, 200)
            self.assertIn("strategies", reg)

            code, csrf = _req("POST", "/aetherforge/kill", body="{}", headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
            self.assertEqual(code, 403)
            self.assertIn("Cross-origin", csrf["message"])

            fake_candles = [[1000, "1.0", "1.1", "0.9", "1.05", "100"]]
            with patch("server.binance_http.public_get", return_value=fake_candles):
                code, klines = _req("GET", "/api/chart/klines?symbol=XRPUSDT&interval=15m&limit=20")
            self.assertEqual(code, 200)
            self.assertEqual(len(klines["candles"]), 1)

            with patch("server.trading_runtime", None), \
                    patch("server.load_env", return_value={"TRADING_MODE": "LIVE"}), \
                    patch("server.get_real_account_info", return_value={"ok": True, "total_wallet_balance": "1.08", "positions": []}), \
                    patch("server.urllib.request.urlopen") as m_open:
                import io
                m_open.return_value = io.BytesIO(json.dumps({"price": "1.50"}).encode())
                code, plat = _req("GET", "/gumloop/data/platform")
            self.assertEqual(code, 200)
            self.assertEqual(plat["account_real"]["total_wallet_balance"], "1.08")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
