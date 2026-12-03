import io
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from types import SimpleNamespace
from unittest.mock import patch

from server import Handler, get_real_account_info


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

    def test_strategy_cannot_be_started_in_paper_mode(self):
        class FakeStrategyService:
            started = False

            def start(self):
                self.started = True

        service = FakeStrategyService()
        request = Request(
            self.base_url + "/api/strategy/start",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch("server.startup_result", SimpleNamespace(ready=True, mode="PAPER")), \
                patch("server.strategy_service", service):
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 409)
        self.assertFalse(service.started)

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

    def test_dashboard_platform_payload_is_available_in_read_only_mode(self):
        response_body = json.dumps({"price": "0.61"}).encode()
        account = {
            "ok": True,
            "can_trade": True,
            "total_wallet_balance": "100.00",
            "available_balance": "100.00",
            "unrealized_pnl": "0.00",
            "margin_balance": "100.00",
            "positions": [],
        }
        with patch("server.trading_runtime", None), \
                patch("server.get_real_account_info", return_value=account), \
                patch("server.urllib.request.urlopen", return_value=io.BytesIO(response_body)):
            with urlopen(self.base_url + "/gumloop/data/platform", timeout=3) as response:
                payload = json.loads(response.read())

        self.assertTrue(payload["account_real"]["ok"])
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
