"""Unit tests for the price job. Run: python -m unittest discover -s tests"""

import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from pricejob.build import (
    Report,
    build_tables,
    clean,
    drop_outliers,
    fresh_staging,
    in_window,
    months_needed,
    slug,
    unique_premises,
)

PREMISES = pd.DataFrame(
    {
        "premise_code": [-1, 10, 11, 12, 20],
        "premise": ["Unknown", "Pasar A", "Pasar B", "Kedai C", "Pasar D"],
        "premise_type": [None, "Pasar Basah", "Pasar Basah", "Kedai Runcit", "Pasar Basah"],
        "state": [None, "Selangor", "Selangor", "Selangor", "Johor"],
        "district": [None, "Petaling", "Petaling", "Klang", "Muar"],
    }
)


def prices(rows):
    return pd.DataFrame(rows, columns=["date", "premise_code", "item_code", "price"])


class TestBuild(unittest.TestCase):
    def test_months_needed_spans_previous_month(self):
        self.assertEqual(months_needed(date(2026, 11, 20)), ["2026-10", "2026-11"])

    def test_months_needed_covers_a_late_dosm_file(self):
        # On 31 March with DOSM a week behind, the window starts 23 February.
        self.assertEqual(months_needed(date(2026, 3, 31)), ["2026-02", "2026-03"])
        # Early in a month, a late file reaches two months back.
        self.assertEqual(months_needed(date(2026, 1, 3)), ["2025-11", "2025-12", "2026-01"])

    def test_months_needed_reaches_past_a_short_february(self):
        self.assertEqual(months_needed(date(2026, 3, 1)), ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(months_needed(date(2026, 3, 8)), ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(months_needed(date(2026, 3, 9)), ["2026-02", "2026-03"])

    def test_repeated_premise_codes_count_prices_once(self):
        doubled = pd.concat([PREMISES, PREMISES[PREMISES.premise_code == 10]], ignore_index=True)
        r = Report()
        unique = unique_premises(doubled, r)
        self.assertEqual(len(unique), len(PREMISES))
        self.assertEqual(r.notes, ["lookup_premise.csv repeats 1 premise code(s); kept the first of each"])
        df = clean(prices([["2026-11-01", 10, 1, 9.0]]), unique, {1}, Report())
        self.assertEqual(len(df), 1)

    def test_staging_starts_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            leftover = Path(tmp) / "site.new" / "old-state.json"
            leftover.parent.mkdir()
            leftover.write_text("{}")
            staging = fresh_staging(out)
            self.assertEqual(staging, Path(tmp) / "site.new")
            self.assertFalse(staging.exists())

    def test_slug(self):
        self.assertEqual(slug("W.P. Kuala Lumpur"), "wp-kuala-lumpur")
        self.assertEqual(slug("Negeri Sembilan"), "negeri-sembilan")

    def test_clean_drops_bad_rows_and_unmapped_items(self):
        r = Report()
        df = clean(
            prices(
                [
                    ["2026-11-01", 10, 1, 9.0],  # good
                    ["2026-11-01", 10, 1, 0.0],  # price not > 0
                    ["2026-11-01", 99, 1, 9.0],  # unknown premise
                    ["2026-11-01", -1, 1, 9.0],  # "Unknown Premise"
                    ["not a date", 10, 1, 9.0],  # bad date
                    ["2026-11-01", 10, 777, 9.0],  # not in items.csv
                ]
            ),
            PREMISES,
            {1},
            r,
        )
        self.assertEqual(len(df), 1)
        self.assertEqual(r.rows_bad, 4)
        self.assertEqual(r.rows_unmapped, 1)
        self.assertEqual(df.iloc[0]["district"], "Petaling")

    def test_window_keeps_last_30_days(self):
        r = Report()
        df = clean(
            prices([["2026-10-01", 10, 1, 9.0], ["2026-10-02", 10, 1, 9.0], ["2026-10-31", 10, 1, 9.0]]),
            PREMISES,
            {1},
            Report(),
        )
        kept, start, end = in_window(df, r)
        self.assertEqual((start, end), (date(2026, 10, 2), date(2026, 10, 31)))
        self.assertEqual(len(kept), 2)
        self.assertEqual(r.rows_outside_window, 1)

    def test_outliers_dropped_per_item_state_week(self):
        rows = [["2026-11-02", 10, 1, p] for p in (9.0, 9.2, 9.1, 8.9, 9.0, 90.0)]
        rows += [["2026-11-02", 20, 1, 90.0]]  # Johor: its own group, not an outlier there
        r = Report()
        df = drop_outliers(clean(prices(rows), PREMISES, {1}, Report()), r)
        self.assertEqual(r.rows_outliers, 1)
        self.assertNotIn(90.0, df[df.state == "Selangor"]["price"].tolist())
        self.assertIn(90.0, df[df.state == "Johor"]["price"].tolist())

    def test_tables_medians_and_minimum_observations(self):
        rows = [
            ["2026-11-20", 10, 1, 9.0],
            ["2026-11-20", 11, 1, 10.0],
            ["2026-11-19", 11, 1, 11.0],
            ["2026-11-01", 12, 1, 8.0],  # Klang: one row only
            ["2026-11-20", 20, 1, 12.0],  # Johor: one row only
        ]
        df = clean(prices(rows), PREMISES, {1}, Report())
        states, national = build_tables(df, date(2026, 11, 20))

        sel = states["Selangor"]["1"]
        self.assertEqual(sel["state"]["median"], 9.5)  # 8, 9, 10, 11
        self.assertEqual(sel["state"]["n"], 4)
        self.assertEqual(sel["districts"]["Petaling"]["median"], 10.0)
        self.assertNotIn("Klang", sel["districts"])  # fewer than 3 observations
        # Premise prices only from the last 7 days: Kedai C (1 Nov) is left out.
        self.assertEqual(set(sel["premises"]), {"10", "11"})
        self.assertEqual(sel["premises"]["11"]["median"], 10.5)

        self.assertIsNone(states["Johor"]["1"]["state"])  # 1 observation: app uses national
        self.assertEqual(national["1"]["median"], 10.0)  # 8, 9, 10, 11, 12
        self.assertEqual(national["1"]["asOf"], "2026-11-20")


if __name__ == "__main__":
    unittest.main()
