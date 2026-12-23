"""Nightly Pinggan price job (SRS 6.2).

Downloads OpenDOSM PriceCatcher data, cleans it, and writes 30-day price
statistics for the items in items.csv: one JSON file per state plus a
national file and a manifest, ready to publish on GitHub Pages.

Usage:
    python -m pricejob.build --out site [--cache .cache] [--today YYYY-MM-DD]

Data: OpenDOSM PriceCatcher, CC BY 4.0 (https://open.dosm.gov.my).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

BASE_URL = "https://storage.data.gov.my/pricecatcher"
EXPECTED_COLUMNS = {"date", "premise_code", "item_code", "price"}
WINDOW_DAYS = 30
MAX_DATA_LAG_DAYS = 7  # how far DOSM's newest date may trail the run date; older than this fails the job
MALAYSIA = timezone(timedelta(hours=8))  # DOSM's dates are Malaysian; the runner's clock is UTC
PREMISE_WINDOW_DAYS = 7  # FR-COST-3: a favourite shop's price must be ≤ 7 days old
MIN_OBS_AREA = 3  # SRS 6.3: district and state medians need at least 3 observations
MAX_ROW_DROP = 0.30  # NFR-MAINT-2: fail if the cleaned row count drops more than this
ATTRIBUTION = "Source: DOSM PriceCatcher (CC BY 4.0)"
SCHEMA_VERSION = 1


class JobError(Exception):
    """A failure that must stop the job and leave the last good files in place."""


@dataclass
class Report:
    rows_downloaded: int = 0
    rows_bad: int = 0
    rows_future: int = 0
    rows_outside_window: int = 0
    rows_unmapped: int = 0
    rows_outliers: int = 0
    rows_used: int = 0
    newest_date: str | None = None
    data_lag_days: int | None = None
    notes: list[str] = field(default_factory=list)


# --- Download -------------------------------------------------------------


def fetch(name: str, cache: Path) -> Path:
    """Downloads BASE_URL/name into cache (re-downloading each run)."""
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / name
    request = urllib.request.Request(f"{BASE_URL}/{name}", headers={"User-Agent": "pinggan-price-job"})
    try:
        with urllib.request.urlopen(request, timeout=300) as response, open(target, "wb") as out:
            out.write(response.read())
    except Exception as e:  # noqa: BLE001 - any download failure stops the job
        raise JobError(f"download failed for {name}: {e}") from e
    return target


def months_needed(today: date) -> list[str]:
    """Every month the price window can reach, oldest first.

    The window ends at DOSM's newest date, not today, so this reaches back
    WINDOW_DAYS from the oldest newest-date we allow (MAX_DATA_LAG_DAYS
    behind today). Early in a month that is three files.
    """
    oldest = today - timedelta(days=MAX_DATA_LAG_DAYS + WINDOW_DAYS - 1)
    month = oldest.replace(day=1)
    months = []
    while month <= today:
        months.append(month.strftime("%Y-%m"))
        month = (month + timedelta(days=32)).replace(day=1)
    return months


def load_prices(today: date, cache: Path, report: Report) -> pd.DataFrame:
    """Every month's prices. Only the current month's file may be missing:
    without an earlier one the window would have days missing, unnoticed."""
    frames = []
    for month in months_needed(today):
        try:
            frames.append(pd.read_parquet(fetch(f"pricecatcher_{month}.parquet", cache)))
        except JobError as e:
            if month != today.strftime("%Y-%m"):
                raise
            # Early in a month the new file may not exist yet.
            report.notes.append(f"skipped {month}: {e}")
    if not frames:
        raise JobError("no PriceCatcher price file could be downloaded")
    prices = pd.concat(frames, ignore_index=True)
    missing = EXPECTED_COLUMNS - set(prices.columns)
    if missing:
        raise JobError(f"PriceCatcher schema changed; missing columns {sorted(missing)}")
    report.rows_downloaded = len(prices)
    return prices


# --- Cleaning --------------------------------------------------------------


def unique_premises(premises: pd.DataFrame, report: Report) -> pd.DataFrame:
    """Keeps the first row per premise code: a repeated code would count each
    of its prices once per copy when prices are joined to premises."""
    dupes = int(premises["premise_code"].duplicated().sum())
    if dupes:
        report.notes.append(f"lookup_premise.csv repeats {dupes} premise code(s); kept the first of each")
    return premises.drop_duplicates("premise_code")


def clean(prices: pd.DataFrame, premises: pd.DataFrame, item_codes: set[int], report: Report) -> pd.DataFrame:
    """Drops bad rows, keeps mapped items, and adds state and district."""
    df = prices.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    known = premises[premises["premise_code"] > 0]
    df = df.merge(known[["premise_code", "state", "district"]], on="premise_code", how="left")

    good = df["date"].notna() & (df["price"] > 0) & df["state"].notna() & df["district"].notna()
    report.rows_bad = int((~good).sum())
    df = df[good]

    mapped = df["item_code"].isin(item_codes)
    report.rows_unmapped = int((~mapped).sum())
    return df[mapped]


def drop_future(df: pd.DataFrame, today: date, report: Report) -> pd.DataFrame:
    """Drops rows dated after today. One mistyped date would otherwise become
    the newest date, moving the window and hiding stale data."""
    future = df["date"] > pd.Timestamp(today)
    report.rows_future = int(future.sum())
    return df[~future]


def check_fresh(newest: date, today: date, report: Report) -> None:
    """Fails the job when DOSM's newest price is more than MAX_DATA_LAG_DAYS old."""
    report.newest_date = newest.isoformat()
    report.data_lag_days = (today - newest).days
    if report.data_lag_days > MAX_DATA_LAG_DAYS:
        reasons = "".join(f"; {note}" for note in report.notes)
        raise JobError(
            f"source data is stale: newest price is {newest}, {report.data_lag_days} days before {today} "
            f"(limit {MAX_DATA_LAG_DAYS}){reasons}"
        )


