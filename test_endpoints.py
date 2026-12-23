import io
import json
import os
import threading
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aetherforge.config import AppConfig, SymbolConfig, TradingMode
from server import (
    Handler,
    _paper_database_path,
    _persistent_entry_halt_is_set,
    control_request_authorized,
    get_real_account_info,
)


class EndpointSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_strategy_status_exposes_only_replacement_strategy(self):
        with urlopen(self.base_url + "/api/strategy/status", timeout=3) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["available_strategies"], ["HTF_SWEEP_CISD_SAFE"])
        self.assertEqual(payload["supported"], ["XRPUSDT"])
        self.assertEqual(len(payload["research_strategies"]), 1)
        research = payload["research_strategies"][0]
        self.assertEqual(research["strategy_id"], "FRIDAY_24H_LONG_BACKTEST")
        self.assertEqual(research["name"], "Strategy 2: Friday 24h Long Research")
        self.assertEqual(research["symbol"], "XRPUSDT")
        self.assertEqual(research["timeframe"], "1h")
        self.assertEqual(research["status"], "RESEARCH_ONLY")
        self.assertFalse(research["execution_enabled"])

    def test_error_center_is_available_before_trading_storage_initializes(self):
        with patch("server.trading_runtime", None):
            with urlopen(self.base_url + "/api/aetherforge/errors", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertEqual(payload, {"ok": True, "issues": []})

    def test_health_returns_read_only_diagnostics_before_reconciliation_initializes(self):
        with patch("server.trading_runtime", None), \
                patch("server.reconciliation_loop", None), \
                patch("server.startup_result", None), \
                patch("server.strategy_service", None):
            with urlopen(self.base_url + "/api/aetherforge/health", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertIsNone(payload["runtime"])
        self.assertFalse(payload["recon"]["healthy"])
        self.assertEqual(payload["recon"]["reason"], "not initialized")
        self.assertIn("market", payload)
        self.assertIn("safety", payload)

    def test_latest_backtest_endpoint_returns_summary_only(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory) / "backtest-results"
            reports.mkdir()
            (reports / "latest.json").write_text(json.dumps({
                "run_id": "abc123",
                "metrics": {"trades": 3},
                "trades": [{"private_detail": "not returned"}],
            }), encoding="utf-8")
            with patch("server.ROOT", Path(directory)):
                with urlopen(self.base_url + "/api/research/backtest/latest", timeout=3) as response:
                    payload = json.loads(response.read())

        self.assertEqual(payload["report"]["run_id"], "abc123")
        self.assertEqual(payload["report"]["metrics"], {"trades": 3})
        self.assertNotIn("trades", payload["report"])

    def test_friday_research_endpoint_runs_and_returns_offline_summary(self):
        body = (
            "timestamp,open,high,low,close,volume\n"
            "1704481200,100,101,99,100,1\n"
        ).encode("utf-8")
        request = Request(
            self.base_url + "/api/research/friday/run",
            data=body,
            headers={"Content-Type": "text/csv"},
            method="POST",
        )
        with urlopen(request, timeout=3) as response:
            payload = json.loads(response.read())
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["report"]["configs"]), 15)
        self.assertIsNone(payload["report"]["best_config"])

        with urlopen(self.base_url + "/api/research/friday/latest", timeout=3) as response:
            latest = json.loads(response.read())
        self.assertEqual(latest["report"]["run_id"], payload["report"]["run_id"])

    def test_friday_research_endpoint_rejects_non_csv_upload(self):
        request = Request(
            self.base_url + "/api/research/friday/run",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as raised:
            urlopen(request, timeout=3)
        self.assertEqual(raised.exception.code, 415)

    def test_control_access_is_loopback_only_without_token(self):
        self.assertTrue(control_request_authorized("127.0.0.1", "", ""))
        self.assertTrue(control_request_authorized("::1", "", ""))
        self.assertFalse(control_request_authorized("192.0.2.10", "", ""))

    def test_remote_control_requires_matching_token(self):
        self.assertTrue(control_request_authorized("192.0.2.10", "secret", "secret"))
        self.assertFalse(control_request_authorized("192.0.2.10", "wrong", "secret"))

    def test_persistent_entry_halt_check_ignores_startup_gate_state(self):
        class FakeStore:
            value = "false"

            def get_trading_flag(self, key, default):
                return self.value

        store = FakeStore()
        self.assertFalse(_persistent_entry_halt_is_set(store))
        store.value = "true"
        self.assertTrue(_persistent_entry_halt_is_set(store))

    def test_paper_database_path_can_be_isolated_for_local_runs(self):
        configured = os.path.join(tempfile.gettempdir(), "aetherforge-isolated.sqlite")
        with patch.dict(os.environ, {"AETHERFORGE_SQLITE_PATH": configured}):
            self.assertEqual(_paper_database_path({}), Path(configured))

    def test_paper_risk_endpoint_uses_persistent_virtual_equity(self):
        runtime = SimpleNamespace(config=AppConfig(
            mode=TradingMode.PAPER,
            symbols=(SymbolConfig("XRPUSDT", "HTF_SWEEP_CISD_SAFE"),),
        ))
        tracker = SimpleNamespace(snapshot=lambda *_args, **_kwargs: SimpleNamespace(
            daily_realized_pnl=-2.0, daily_trade_count=1, open_positions=0, gross_notional=0.0,
        ))
        account = {
            "ok": True, "total_wallet_balance": "10000", "positions": [],
        }
        with patch("server.trading_runtime", runtime), \
                patch("server.pnl_tracker", tracker), \
                patch("server.paper_broker", SimpleNamespace(account_info=lambda: account)), \
                patch("server.get_real_account_info", side_effect=AssertionError("must not query account")):
            with urlopen(self.base_url + "/api/aetherforge/risk", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertTrue(payload["risk"]["available"])
        self.assertEqual(payload["risk"]["equity"], 10000.0)
        self.assertEqual(payload["risk"]["daily_pnl"], -2.0)
        self.assertEqual(payload["risk"]["limits"]["risk_per_trade"], 0.01)

    def test_manual_order_endpoint_is_permanently_disabled(self):
        request = Request(
            self.base_url + "/api/order/place",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 410)

    def test_legacy_bot_endpoints_are_gone(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(self.base_url + "/api/bot/fibonacci", timeout=3)
        self.assertEqual(error.exception.code, 410)

    def test_kill_endpoint_rejects_get_without_mutating_runtime(self):
        class FakeRuntime:
            halted = False

            def halt_new_entries(self, reason):
                self.halted = True

        runtime = FakeRuntime()
        with patch("server.trading_runtime", runtime):
            with self.assertRaises(HTTPError) as error:
                urlopen(self.base_url + "/aetherforge/kill", timeout=3)

        self.assertEqual(error.exception.code, 405)
        self.assertFalse(runtime.halted)

    def test_kill_endpoint_halts_only_on_post(self):
        class FakeRuntime:
            halted = False

            def halt_new_entries(self, reason):
                self.halted = True

            def snapshot(self):
                return {"new_entries_halted": self.halted}

        class FakeGate:
            disabled_reason = None

            def disable(self, reason):
                self.disabled_reason = reason

        runtime, gate = FakeRuntime(), FakeGate()
        request = Request(
            self.base_url + "/aetherforge/kill",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch("server.trading_runtime", runtime), patch("server.trading_gate", gate):
            with urlopen(request, timeout=3) as response:
                payload = json.loads(response.read())

        self.assertTrue(payload["halted"])
        self.assertTrue(runtime.halted)
        self.assertEqual(gate.disabled_reason, "manual kill via /aetherforge/kill")

    def test_dashboard_never_reports_live_enabled_when_hard_gate_is_closed(self):
        class FakeRuntime:
            def snapshot(self):
                return {"trading_enabled": True}

        class FakeGate:
            def snapshot(self):
                return {"enabled": True}

        env = {
            "TRADING_MODE": "LIVE",
            "ENABLE_LIVE_TRADING": "true",
            "LIVE_CONFIRMATION": "true",
        }
        with patch("server.load_env", return_value=env), \
                patch("server.env_value", side_effect=lambda values, name: values.get(name, "")), \
                patch("server.trading_runtime", FakeRuntime()), \
                patch("server.trading_gate", FakeGate()), \
                patch("server.evaluate_safety", return_value=SimpleNamespace(live_trading_allowed=False)):
            from server import live_trading_enabled
            self.assertFalse(live_trading_enabled())

    def test_strategy_can_be_started_in_paper_mode_when_preflight_is_ready(self):
        class FakeStrategyService:
            started = False

            def start(self):
                self.started = True

            def status(self):
                return {"running": self.started}

        class FakeGate:
            def snapshot(self):
                return {"enabled": True}

        class FakeLease:
            active = True

        service = FakeStrategyService()
        request = Request(
            self.base_url + "/api/strategy/start",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch("server.startup_result", SimpleNamespace(ready=True, mode="PAPER")), \
                patch("server.strategy_service", service), \
                patch("server.trading_gate", FakeGate()), \
                patch("server.lease_manager", FakeLease()):
            with urlopen(request, timeout=3) as response:
                payload = json.loads(response.read())
        self.assertTrue(service.started)
        self.assertIn("PAPER", payload["message"])

    def test_market_data_remains_available_when_startup_is_read_only(self):
        response_body = json.dumps({
            "lastPrice": "0.61",
            "priceChangePercent": "1.2",
            "highPrice": "0.62",
            "lowPrice": "0.59",
            "volume": "1000",
        }).encode()
        with patch("server.trading_runtime", None), \
                patch("server.urllib.request.urlopen", return_value=io.BytesIO(response_body)):
            with urlopen(self.base_url + "/api/aetherforge/market", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertEqual(payload["tickers"]["XRPUSDT"]["price"], 0.61)
        self.assertEqual(payload["symbols"][0]["symbol"], "XRPUSDT")

    def test_market_endpoint_refreshes_stale_strategy_candles(self):
        response_body = json.dumps({
            "lastPrice": "0.61",
            "priceChangePercent": "1.2",
            "highPrice": "0.62",
            "lowPrice": "0.59",
            "volume": "1000",
        }).encode()

        class FakeRuntime:
            def snapshot(self):
                return {"symbols": [{"symbol": "XRPUSDT"}]}

        class FakeMarketData:
            refreshed = False

            def is_fresh(self, symbol):
                return False

            def refresh(self, symbol, intervals):
                self.refreshed = (symbol, intervals)

            def snapshot(self):
                return {"healthy": True, "message": "healthy"}

        market_data = FakeMarketData()
        with patch("server.trading_runtime", FakeRuntime()), \
                patch("server.market_data_service", market_data), \
                patch("server.urllib.request.urlopen", return_value=io.BytesIO(response_body)):
            with urlopen(self.base_url + "/api/aetherforge/market", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertEqual(market_data.refreshed, ("XRPUSDT", ["15m"]))
        self.assertTrue(payload["market_data"]["healthy"])

    def test_dashboard_platform_payload_is_available_in_read_only_mode(self):
        response_body = json.dumps({"price": "0.61"}).encode()
        with patch("server.trading_runtime", None), \
                patch("server.load_env", return_value={"TRADING_MODE": "PAPER"}), \
                patch("server.get_real_account_info", side_effect=AssertionError("PAPER dashboard must not query private account endpoints")), \
                patch("server.urllib.request.urlopen", return_value=io.BytesIO(response_body)):
            with urlopen(self.base_url + "/gumloop/data/platform", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertIsNone(payload["account_real"])
        self.assertIsNone(payload["paper_account"])
        self.assertEqual(payload["market"]["last"], 0.61)
        self.assertFalse(payload["live_trading_enabled"])

    def test_empty_account_position_list_does_not_trigger_extra_exchange_request(self):
        account_response = {
            "canTrade": True,
            "totalWalletBalance": "100.00",
            "availableBalance": "100.00",
            "totalUnrealizedProfit": "0.00",
            "totalMarginBalance": "100.00",
            "positions": [],
        }
        with patch("server.binance_signed_request", return_value=account_response), \
                patch("server.get_real_position_risk") as get_positions:
            account = get_real_account_info()

        self.assertTrue(account["ok"])
        self.assertEqual(account["positions"], [])
        get_positions.assert_not_called()


if __name__ == "__main__":
    unittest.main()
