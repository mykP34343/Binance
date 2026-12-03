import tempfile
import unittest
from pathlib import Path

from aetherforge.config import load_config
from aetherforge.models import Signal
from aetherforge.risk import RiskEngine
from aetherforge.runtime import TradingRuntime
from aetherforge.store import StateStore


class CoreIsolationTests(unittest.TestCase):
    def test_runtime_exposes_only_the_replacement_strategy(self):
        runtime = TradingRuntime(config=load_config(), database_path=":memory:")
        snapshot = runtime.snapshot()["symbols"]
        self.assertEqual([item["symbol"] for item in snapshot], ["XRPUSDT"])
        self.assertEqual(snapshot[0]["strategy_id"], "HTF_SWEEP_CISD_SAFE")

    def test_signal_deduplication_is_strategy_version_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.db")
            try:
                signal = Signal("XRPUSDT", "HTF_SWEEP_CISD_SAFE", "LONG", 100, "test", strategy_version="1.0")
                next_version = Signal("XRPUSDT", "HTF_SWEEP_CISD_SAFE", "LONG", 100, "test", strategy_version="1.1")
                self.assertTrue(store.record_signal(signal))
                self.assertFalse(store.record_signal(signal))
                self.assertTrue(store.record_signal(next_version))
            finally:
                store.close()

    def test_risk_fails_closed_for_stale_data(self):
        config = load_config()
        decision = RiskEngine(config).approve(
            Signal("XRPUSDT", "HTF_SWEEP_CISD_SAFE", "LONG", 100, "test"),
            equity=10_000,
            entry_price=1.0,
            stop_price=0.95,
            open_positions=0,
            daily_pnl=0,
            daily_trades=0,
            data_fresh=False,
            reconciliation_healthy=True,
        )
        self.assertFalse(decision.approved)
        self.assertIn("stale", decision.reason)

    def test_runtime_halt_does_not_change_symbol_identity(self):
        runtime = TradingRuntime(database_path=":memory:")
        runtime.halt_new_entries("test")
        self.assertFalse(runtime.can_enter("XRPUSDT"))
        self.assertEqual(runtime.symbols["XRPUSDT"].strategy_id, "HTF_SWEEP_CISD_SAFE")


if __name__ == "__main__":
    unittest.main()