def in_window(df: pd.DataFrame, report: Report) -> tuple[pd.DataFrame, date, date]:
    """Keeps the last WINDOW_DAYS days, ending at the newest date in the data."""
    end = df["date"].max()
    start = end - pd.Timedelta(days=WINDOW_DAYS - 1)
    inside = df["date"] >= start
    report.rows_outside_window = int((~inside).sum())
    return df[inside], start.date(), end.date()


def drop_outliers(df: pd.DataFrame, report: Report) -> pd.DataFrame:
    """Drops prices outside 1.5 × IQR per item, state and ISO week (SRS 6.2)."""
    week = df["date"].dt.isocalendar()
    keys = [df["item_code"], df["state"], week["year"], week["week"]]
    q1 = df.groupby(keys)["price"].transform(lambda s: s.quantile(0.25))
    q3 = df.groupby(keys)["price"].transform(lambda s: s.quantile(0.75))
    iqr = q3 - q1
    keep = (df["price"] >= q1 - 1.5 * iqr) & (df["price"] <= q3 + 1.5 * iqr)
    report.rows_outliers = int((~keep).sum())
    return df[keep]


# --- Statistics ------------------------------------------------------------


def _stats(group: pd.DataFrame) -> dict:
    return {
        "median": round(float(group["price"].median()), 2),
        "min": round(float(group["price"].min()), 2),
        "max": round(float(group["price"].max()), 2),
        "n": int(len(group)),
        "asOf": group["date"].max().date().isoformat(),
    }


def build_tables(df: pd.DataFrame, end: date) -> tuple[dict, dict]:
    """Returns (per-state payload items, national items)."""
    national = {str(code): _stats(g) for code, g in df.groupby("item_code")}

    premise_start = pd.Timestamp(end) - pd.Timedelta(days=PREMISE_WINDOW_DAYS - 1)

    states: dict[str, dict] = {}
    for state, sdf in df.groupby("state"):
        items: dict[str, dict] = {}
        for code, idf in sdf.groupby("item_code"):
            entry = {"state": _stats(idf), "districts": {}, "premises": {}}
            for district, ddf in idf.groupby("district"):
                if len(ddf) >= MIN_OBS_AREA:
                    entry["districts"][district] = _stats(ddf)
            for premise, pdf in idf[idf["date"] >= premise_start].groupby("premise_code"):
                entry["premises"][str(premise)] = _stats(pdf)
            if entry["state"]["n"] < MIN_OBS_AREA:
                entry["state"] = None  # too few to trust; the app falls back to national
            items[str(code)] = entry
        states[state] = items
    return states, national


# --- Output ----------------------------------------------------------------


