import http.client
import json
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from aetherforge.config import AppConfig, SymbolConfig, TradingMode, load_config
from aetherforge.exchange_precision import quantize_qty
from aetherforge.execution import OrderManager
from aetherforge.friday_long_strategy import (
    CANDLE_GRACE_SECONDS,
    EXIT_HOURS,
    HOUR_MS,
    PARTIAL_1_HOURS,
    STRATEGY_ID,
    FridayLongStrategyService,
)
from aetherforge.lease import TradingGate
from aetherforge.market_data import Candle
from aetherforge.paper_broker import PaperBroker
from aetherforge.reconciliation import ReconciliationEngine
from aetherforge.risk import RiskEngine
from aetherforge.runtime import TradingRuntime
from aetherforge.store import StateStore
from server import Handler


class _FakeLease:
    active = True


def _make_config(mode=TradingMode.PAPER, **overrides) -> AppConfig:
    defaults = dict(
        mode=mode,
        symbols=(SymbolConfig("XRPUSDT", "HTF_SWEEP_CISD_SAFE", "15m"),),
        risk_per_trade=0.01,
        strategy1_allocation_pct=0.5,
        strategy2_allocation_pct=0.5,
        strategy2_leverage_cap=3.0,
        strategy2_live_confirmation=False,
        strategy2_stop_unvalidated_ack=False,
        combined_max_daily_loss_pct=2.0,
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


def _fri_1900_utc_ms(year=2026, month=12, day=18) -> int:
    dt = datetime(year, month, day, 19, 0, tzinfo=timezone.utc)
    assert dt.weekday() == 4
    return int(dt.timestamp() * 1000)


class StrategyStateStoreTests(unittest.TestCase):
    def test_strategy_state_round_trip_and_upsert(self):
        store = StateStore(":memory:")
        try:
            self.assertIsNone(store.get_strategy_state(STRATEGY_ID))
            store.set_strategy_state(STRATEGY_ID, {"last_signal_week": "2026-W50", "entries_paused": False})
            self.assertEqual(store.get_strategy_state(STRATEGY_ID)["last_signal_week"], "2026-W50")
            store.set_strategy_state(STRATEGY_ID, {"last_signal_week": "2026-W51", "entries_paused": True})
            loaded = store.get_strategy_state(STRATEGY_ID)
            self.assertEqual(loaded["last_signal_week"], "2026-W51")
            self.assertTrue(loaded["entries_paused"])
        finally:
            store.close()


class ConfigAndRiskTests(unittest.TestCase):
    def test_load_config_includes_strategy2_and_combined_fields(self):
        cfg = load_config()
        self.assertTrue(hasattr(cfg, "strategy1_allocation_pct"))
        self.assertTrue(hasattr(cfg, "strategy2_allocation_pct"))
        self.assertTrue(hasattr(cfg, "strategy2_leverage_cap"))
        self.assertTrue(hasattr(cfg, "strategy2_live_confirmation"))
        self.assertTrue(hasattr(cfg, "strategy2_stop_unvalidated_ack"))
        self.assertTrue(hasattr(cfg, "combined_max_daily_loss_pct"))

    def test_risk_engine_approve_entry_enforces_live_flags_and_loss_limit(self):
        cfg_paper = _make_config(TradingMode.PAPER)
        engine = RiskEngine(cfg_paper)
        self.assertTrue(engine.approve_entry(strategy_id=STRATEGY_ID, symbol="XRPUSDT", notional=500.0))
        self.assertFalse(engine.approve_entry(strategy_id=STRATEGY_ID, symbol="XRPUSDT", notional=0.0))
        self.assertFalse(engine.approve_entry(strategy_id=STRATEGY_ID, symbol="XRPUSDT", notional=500.0, equity=10000.0, daily_pnl=-250.0))
        self.assertTrue(engine.approve_entry(strategy_id=STRATEGY_ID, symbol="XRPUSDT", notional=500.0, equity=10000.0, daily_pnl=-100.0))

        cfg_live_unconfirmed = _make_config(TradingMode.LIVE, strategy2_live_confirmation=False, strategy2_stop_unvalidated_ack=False)
        self.assertFalse(RiskEngine(cfg_live_unconfirmed).approve_entry(strategy_id=STRATEGY_ID, symbol="XRPUSDT", notional=100.0))


class FridayLongStrategyServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = StateStore(":memory:")
        self.config = _make_config()
        self.gate = TradingGate()
        self.gate.enable()
        self.runtime = TradingRuntime(config=self.config, store=self.store, gate=self.gate)
        self.broker = PaperBroker(self.store, "paper-test", 10000.0)
        self.orders = OrderManager(self.broker, TradingMode.PAPER, self.store)
        self.risk = RiskEngine(self.config)
        self.candles = []
        self.service = FridayLongStrategyService(
            config=self.config,
            store=self.store,
            order_manager=self.orders,
            runtime=self.runtime,
            lease_manager=_FakeLease(),
            fetch_candles_1h=lambda: self.candles,
            fetch_account=self.broker.account_info,
            fetch_position=self.broker.position,
            risk_engine=self.risk,
            round_qty=lambda q: quantize_qty("XRPUSDT", q),
        )
        self.service.load_persisted_state()

    def tearDown(self):
        self.service.stop()
        self.store.close()

    def test_warmup_rejects_stale_and_accepts_fresh_candles(self):
        stale_ts = int((time.time() - 5 * 3600) * 1000)
        self.candles = [Candle(timestamp=stale_ts, open=1.0, high=1.1, low=0.9, close=1.0)]
        with self.assertRaisesRegex(RuntimeError, "stale"):
            self.service.warm_up()

        fresh_ts = int((time.time() - 3600) * 1000)
        self.candles = [Candle(timestamp=fresh_ts, open=1.0, high=1.1, low=0.9, close=1.0)]
        self.service.warm_up()
        self.assertEqual(self.store.get_strategy_state(STRATEGY_ID)["cursor_ts"], fresh_ts)

    def test_entry_fires_only_on_friday_1900_within_grace_and_dedups_week(self):
        fri_ts = _fri_1900_utc_ms()
        close_ts = fri_ts + HOUR_MS
        self.candles = [Candle(timestamp=fri_ts, open=1.0, high=1.02, low=0.99, close=1.0)]

        # Grace expired -> no catch-up entry
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + (CANDLE_GRACE_SECONDS + 10) * 1000) / 1000):
            self.service._maybe_enter()
        self.assertIsNone(self.service.status()["position"])

        # Within grace -> enters long & places 15% stop
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + 15 * 1000) / 1000):
            self.service._maybe_enter()
        pos = self.service.status()["position"]
        self.assertIsNotNone(pos)
        self.assertTrue(pos["active"])
        self.assertAlmostEqual(pos["entry_price"], 1.0)
        self.assertAlmostEqual(pos["stop_price"], 0.85)
        self.assertEqual(pos["week_key"], "2026-W51")
        # Risk sizing: allocated = 5000, risk = 50, stop_dist = 0.15 => qty = 333.3
        self.assertAlmostEqual(pos["original_qty"], 333.3)

        # S1 reconciliation must stay healthy even while S2 holds a virtual position
        recon = ReconciliationEngine(self.broker, self.store, mode=TradingMode.PAPER)
        self.assertTrue(recon.check_symbol("XRPUSDT", "HTF_SWEEP_CISD_SAFE").healthy)

        # Dedup: calling again same week does not place another entry
        self.service._state["position"] = None
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + 20 * 1000) / 1000):
            self.service._maybe_enter()
        self.assertIsNone(self.service._state["position"])

    def test_partial_2_and_partial_1_close_full_original_and_cancel_stop(self):
        fri_ts = _fri_1900_utc_ms()
        close_ts = fri_ts + HOUR_MS
        self.candles = [Candle(timestamp=fri_ts, open=1.0, high=1.01, low=0.99, close=1.0)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + 10 * 1000) / 1000):
            self.service._maybe_enter()

        pos = self.service._state["position"]
        orig_qty = pos["original_qty"]

        # Partial 2 triggers at +4% close
        self.candles = [Candle(timestamp=close_ts, open=1.0, high=1.05, low=1.0, close=1.045)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(pos["entry_time_ms"] + 1800 * 1000) / 1000):
            self.service._tick()
        self.assertTrue(pos["partial_2_done"])
        self.assertFalse(pos["partial_1_done"])
        self.assertAlmostEqual(pos["remaining_qty"], round(orig_qty - quantize_qty("XRPUSDT", orig_qty * 0.5), 8))
        self.assertAlmostEqual(pos["stop_qty_current"], pos["remaining_qty"])

        # Partial 1 triggers at fill + 1h when close > entry
        self.candles = [Candle(timestamp=close_ts + HOUR_MS, open=1.04, high=1.05, low=1.02, close=1.03)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(pos["entry_time_ms"] + (PARTIAL_1_HOURS * 3600 + 5) * 1000) / 1000):
            self.service._tick()
        self.assertTrue(pos["partial_1_done"])
        # Because 333.3 * 0.5 quantized to 0.1 = 166.6 twice leaves 0.1 remaining
        self.assertAlmostEqual(pos["remaining_qty"], 0.1)

        # 24h exit closes whatever remains
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(pos["exit_at_ms"] + 1000) / 1000):
            self.service._tick()
        self.assertFalse(pos["active"])
        self.assertEqual(pos["remaining_qty"], 0.0)
        self.assertEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 0.0)

    def test_partial_1_is_one_shot_when_below_entry(self):
        fri_ts = _fri_1900_utc_ms()
        close_ts = fri_ts + HOUR_MS
        self.candles = [Candle(timestamp=fri_ts, open=1.0, high=1.01, low=0.99, close=1.0)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + 10 * 1000) / 1000):
            self.service._maybe_enter()

        pos = self.service._state["position"]
        orig_qty = pos["original_qty"]
        self.candles = [Candle(timestamp=close_ts + HOUR_MS, open=1.0, high=1.0, low=0.97, close=0.98)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(pos["entry_time_ms"] + (PARTIAL_1_HOURS * 3600 + 5) * 1000) / 1000):
            self.service._tick()
        self.assertTrue(pos["partial_1_done"])
        self.assertAlmostEqual(pos["remaining_qty"], orig_qty)

    def test_external_stop_fill_marks_position_closed(self):
        fri_ts = _fri_1900_utc_ms()
        close_ts = fri_ts + HOUR_MS
        self.candles = [Candle(timestamp=fri_ts, open=1.0, high=1.01, low=0.99, close=1.0)]
        with patch("aetherforge.friday_long_strategy.time.time", return_value=(close_ts + 10 * 1000) / 1000):
            self.service._maybe_enter()

        # Simulate stop fill in PaperBroker
        self.broker.process_candle(Candle(timestamp=close_ts + HOUR_MS, open=0.95, high=0.96, low=0.80, close=0.84))
        self.service._tick()
        pos = self.service.status()["position"]
        self.assertFalse(pos["active"])
        self.assertEqual(pos["remaining_qty"], 0.0)

    def test_stop_placement_failure_triggers_emergency_close(self):
        fri_ts = _fri_1900_utc_ms()
        self.candles = [Candle(timestamp=fri_ts, open=1.0, high=1.01, low=0.99, close=1.0)]
        with patch.object(self.orders, "place_stop", return_value={"ok": False, "error": "boom"}):
            self.service._place_entry(self.candles[0], "2026-W51")
        self.assertIsNone(self.service.status()["position"])
        self.assertEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 0.0)
        events = [e["event_type"] for e in self.store.recent_events(10)]
        self.assertIn("S2_STOP_PLACE_FAILED", events)


