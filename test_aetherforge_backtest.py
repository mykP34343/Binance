import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aetherforge.backtest import BacktestConfig, BacktestRunner, load_csv_candles, main
from aetherforge.market_data import Candle


class SignalOnce:
    def __init__(self):
        self.sent = False

    def process(self, candle):
        if self.sent:
            return None
        self.sent = True
        return {
            "kind": "SIGNAL",
            "timestamp": candle.timestamp,
            "side": "LONG",
            "entry_price": 100.0,
            "stop_price": 90.0,
            "take_profit_prices": [110.0, 120.0, 130.0],
            "market_entry": True,
        }


class BacktestTests(unittest.TestCase):
    def test_market_signal_fills_on_next_bar_and_stop_wins_same_bar_conflict(self):
        start = 1_700_000_100_000
        candles = [
            Candle(start, 100, 102, 98, 100),
            Candle(start + 900_000, 100, 111, 89, 100),
        ]
        result = BacktestRunner(
            BacktestConfig(initial_equity=10_000, max_notional_usdt=1_000),
            strategy=SignalOnce(),
        ).run(candles)

        trade = result["trades"][0]
        self.assertEqual(trade["entry_time"], candles[1].timestamp)
        self.assertEqual(trade["exit_fills"][0]["reason"], "STOP_LOSS")
        self.assertEqual(trade["exit_fills"][0]["quantity"], trade["quantity"])
        self.assertLess(trade["net_pnl"], 0)

    def test_limit_signal_does_not_fill_on_signal_bar(self):
        class LimitSignal(SignalOnce):
            def process(self, candle):
                result = super().process(candle)
                if result:
                    result["market_entry"] = False
                    result["entry_price"] = 95.0
                return result

        start = 1_700_000_100_000
        candles = [
            Candle(start, 100, 101, 90, 100),
            Candle(start + 900_000, 100, 104, 96, 101),
            Candle(start + 1_800_000, 98, 104, 94, 100),
            Candle(start + 2_700_000, 100, 101, 99, 100),
        ]
        result = BacktestRunner(strategy=LimitSignal()).run(candles)

        self.assertEqual(result["trades"][0]["entry_time"], candles[2].timestamp)

    def test_run_id_is_reproducible_for_same_data_and_assumptions(self):
        candles = [
            Candle(1_700_000_000_000 + i * 900_000, 100, 101, 99, 100)
            for i in range(3)
        ]
        config = BacktestConfig()

        first = BacktestRunner(config).run(candles)
        second = BacktestRunner(config).run(candles)

        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["config_hash"], second["config_hash"])

    def test_missing_15_minute_bar_is_rejected(self):
        start = 1_700_000_000_000
        candles = [
            Candle(start, 100, 101, 99, 100),
            Candle(start + 1_800_000, 100, 101, 99, 100),
        ]

        with self.assertRaisesRegex(ValueError, "contiguous"):
            BacktestRunner().run(candles)

    def test_cli_writes_reproducibility_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candles.csv"
            output = Path(directory) / "reports"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp", "open", "high", "low", "close"])
                writer.writerow([1_700_000_000_000, 100, 101, 99, 100])
                writer.writerow([1_700_000_900_000, 100, 101, 99, 100])
            with patch("sys.argv", ["backtest", "--csv", str(path), "--output", str(output)]):
                main()
            report_path = next(output.glob("*.json"))
            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(len(report["data_hash"]), 64)
        self.assertEqual(len(report["config_hash"]), 64)
        self.assertIn("execution_model", report)
        self.assertIn("metrics", report)

    def test_csv_loader_hashes_input_and_accepts_epoch_seconds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candles.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["time", "open", "high", "low", "close", "volume"])
                writer.writerow([1_700_000_000, 100, 101, 99, 100, 2])
            candles, data_hash = load_csv_candles(path)

        self.assertEqual(candles[0].timestamp, 1_700_000_000_000)
        self.assertEqual(len(data_hash), 64)


if __name__ == "__main__":
    unittest.main()