def slug(state: str) -> str:
    """'W.P. Kuala Lumpur' -> 'wp-kuala-lumpur'."""
    return re.sub(r"[^a-z0-9]+", "-", state.lower().replace(".", "")).strip("-")


def write_json(path: Path, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": path.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def fresh_staging(out: Path) -> Path:
    """An empty folder beside out to write into. Files left by a run that
    failed halfway are removed, so they can't be published with this one."""
    staging = out.with_name(out.name + ".new")
    if staging.exists():
        shutil.rmtree(staging)
    return staging


def previous_row_count(out: Path) -> int | None:
    manifest = out / "manifest.json"
    if not manifest.exists():
        return None
    try:
        return int(json.loads(manifest.read_text(encoding="utf-8"))["rowsUsed"])
    except (KeyError, ValueError, json.JSONDecodeError):
        return None


def run(out: Path, cache: Path, today: date, items_csv: Path) -> Report:
    report = Report()
    item_codes = set(pd.read_csv(items_csv)["item_code"].astype(int))
    premises = unique_premises(pd.read_csv(fetch("lookup_premise.csv", cache)), report)
    lookup_items = pd.read_csv(fetch("lookup_item.csv", cache))
    absent = item_codes - set(lookup_items["item_code"].astype(int))
    if absent:
        raise JobError(f"items.csv lists codes not in DOSM's item lookup: {sorted(absent)}")

    df = clean(load_prices(today, cache, report), premises, item_codes, report)
    df = drop_future(df, today, report)
    if df.empty:
        raise JobError(f"no usable rows for the mapped items ({report.rows_future} dated after {today})")
    df, start, end = in_window(df, report)
    check_fresh(end, today, report)
    df = drop_outliers(df, report)
    report.rows_used = len(df)

    before = previous_row_count(out)
    if before and report.rows_used < before * (1 - MAX_ROW_DROP):
        raise JobError(f"row count fell from {before} to {report.rows_used} (more than {MAX_ROW_DROP:.0%})")

    states, national = build_tables(df, end)
    window = {"from": start.isoformat(), "to": end.isoformat(), "days": WINDOW_DAYS}
    used_premises = premises[premises["premise_code"].isin(df["premise_code"].unique())]

    staging = fresh_staging(out)
    files = []
    for state, items in sorted(states.items()):
        shops = used_premises[used_premises["state"] == state]
        files.append(
            {
                "state": state,
                **write_json(
                    staging / f"{slug(state)}.json",
                    {
                        "schema": SCHEMA_VERSION,
                        "state": state,
                        "window": window,
                        "attribution": ATTRIBUTION,
                        "items": items,
                        # For the favourite-shop picker (FR-COST-9).
                        "premises": {
                            str(int(r.premise_code)): {
                                "name": r.premise,
                                "type": None if pd.isna(r.premise_type) else str(r.premise_type).strip(),
                                "district": r.district,
                            }
                            for r in shops.itertuples()
                        },
                    },
                ),
            }
        )
    files.append(
        {
            "state": None,
            **write_json(
                staging / "national.json",
                {"schema": SCHEMA_VERSION, "window": window, "attribution": ATTRIBUTION, "items": national},
            ),
        }
    )
    write_json(
        staging / "manifest.json",
        {
            "schema": SCHEMA_VERSION,
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "window": window,
            "attribution": ATTRIBUTION,
            "itemCount": len(item_codes),
            "rowsUsed": report.rows_used,
            "files": files,
        },
    )

    # Swap in the new files only once everything is written (NFR-MAINT-2).
    if out.exists():
        for old in out.glob("*.json"):
            old.unlink()
    out.mkdir(parents=True, exist_ok=True)
    for new in staging.glob("*.json"):
        new.replace(out / new.name)
    staging.rmdir()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("site"))
    parser.add_argument("--cache", type=Path, default=Path(".cache"))
    parser.add_argument("--items", type=Path, default=Path("items.csv"))
    parser.add_argument("--today", type=date.fromisoformat, default=datetime.now(MALAYSIA).date())
    args = parser.parse_args(argv)
    try:
        report = run(args.out, args.cache, args.today, args.items)
    except JobError as e:
        print(f"PRICE JOB FAILED: {e}", file=sys.stderr)
        return 1
    print(json.dumps(report.__dict__, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