class Strategy2EndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _req(self, method: str, path: str, body: str = "{}"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            headers = {"Content-Type": "application/json"} if method == "POST" else {}
            conn.request(method, path, body=body if method == "POST" else None, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_status_when_uninitialized(self):
        with patch("server.friday_long_service", None):
            code, payload = self._req("GET", "/api/strategy2/status")
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["strategy2"])

    def test_start_blocks_live_without_confirmation_flags(self):
        fake = SimpleNamespace(
            _config=_make_config(TradingMode.LIVE, strategy2_live_confirmation=False, strategy2_stop_unvalidated_ack=False),
            resume_entries=lambda: None,
            start=lambda: None,
            status=lambda: {"running": False},
        )
        gate = TradingGate()
        gate.enable()
        with patch("server.friday_long_service", fake), \
                patch("server.startup_result", SimpleNamespace(ready=True, mode="LIVE")), \
                patch("server.trading_gate", gate), \
                patch("server.lease_manager", _FakeLease()):
            code, payload = self._req("POST", "/api/strategy2/start")
        self.assertEqual(code, 409)
        self.assertFalse(payload["ok"])
        self.assertIn("confirmation", payload["message"].lower())

        fake._config = _make_config(TradingMode.LIVE, strategy2_live_confirmation=True, strategy2_stop_unvalidated_ack=False)
        with patch("server.friday_long_service", fake), \
                patch("server.startup_result", SimpleNamespace(ready=True, mode="LIVE")), \
                patch("server.trading_gate", gate), \
                patch("server.lease_manager", _FakeLease()):
            code, payload = self._req("POST", "/api/strategy2/start")
        self.assertEqual(code, 409)
        self.assertIn("unvalidated", payload["message"].lower())

    def test_start_and_stop_in_paper_mode(self):
        calls = []
        fake = SimpleNamespace(
            _config=_make_config(TradingMode.PAPER),
            resume_entries=lambda: calls.append("resume"),
            start=lambda: calls.append("start"),
            pause_entries=lambda: calls.append("pause"),
            status=lambda: {"running": True, "entries_paused": "pause" in calls, "position": {"active": True}},
        )
        gate = TradingGate()
        gate.enable()
        with patch("server.friday_long_service", fake), \
                patch("server.startup_result", SimpleNamespace(ready=True, mode="PAPER")), \
                patch("server.trading_gate", gate), \
                patch("server.lease_manager", _FakeLease()):
            code, payload = self._req("POST", "/api/strategy2/start")
            self.assertEqual(code, 200)
            self.assertEqual(calls, ["resume", "start"])
            code2, payload2 = self._req("POST", "/api/strategy2/stop")
            self.assertEqual(code2, 200)
            self.assertIn("protection remains active", payload2["message"])
            self.assertEqual(calls, ["resume", "start", "pause"])


if __name__ == "__main__":
    unittest.main()
