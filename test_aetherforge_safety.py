"""Safety-layer tests for AETHERFORGE.

These tests verify the four safety invariants added in this session:

1. LIVE_ARMED defaults to False and cannot be bypassed by env alone.
2. OrderManager.submit_entry in LIVE mode raises LiveTradingDisabled when armed=False.
3. ReconciliationLoop flips new_entries_halted to True when exchange != local.
4. PnlSnapshot.within_daily_loss_limit blocks the day correctly.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aetherforge import safety
from aetherforge.config import AppConfig, SymbolConfig, TradingMode
from aetherforge.execution import LiveTradingDisabled, OrderManager
from aetherforge.models import Trade, TradeStatus
from aetherforge.pnl_tracker import PnlSnapshot
from aetherforge.paper_broker import PaperBroker
from aetherforge.reconciliation import ReconciliationEngine
from aetherforge.reconciliation_loop import ReconciliationLoop
from aetherforge.runtime import TradingRuntime
from aetherforge.store import StateStore

SOURCE_LIVE_ARMED_DEFAULT = safety.LIVE_ARMED


def _noop_exchange() -> object:
    class _Client:
        def position(self, symbol): return {"positionAmt": 0}
        def open_orders(self, symbol): return []
        def create_order(self, **kw): raise RuntimeError("noop")
        def query_order(self, **kw): raise RuntimeError("noop")
        def cancel_order(self, **kw): raise RuntimeError("noop")
    return _Client()


def _temp_config() -> AppConfig:
    return AppConfig(
        mode=TradingMode.PAPER,
        symbols=(SymbolConfig(symbol="XRPUSDT", strategy_id="HTF_SWEEP_CISD_SAFE"),),
        risk_per_trade=0.01,
        daily_loss_limit=0.03,
        max_portfolio_risk=0.05,
        max_daily_trades=20,
        max_notional_usdt=1000.0,
        data_stale_seconds=120,
    )


class SafetyGateTests(unittest.TestCase):
    def setUp(self):
        self._saved = safety.LIVE_ARMED
        safety.LIVE_ARMED = False

    def tearDown(self):
        safety.LIVE_ARMED = self._saved

    def test_source_live_gate_defaults_to_closed(self):
        self.assertFalse(SOURCE_LIVE_ARMED_DEFAULT)

    def test_live_armed_defaults_to_false(self):
        self.assertFalse(safety.LIVE_ARMED)

    def test_env_cannot_bypass_gate_when_disarmed(self):
        with mock.patch.dict(os.environ, {"ENABLE_LIVE_TRADING": "true", "LIVE_CONFIRMATION": "true"}, clear=False):
            report = safety.evaluate_safety("LIVE")
        self.assertFalse(report.live_trading_allowed)
        self.assertIn("LIVE_ARMED", report.block_reason)

    def test_gate_opens_only_when_all_five_steps_complete(self):
        safety.LIVE_ARMED = True
        with mock.patch.dict(os.environ, {"ENABLE_LIVE_TRADING": "true", "LIVE_CONFIRMATION": "true"}, clear=False):
            report = safety.evaluate_safety("LIVE")
        self.assertTrue(report.live_trading_allowed)


class OrderManagerTests(unittest.TestCase):
    def setUp(self):
        self._saved = safety.LIVE_ARMED
        safety.LIVE_ARMED = False

    def tearDown(self):
        safety.LIVE_ARMED = self._saved

    def test_paper_submit_refuses_synthetic_fill_without_local_broker(self):
        manager = OrderManager(_noop_exchange(), TradingMode.PAPER, StateStore(":memory:"))
        with self.assertRaisesRegex(RuntimeError, "persistent local PaperBroker"):
            manager.submit_entry(symbol="XRPUSDT", side="BUY", quantity=0.01, client_order_id="c1")

    def test_live_submit_raises_when_disarmed(self):
        manager = OrderManager(_noop_exchange(), TradingMode.LIVE)
        with self.assertRaises(LiveTradingDisabled):
            manager.submit_entry(symbol="XRPUSDT", side="BUY", quantity=0.01, client_order_id="c1")

    def test_live_submit_passes_gate_when_armed(self):
        safety.LIVE_ARMED = True
        manager = OrderManager(_noop_exchange(), TradingMode.LIVE)
        with mock.patch.dict(os.environ, {"ENABLE_LIVE_TRADING": "true", "LIVE_CONFIRMATION": "true"}, clear=False):
            with self.assertRaises(RuntimeError):
                # The noop exchange still rejects; we only care that the gate opened.
                manager.submit_entry(symbol="XRPUSDT", side="BUY", quantity=0.01, client_order_id="c1")


class ReconciliationLoopTests(unittest.TestCase):
    def _exchange_with_positions(self, positions):
        class _Client:
            def position(self, symbol): return {"positionAmt": positions.get(symbol, 0)}
            def open_orders(self, symbol): return []
        return _Client()

    def test_mismatch_halts_new_entries(self):
        runtime = TradingRuntime(config=_temp_config(), database_path=":memory:")
        runtime.store.save_position({
            "symbol": "XRPUSDT", "strategy_id": "HTF_SWEEP_CISD_SAFE",
            "quantity": 0.5, "side": "LONG", "entry_price": 100.0,
            "mark_price": 100.0, "unrealized_pnl": 0.0,
        })
        engine = ReconciliationEngine(_noop_exchange(), runtime.store, mode=TradingMode.PAPER)
        loop = ReconciliationLoop(runtime, engine, interval_seconds=5)
        report = loop.run_once()
        self.assertFalse(report["healthy"])
        self.assertTrue(runtime.snapshot()["new_entries_halted"])

    def test_match_keeps_entries_open(self):
        runtime = TradingRuntime(config=_temp_config(), database_path=":memory:")
        trade = Trade(
            trade_id="t-1", symbol="XRPUSDT", strategy_id="HTF_SWEEP_CISD_SAFE",
            strategy_version="1.0", status=TradeStatus.ACTIVE, side="LONG",
            signal_time=0, filled_quantity=0.5, entry_price=100.0,
        )
        runtime.store.save_trade(trade)
        runtime.store.save_position({
            "symbol": "XRPUSDT", "strategy_id": "HTF_SWEEP_CISD_SAFE",
            "quantity": 0.5, "side": "LONG", "entry_price": 100.0,
            "mark_price": 100.0, "unrealized_pnl": 0.0,
        })
        runtime.store.save_order({
            "order_id": "stop-1", "client_order_id": "stop-1", "trade_id": "t-1",
            "symbol": "XRPUSDT", "strategy_id": "HTF_SWEEP_CISD_SAFE",
            "side": "SELL", "type": "STOP_MARKET", "requested_qty": 0.5,
            "filled_qty": 0.0, "status": "NEW", "raw": {},
        })
        engine = ReconciliationEngine(_noop_exchange(), runtime.store, mode=TradingMode.PAPER)
        loop = ReconciliationLoop(runtime, engine, interval_seconds=5)
        report = loop.run_once()
        self.assertTrue(report["healthy"])
        self.assertFalse(runtime.snapshot()["new_entries_halted"])

    def test_loop_starts_and_stops_thread(self):
        runtime = TradingRuntime(config=_temp_config(), database_path=":memory:")
        engine = ReconciliationEngine(_noop_exchange(), runtime.store, mode=TradingMode.PAPER)
        loop = ReconciliationLoop(runtime, engine, interval_seconds=5)
        loop.start()
        self.assertTrue(loop.is_running())
        loop.stop(timeout=2.0)
        self.assertFalse(loop.is_running())


class PnlSnapshotTests(unittest.TestCase):
    def test_daily_loss_within_limit_when_zero(self):
        snap = PnlSnapshot(0.0, 0, 0, 0.0)
        self.assertTrue(snap.within_daily_loss_limit(1000.0, 0.03))

    def test_daily_loss_blocks_when_exceeded(self):
        snap = PnlSnapshot(-100.0, 1, 0, 0.0)
        # 100 > 1000 * 0.03 = 30, so blocked
        self.assertFalse(snap.within_daily_loss_limit(1000.0, 0.03))

    def test_daily_loss_allows_when_within(self):
        snap = PnlSnapshot(-20.0, 1, 0, 0.0)
        # 20 < 30, allowed
        self.assertTrue(snap.within_daily_loss_limit(1000.0, 0.03))


class StartupCheckTests(unittest.TestCase):
    def test_banner_does_not_raise_in_paper(self):
        from aetherforge.startup_check import banner, run
        report = run()
        self.assertIn(report.mode, {"PAPER", "LIVE"})
        rendered = banner(report)
        self.assertIn("AETHERFORGE STARTUP", rendered)
        self.assertIn("XRPUSDT", rendered)


if __name__ == "__main__":
    unittest.main()
