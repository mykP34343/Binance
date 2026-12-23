import csv
import io
import unittest
from datetime import datetime, timedelta, timezone

from aetherforge.friday_research import load_hourly_csv, run_friday_research


def hourly_csv(*, omit_index=None, trigger_continuations=False, trigger_bar_low=100.0):
    start = datetime(2024, 1, 5, 19, tzinfo=timezone.utc)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
    for index in range(25):
        if index == omit_index:
            continue
        open_price = (
            101.0 if trigger_continuations and index == 1
            else 106.0 if trigger_continuations and index >= 3
            else 100.0
        )
        close = 105.0 if trigger_continuations and index == 2 else open_price
        low = trigger_bar_low if index == 2 else open_price
        writer.writerow([
            (start + timedelta(hours=index)).isoformat(),
            open_price, max(open_price, close), low, close, 1,
        ])
    return output.getvalue()


class FridayResearchTests(unittest.TestCase):
    def test_runs_all_fifteen_configurations_and_applies_stop_loss(self):
        report = run_friday_research(hourly_csv(trigger_bar_low=95.0))

        self.assertEqual(report["complete_events"], 1)
        self.assertEqual(len(report["configs"]), 15)
        stop_config = next(
            result for result in report["configs"]
            if result["stop_loss_pct"] == 3.0 and result["config"] == "baseline_only"
        )
        self.assertEqual(stop_config["stop_exits"], 1)
        self.assertEqual(stop_config["trades"], 1)

    def test_continuations_add_two_sized_trades_without_lookahead_stop(self):
        report = run_friday_research(
            hourly_csv(trigger_continuations=True, trigger_bar_low=95.0)
        )
        result = next(
            row for row in report["configs"]
            if row["stop_loss_pct"] == 3.0 and row["config"] == "baseline+both"
        )

        self.assertEqual(result["trades"], 3)
        self.assertEqual(result["stop_exits"], 2)
        self.assertEqual(result["time_exits"], 1)

    def test_incomplete_windows_are_reported_and_do_not_pick_a_best_config(self):
        report = run_friday_research(hourly_csv(omit_index=12))

        self.assertEqual(report["complete_events"], 0)
        self.assertEqual(report["skipped_incomplete_windows"], 1)
        self.assertIsNone(report["best_config"])

    def test_rejects_invalid_ohlc_and_duplicate_timestamps(self):
        with self.assertRaisesRegex(ValueError, "inconsistent OHLC"):
            load_hourly_csv(
                "timestamp,open,high,low,close\n"
                "1704481200,100,99,98,100\n"
            )
        with self.assertRaisesRegex(ValueError, "duplicate timestamps"):
            load_hourly_csv(
                "timestamp,open,high,low,close\n"
                "1704481200,100,101,99,100\n"
                "1704481200,100,101,99,100\n"
            )
        with self.assertRaisesRegex(ValueError, "hourly candle"):
            load_hourly_csv(
                "timestamp,open,high,low,close\n"
                "2024-01-05T19:15:00Z,100,101,99,100\n"
            )

    def test_run_id_is_reproducible(self):
        csv_text = hourly_csv()

        first = run_friday_research(csv_text)
        second = run_friday_research(csv_text)

        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["data_hash"], second["data_hash"])


if __name__ == "__main__":
    unittest.main()
