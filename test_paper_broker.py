import unittest

from aetherforge.config import AppConfig, SymbolConfig, TradingMode
from aetherforge.execution import OrderManager
from aetherforge.lease import TradingGate
from aetherforge.live_strategy import LiveStrategyService
from aetherforge.market_data import Candle
from aetherforge.models import Signal, Trade, TradeStatus
from aetherforge.paper_broker import PaperBroker
from aetherforge.runtime import TradingRuntime
from aetherforge.store import StateStore


class PaperBrokerTests(unittest.TestCase):
    def setUp(self):
        self.store = StateStore(":memory:")
        self.broker = PaperBroker(self.store, "paper-test", 10000.0)
        self.orders = OrderManager(self.broker, TradingMode.PAPER, self.store)

    def tearDown(self):
        self.store.close()

    def _entry(self, quantity=10.0, price=0.5):
        return self.orders.submit_order(
            symbol="XRPUSDT", side="BUY", quantity=quantity, order_type="MARKET",
            client_order_id="entry-1", price=price, position_side="LONG",
            trade_id="trade-1",
        )

    def test_market_entry_persists_position_and_fee_without_exchange_calls(self):
        result = self._entry()

        self.assertEqual(result.status, "FILLED")
        self.assertEqual(result.filled_quantity, 10.0)
        position = self.broker.position("XRPUSDT")
        self.assertEqual(float(position["positionAmt"]), 10.0)
        account = self.broker.account_info()
        self.assertAlmostEqual(float(account["total_wallet_balance"]), 9999.9975)
        self.assertAlmostEqual(account["fees_paid"], 0.0025)

    def test_limit_entry_waits_for_a_completed_candle_touch(self):
        result = self.orders.submit_order(
            symbol="XRPUSDT", side="BUY", quantity=2, order_type="LIMIT",
            client_order_id="limit-1", price=0.5, position_side="LONG",
            trade_id="trade-1",
        )
        self.assertEqual(result.status, "NEW")
        self.assertEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 0.0)

        self.broker.process_candle(Candle(
            timestamp=1000, open=0.51, high=0.52, low=0.49, close=0.515,
        ))

        verified = self.orders.verify_order(symbol="XRPUSDT", order_id=result.order_id)
        self.assertEqual(verified.status, "FILLED")
        self.assertEqual(verified.average_price, 0.5)
        self.assertEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 2.0)

    def test_stop_wins_when_stop_and_target_touch_in_same_candle(self):
        self._entry()
        stop = self.orders.submit_order(
            symbol="XRPUSDT", side="SELL", quantity=10, order_type="STOP_MARKET",
            client_order_id="stop-1", stop_price=0.45, position_side="LONG",
            close_position=True, is_exit=True, trade_id="trade-1",
        )
        target = self.orders.submit_order(
            symbol="XRPUSDT", side="SELL", quantity=3.3, order_type="TAKE_PROFIT_MARKET",
            client_order_id="target-1", stop_price=0.55, position_side="LONG",
            is_exit=True, trade_id="trade-1",
        )
        self.assertEqual(stop.status, "NEW")
        self.assertEqual(target.status, "NEW")

        self.broker.process_candle(Candle(
            timestamp=2000, open=0.5, high=0.56, low=0.44, close=0.51,
        ))

        self.assertEqual(self.orders.verify_order(symbol="XRPUSDT", order_id=stop.order_id).status, "FILLED")
        self.assertEqual(self.orders.verify_order(symbol="XRPUSDT", order_id=target.order_id).status, "NEW")
        self.assertEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 0.0)
        fills = self.broker.user_trades("XRPUSDT", 0)
        self.assertEqual(len(fills), 2)
        stop_fill = next(fill for fill in fills if fill["orderId"] == stop.order_id)
        self.assertLess(float(stop_fill["realizedPnl"]), 0)

    def test_take_profit_reduces_virtual_position_and_reconciles(self):
        self._entry()
        stop = self.orders.submit_order(
            symbol="XRPUSDT", side="SELL", quantity=10, order_type="STOP_MARKET",
            client_order_id="stop-1", stop_price=0.45, position_side="LONG",
            close_position=True, is_exit=True, trade_id="trade-1",
        )
        target = self.orders.submit_order(
            symbol="XRPUSDT", side="SELL", quantity=3.3, order_type="TAKE_PROFIT_MARKET",
            client_order_id="target-1", stop_price=0.55, position_side="LONG",
            is_exit=True, trade_id="trade-1",
        )

        self.broker.process_candle(Candle(
            timestamp=3000, open=0.5, high=0.56, low=0.49, close=0.54,
        ))

        position = self.broker.position("XRPUSDT")
        self.assertAlmostEqual(float(position["positionAmt"]), 6.7)
        self.assertEqual(self.orders.verify_order(symbol="XRPUSDT", order_id=target.order_id).status, "FILLED")
        self.assertEqual(self.orders.verify_order(symbol="XRPUSDT", order_id=stop.order_id).status, "NEW")
        self.assertGreater(float(self.broker.account_info()["realized_pnl"]), 0)

    def test_strategy_trade_lifecycle_closes_and_cancels_remaining_protection(self):
        config = AppConfig(
            mode=TradingMode.PAPER,
            symbols=(SymbolConfig("XRPUSDT", "HTF_SWEEP_CISD_SAFE"),),
        )
        gate = TradingGate()
        gate.enable()
        runtime = TradingRuntime(config=config, store=self.store, gate=gate)
        service = LiveStrategyService(
            config=config, store=self.store, order_manager=self.orders, runtime=runtime,
            lease_manager=None, fetch_candles=lambda: [], fetch_account=self.broker.account_info,
            fetch_position=self.broker.position, fetch_user_trades=self.broker.user_trades,
        )
        signal = Signal(
            symbol="XRPUSDT", strategy_id="HTF_SWEEP_CISD_SAFE", side="LONG",
            candle_timestamp=1000, reason="test",
            metadata={
                "entry_price": 0.5, "stop_price": 0.45,
                "take_profit_prices": [0.55, 0.6, 0.65],
                "market_entry": True,
            },
        )
        entry = self.orders.submit_order(
            symbol="XRPUSDT", side="BUY", quantity=100, order_type="MARKET",
            client_order_id="entry-lifecycle", price=0.5, position_side="LONG",
            trade_id="lifecycle-trade",
        )
        trade = Trade(
            trade_id="lifecycle-trade", symbol="XRPUSDT",
            strategy_id="HTF_SWEEP_CISD_SAFE", strategy_version="1.0",
            status=TradeStatus.RISK_APPROVED, side="LONG", signal_time=1000,
            requested_quantity=100, filled_quantity=100, entry_price=0.5,
            stop_price=0.45, target_price=0.55,
            metadata={"entry_client_order_id": "entry-lifecycle"},
        )
        self.store.save_trade(trade)
        service._execution["pending_action"] = {"client_order_id": "entry-lifecycle"}
        service._activate_trade(trade, entry, [], signal)

        class RunningThread:
            def is_alive(self):
                return True

        service._running = True
        service._thread = RunningThread()
        service.stop()
        self.assertTrue(service._running)
        self.assertTrue(service.status()["running"])
        self.assertTrue(service.status()["entries_paused"])
        self.assertEqual(service.status()["signal_processing_status"], "PAUSED")
        service._running = False
        service._thread = None

        service.paper_broker.process_candle(Candle(
            timestamp=2000, open=0.5, high=0.56, low=0.49, close=0.54,
        ))
        service._observe_open_trade(2000)
        self.assertAlmostEqual(float(self.broker.position("XRPUSDT")["positionAmt"]), 67.0)

        service.paper_broker.process_candle(Candle(
            timestamp=3000, open=0.5, high=0.52, low=0.44, close=0.46,
        ))
        service._observe_open_trade(3000)

        closed = self.store.trades_for("XRPUSDT", "HTF_SWEEP_CISD_SAFE")[0]
        self.assertEqual(closed["status"], TradeStatus.CLOSED.value)
        self.assertIsNone(self.store.position_for("XRPUSDT"))
        self.assertTrue(all(
            order["status"] in {"FILLED", "CANCELED"}
            for order in self.store.orders_for("XRPUSDT")
        ))


if __name__ == "__main__":
    unittest.main()
