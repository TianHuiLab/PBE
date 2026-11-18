"""Chronological train/test split contracts for power-model data."""
from pathlib import Path
import tempfile
import unittest

import pandas as pd

from chronological_split import (
    ChronologicalSplitError,
    build_chronological_split,
    build_yj_chronological_windows,
    chronological_cutoff,
)


class ChronologicalSplitTests(unittest.TestCase):
    def test_cutoff_advances_to_next_whole_day(self):
        stamps = pd.to_datetime(
            ["2026-01-01 00:00", "2026-01-11 00:00"]
        )
        cutoff = chronological_cutoff(stamps, 0.8)
        self.assertEqual(cutoff, pd.Timestamp("2026-01-09"))

    def test_split_has_no_date_overlap_and_preserves_observed_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "SCS-01-01"
            (root / "out").mkdir(parents=True)
            source = root / "out" / "energy_v2_components.csv"
            pd.DataFrame({
                "t": [
                    "2026-01-01 00:00",
                    "2026-01-02 00:00",
                    "2026-01-04 00:00",
                    "2026-01-05 00:00",
                ]
            }).to_csv(source, index=False)
            summary = build_chronological_split(root, train_fraction=0.5)
            self.assertEqual(summary["cutoff"], "2026-01-03T00:00:00")
            self.assertEqual(summary["train_rows"], 2)
            self.assertEqual(summary["test_rows"], 2)
            self.assertEqual(summary["date_overlap_count"], 0)
            self.assertFalse(summary["random_sampling"])

    def test_invalid_fraction_is_rejected(self):
        with self.assertRaises(ChronologicalSplitError):
            chronological_cutoff(
                pd.to_datetime(["2026-01-01", "2026-01-02"]), 1.0
            )

    def test_yj_windows_are_entirely_after_cutoff(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "YJ-3D"
            (root / "power_model").mkdir(parents=True)
            split = {
                "schema_version": "1.0",
                "satellite_id": "YJ-3D",
                "split_unit": "date",
                "split_protocol": "chronological_holdout",
                "cutoff": "2026-10-09T00:00:00",
                "dates": ["2026-10-09", "2026-10-10"],
                "source": "unit-test",
            }
            (root / "power_model" / "validation_split.json").write_text(
                __import__("json").dumps(split), encoding="utf-8"
            )
            times = pd.date_range(
                "2026-10-09 00:00", "2026-10-10 23:00", freq="min"
            )
            pd.DataFrame({
                "t": times,
                "phase": ["日照"] * len(times),
                "bus_measure_W_mean": [120.0] * len(times),
            }).to_csv(root / "data_power_minute.csv", index=False)
            windows = build_yj_chronological_windows(
                root, count=3, window_minutes=10
            )
            self.assertEqual(len(windows), 3)
            self.assertTrue(
                pd.to_datetime(windows["start"]).ge(
                    pd.Timestamp("2026-10-09")
                ).all()
            )
            self.assertTrue(
                pd.to_datetime(windows["end"]).le(times.max()).all()
            )
            self.assertTrue(windows["start"].is_monotonic_increasing)


if __name__ == "__main__":
    unittest.main()
