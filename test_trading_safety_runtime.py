import os
import unittest
from unittest import mock

from aetherforge import safety
from aetherforge.config import AppConfig, SymbolConfig, TradingMode
from aetherforge.execution import OrderManager
from aetherforge.htf_sweep_cisd import HtfSweepCisdStrategy
from aetherforge.lease import LeaseManager, TradingGate
from aetherforge.live_strategy import LiveStrategyService
from aetherforge.market_data import Candle
from aetherforge.models import Signal, Trade, TradeStatus
from aetherforge.runtime import TradingRuntime
from aetherforge.startup import StartupCoordinator
from aetherforge.store import StateStore


class _Exchange:
    def __init__(self):
        self.created = []

    def create_order(self, **params):
        self.created.append(params)
        return {
            "orderId": len(self.created),
            "status": "FILLED",
            "executedQty": str(params["quantity"]),
            "avgPrice": "0.5",
        }

    def query_order(self, **params):
        raise AssertionError("completed persisted orders must not be queried again")

    def cancel_order(self, **params):
        raise AssertionError("unexpected cancel")

    def position(self, symbol):
        return {"symbol": symbol, "positionAmt": "0"}

    def open_orders(self, symbol):
        return []


class _FakeLease:
    instance_id = "test-instance"

    def __init__(self, gate, events):
        self.gate = gate
        self.events = events

    def acquire(self):
        self.events.append("lease")
        self.assert_gate_closed = not self.gate.snapshot()["enabled"]
        return self.assert_gate_closed

    def release(self):
        self.events.append("released")


class _OrderStatusExchange(_Exchange):
    def __init__(self):
        super().__init__()
        self.statuses = {
            "stop-id": {"orderId": "stop-id", "origQty": "10", "executedQty": "0", "status": "NEW"},
            "target-1": {"orderId": "target-1", "origQty": "3.3", "executedQty": "3.3", "status": "FILLED"},
            "target-2": {"orderId": "target-2", "origQty": "5", "executedQty": "0", "status": "NEW"},
            "target-3": {"orderId": "target-3", "origQty": "1.7", "executedQty": "0", "status": "NEW"},
        }

    def query_order(self, **params):
        return self.statuses[str(params["orderId"])]


class StartupSequenceTests(unittest.TestCase):
    def test_failed_initialization_keeps_gate_closed_and_skips_lease(self):
        gate = TradingGate()
        events = []
        steps = {name: (lambda name=name: events.append(name)) for name in StartupCoordinator.REQUIRED_STEPS}

        def fail_broker():
            events.append("broker_credentials")
            raise RuntimeError("credentials rejected")

        steps["broker_credentials"] = fail_broker
        lease = _FakeLease(gate, events)
        result = StartupCoordinator(
            mode="LIVE", gate=gate, lease=lease, steps=steps,
        ).run()

        self.assertFalse(result.ready)
        self.assertEqual(result.failed_step, "broker_credentials")
        self.assertFalse(gate.snapshot()["enabled"])
        self.assertNotIn("lease", events)

    def test_successful_startup_acquires_lease_before_enabling_gate(self):
        gate = TradingGate()
        events = []
        steps = {name: (lambda name=name: events.append(name)) for name in StartupCoordinator.REQUIRED_STEPS}
        lease = _FakeLease(gate, events)

        result = StartupCoordinator(
            mode="LIVE", gate=gate, lease=lease, steps=steps,
        ).run()

        self.assertTrue(result.ready)
        self.assertTrue(lease.assert_gate_closed)
        self.assertTrue(gate.snapshot()["enabled"])
        self.assertEqual(events[-1], "lease")


