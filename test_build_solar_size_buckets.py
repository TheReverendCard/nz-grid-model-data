import csv
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build_solar_size_buckets as buckets


HEADER = "StatisticalArea2Code,PhysicalAddressStreet,MarketSegment,ICPs,GenerationCapacityKilowattsAvg,GenerationCapacityKilowattsSum\n"
ROWS = (
    "1,A,All,2,24,48\n"
    "1,A,Res,2,24,48\n"
    "1,A,Bus,3 or less,30,\n"
    "1,B,All,3 or less,25,\n"
    "1,C,All,1,1000,1000\n"
)


class StreetBucketTests(unittest.TestCase):
    def run_builder(self, street_text, count=5, expected_hash=None):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            street = p / "street.csv"
            street.write_text(HEADER + street_text, encoding="utf-8")
            monthly = p / "monthly.csv"
            monthly.write_text(f"month_end,icp_count,installed_capacity_mw\n2026-11-30,{count},1.098\n")
            history = p / "history.csv"
            digest = hashlib.sha256(street.read_bytes()).hexdigest()
            with patch.object(sys, "argv", [
                "builder", "--street", str(street), "--monthly", str(monthly), "--history", str(history),
                "--history-only", "--expected-month", "2026-11-30", "--expected-street-sha256",
                digest if expected_hash is None else expected_hash,
            ]):
                buckets.main()
            with history.open() as handle:
                return {row["group"]: row for row in csv.DictReader(handle)}

    def test_overlapping_segments_are_ignored_and_boundaries_are_exact(self):
        rows = self.run_builder(ROWS)
        for group, expected_count, expected_mw in [
            ("small_lt_25_kw", 2, 0.048),
            ("larger_distributed_25_kw_to_lt_1_mw", 2, 0.050),
            ("utility_gte_1_mw", 1, 1.000),
        ]:
            self.assertEqual(float(rows[group]["estimated_icps"]), expected_count)
            self.assertAlmostEqual(float(rows[group]["capacity_mw"]), expected_mw)
            self.assertEqual(rows[group]["method"], buckets.METHOD)

    def test_duplicate_all_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate national All"):
            self.run_builder(ROWS + "1,A,All,1,20,20\n")

    def test_bad_snapshot_hash_rejected(self):
        with self.assertRaisesRegex(ValueError, "hash does not match"):
            self.run_builder(ROWS, expected_hash="wrong")

    def test_impossible_suppressed_count_rejected(self):
        with self.assertRaisesRegex(ValueError, "suppressed counts"):
            self.run_builder(ROWS, count=7)


if __name__ == "__main__":
    unittest.main()