class PersistenceAndLeaseTests(unittest.TestCase):
    def setUp(self):
        self.store = StateStore(":memory:")

    def tearDown(self):
        self.store.close()

    def test_obsolete_runtime_is_archived_without_deleting_trade_history(self):
        old_trade = Trade(
            trade_id="legacy-trade", symbol="XRPUSDT", strategy_id="LEGACY",
            strategy_version="0.9", status=TradeStatus.CLOSED, side="LONG",
            signal_time=100, filled_quantity=1.0,
        )
        self.store.save_trade(old_trade)
        self.store.save_runtime_state(
            "strategy:LEGACY:0.9:account-1", "LEGACY", "0.9", 100,
            {"last_processed_timestamp": 100},
        )
        self.store.save_runtime_state(
            "strategy:HTF_SWEEP_CISD_SAFE:1.0:account-1",
            "HTF_SWEEP_CISD_SAFE", "1.0", 200,
            {"last_processed_timestamp": 200},
        )

        archived = self.store.archive_obsolete_runtime_state(
            "account-1", "HTF_SWEEP_CISD_SAFE", "1.0",
        )

        self.assertEqual(archived, 1)
        self.assertIsNone(self.store.load_runtime_state("strategy:LEGACY:0.9:account-1"))
        self.assertEqual(self.store.load_runtime_state("strategy:HTF_SWEEP_CISD_SAFE:1.0:account-1")["last_processed_timestamp"], 200)
        self.assertEqual(len(self.store.trades_for("XRPUSDT", "LEGACY")), 1)

    def test_strategy_snapshot_restores_exact_candle_cursor_and_state(self):
        strategy = HtfSweepCisdStrategy()
        for index in range(8):
            price = 0.5 + index * 0.001
            strategy.process(Candle(
                timestamp=1_800_000_000_000 + index * 900_000,
                open=price,
                high=price + 0.001,
                low=price - 0.001,
                close=price + 0.0005,
            ))

        restored = HtfSweepCisdStrategy(strategy.snapshot())

        self.assertEqual(restored.snapshot(), strategy.snapshot())
        self.assertEqual(restored.state["last_processed_timestamp"], 1_800_000_000_000 + 7 * 900_000)

    def test_partial_take_profit_updates_persisted_remaining_position(self):
        exchange = _OrderStatusExchange()
        config = AppConfig(
            mode=TradingMode.LIVE,
            symbols=(SymbolConfig("XRPUSDT", "HTF_SWEEP_CISD_SAFE"),),
            account_id="account",
        )
        gate = TradingGate()
        runtime = TradingRuntime(config=config, store=self.store, gate=gate)
        manager = OrderManager(exchange, TradingMode.LIVE, self.store)
        trade = Trade(
            trade_id="active-trade", symbol="XRPUSDT", strategy_id="HTF_SWEEP_CISD_SAFE",
            strategy_version="1.0", status=TradeStatus.ACTIVE, side="LONG",
            signal_time=100, requested_quantity=10.0, filled_quantity=10.0,
            entry_price=0.5,
        )
        self.store.save_trade(trade)
        orders = [
            ("stop-id", "STOP_MARKET", 10.0),
            ("target-1", "TAKE_PROFIT_MARKET", 3.3),
            ("target-2", "TAKE_PROFIT_MARKET", 5.0),
            ("target-3", "TAKE_PROFIT_MARKET", 1.7),
        ]
        for order_id, order_type, order_qty in orders:
            self.store.save_order({
                "order_id": order_id, "client_order_id": order_id,
                "symbol": "XRPUSDT", "strategy_id": "HTF_SWEEP_CISD_SAFE",
                "side": "SELL", "type": order_type, "requested_qty": order_qty,
                "filled_qty": 0.0, "status": "NEW", "raw": {},
            })
        service = LiveStrategyService(
            config=config, store=self.store, order_manager=manager, runtime=runtime,
            lease_manager=None, fetch_candles=lambda: [], fetch_account=lambda: {},
            fetch_position=lambda _: {"positionAmt": "6.7"},
            fetch_user_trades=lambda *_: [], risk_engine=None,
        )
        service._execution["open_trade"] = {
            "trade_id": "active-trade", "signal_timestamp": 100,
            "side": "LONG", "quantity": 10.0, "initial_quantity": 10.0,
            "stop_client_order_id": "stop-id", "target_client_order_ids": ["target-1", "target-2", "target-3"],
            "protective_order_ids": ["stop-id", "target-1", "target-2", "target-3"],
        }

        service._observe_open_trade(200)

        self.assertAlmostEqual(self.store.trades_for("XRPUSDT", "HTF_SWEEP_CISD_SAFE")[0]["filled_quantity"], 6.7)
        self.assertAlmostEqual(service.status()["open_trade"]["quantity"], 6.7)

    def test_only_one_instance_can_hold_account_lease(self):
        first_gate, second_gate = TradingGate(), TradingGate()
        first_gate.enable()
        second_gate.enable()
        first = LeaseManager(self.store, "account", "phone-a", first_gate)
        second = LeaseManager(self.store, "account", "phone-b", second_gate)
        try:
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
        finally:
            first.release()
            second.release()

    def test_live_order_client_id_is_idempotent(self):
        exchange = _Exchange()
        gate = TradingGate()
        gate.enable()
        lease = LeaseManager(self.store, "account", "server-a", gate)
        old_armed = safety.LIVE_ARMED
        safety.LIVE_ARMED = True
        try:
            self.assertTrue(lease.acquire())
            manager = OrderManager(exchange, TradingMode.LIVE, self.store, lease)
            with mock.patch.dict(os.environ, {"ENABLE_LIVE_TRADING": "true", "LIVE_CONFIRMATION": "true"}):
                first = manager.submit_entry(
                    symbol="XRPUSDT", side="BUY", quantity=2.0, client_order_id="stable-entry-id",
                )
                repeated = manager.submit_entry(
                    symbol="XRPUSDT", side="BUY", quantity=2.0, client_order_id="stable-entry-id",
                )
            self.assertEqual(first.order_id, repeated.order_id)
            self.assertEqual(len(exchange.created), 1)
        finally:
            lease.release()
            safety.LIVE_ARMED = old_armed


if __name__ == "__main__":
    unittest.main()
