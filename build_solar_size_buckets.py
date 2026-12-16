from __future__ import annotations

import argparse
import csv
import hashlib
import math
import json
from collections import defaultdict
from pathlib import Path

STREET = Path("data/distributed_generation/solar_installations_by_street.csv")
MONTHLY = Path("data/distributed_generation/model/national_solar_all_monthly.csv")
OUT_CSV = Path("data/distributed_generation/model/solar_size_buckets_current.csv")
OUT_JSON = Path("data/distributed_generation/model/solar_size_buckets_current.json")
HISTORY_CSV = Path("data/distributed_generation/model/solar_size_bucket_history.csv")

METHOD = "ea_street_all_v1"

BUCKETS = (
    ("lt_25_kw", 0.0, 25.0),
    ("25_to_lt_100_kw", 25.0, 100.0),
    ("100_to_lt_250_kw", 100.0, 250.0),
    ("250_to_lt_1000_kw", 250.0, 1000.0),
    ("gte_1000_kw", 1000.0, float("inf")),
)


def bucket_for(avg_kw: float) -> str:
    for name, lower, upper in BUCKETS:
        if lower <= avg_kw < upper:
            return name
    raise ValueError(f"Could not bucket average capacity {avg_kw}")


def latest_national(monthly: Path = MONTHLY) -> dict[str, str]:
    with monthly.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise RuntimeError(f"No rows in {monthly}")
    return rows[-1]


def parse_count(value: str) -> tuple[float | None, bool]:
    value = (value or "").strip()
    if not value or value.lower() == "3 or less":
        return None, True
    return float(value), False


def weighted_average_kw(values: dict[str, float]) -> float:
    return values["capacity_kw"] / values["icps"] if values["icps"] else 0.0


def append_history(
    source_month: str, ordered: list[dict[str, object]], model_groups: dict[str, dict[str, float]],
    source_sha256: str, history: Path,
) -> None:
    rows: list[dict[str, object]] = []
    if history.exists():
        with history.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        rows = [row for row in rows if row.get("source_month") != source_month]

    for row in ordered:
        rows.append(
            {
                "source_month": source_month,
                "method": METHOD,
                "street_sha256": source_sha256,
                "group": row["bucket"],
                "estimated_icps": row["estimated_icps"],
                "capacity_mw": row["capacity_mw"],
                "average_system_kw": row["average_system_kw"],
            }
        )
    for name, values in model_groups.items():
        rows.append(
            {
                "source_month": source_month,
                "method": METHOD,
                "street_sha256": source_sha256,
                "group": name,
                "estimated_icps": values["estimated_icps"],
                "capacity_mw": values["capacity_mw"],
                "average_system_kw": values["average_system_kw"],
            }
        )

    rows.sort(key=lambda row: (str(row["source_month"]), str(row["group"])))
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["source_month", "group", "estimated_icps", "capacity_mw", "average_system_kw", "method", "street_sha256"],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {history} ({len(rows)} rows)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--street", type=Path, default=STREET)
    parser.add_argument("--monthly", type=Path, default=MONTHLY)
    parser.add_argument("--history", type=Path, default=HISTORY_CSV)
    parser.add_argument("--history-only", action="store_true")
    parser.add_argument("--expected-street-sha256")
    parser.add_argument("--expected-month")
    args = parser.parse_args()
    digest = hashlib.sha256(args.street.read_bytes()).hexdigest()
    if args.expected_street_sha256 and digest != args.expected_street_sha256:
        raise ValueError("Street snapshot hash does not match the pinned source")
    latest = latest_national(args.monthly)
    if args.expected_month and latest["month_end"] != args.expected_month:
        raise ValueError("National monthly input does not match the pinned month")
    national_icps = float(latest["icp_count"])
    national_capacity_kw = float(latest["installed_capacity_mw"]) * 1000.0

    rows: list[dict[str, object]] = []
    exact_count_total = 0.0
    suppressed_rows = 0

    street_keys = set()
    with args.street.open("r", encoding="utf-8-sig", newline="") as handle:
        for source in csv.DictReader(handle):
            # All already includes residential and business; adding those rows again
            # biases allocation even when totals are subsequently reconciled.
            if source["MarketSegment"].strip() != "All":
                continue
            key = (source["StatisticalArea2Code"], source["PhysicalAddressStreet"])
            if key in street_keys:
                raise ValueError(f"Duplicate national All street key: {key!r}")
            street_keys.add(key)
            avg_kw = float(source["GenerationCapacityKilowattsAvg"])
            if not math.isfinite(avg_kw) or avg_kw < 0:
                raise ValueError(f"Invalid average capacity for {key!r}")
            count, suppressed = parse_count(source["ICPs"])
            if suppressed:
                suppressed_rows += 1
            else:
                exact_count_total += float(count)

            capacity_text = (source.get("GenerationCapacityKilowattsSum") or "").strip()
            capacity_kw = float(capacity_text) if capacity_text else None
            rows.append(
                {
                    "bucket": bucket_for(avg_kw),
                    "avg_kw": avg_kw,
                    "count": count,
                    "suppressed": suppressed,
                    "capacity_kw": capacity_kw,
                }
            )

    residual_count = national_icps - exact_count_total
    if not rows or not 0 <= residual_count <= 3 * suppressed_rows:
        raise ValueError("National ICP total cannot be reconciled to the street snapshot and its suppressed counts")
    suppressed_count_each = residual_count / suppressed_rows if suppressed_rows else 0.0
    for row in rows:
        if row["suppressed"]:
            row["count"] = suppressed_count_each

    known_capacity_kw = sum(float(r["capacity_kw"]) for r in rows if r["capacity_kw"] is not None)
    missing_rows = [r for r in rows if r["capacity_kw"] is None]
    residual_capacity_kw = national_capacity_kw - known_capacity_kw
    if residual_capacity_kw < -1 or (not missing_rows and abs(residual_capacity_kw) > 1):
        raise ValueError("National capacity cannot be reconciled to the street snapshot")
    residual_capacity_kw = max(0.0, residual_capacity_kw)
    missing_weight = sum(float(r["avg_kw"]) * float(r["count"]) for r in missing_rows)
    if residual_capacity_kw > 1 and missing_weight <= 0:
        raise ValueError("No usable weights for the suppressed capacity")
    for row in missing_rows:
        weight = float(row["avg_kw"]) * float(row["count"])
        row["capacity_kw"] = residual_capacity_kw * weight / missing_weight if missing_weight else 0.0

    totals: dict[str, dict[str, float]] = defaultdict(
        lambda: {"icps": 0.0, "capacity_kw": 0.0}
    )
    for row in rows:
        bucket = str(row["bucket"])
        count = float(row["count"])
        totals[bucket]["icps"] += count
        totals[bucket]["capacity_kw"] += float(row["capacity_kw"])

    ordered = []
    for name, _, _ in BUCKETS:
        values = totals[name]
        ordered.append(
            {
                "bucket": name,
                "estimated_icps": round(values["icps"], 1),
                "share_of_solar_icps_pct": round(values["icps"] / national_icps * 100.0, 4) if national_icps else 0.0,
                "capacity_mw": round(values["capacity_kw"] / 1000.0, 6),
                "average_system_kw": round(weighted_average_kw(values), 4),
                "share_of_solar_capacity_pct": round(values["capacity_kw"] / national_capacity_kw * 100.0, 4) if national_capacity_kw else 0.0,
            }
        )

    small = totals["lt_25_kw"]
    larger_names = ("25_to_lt_100_kw", "100_to_lt_250_kw", "250_to_lt_1000_kw")
    larger_distributed_icps = sum(totals[name]["icps"] for name in larger_names)
    larger_distributed_kw = sum(totals[name]["capacity_kw"] for name in larger_names)
    utility = totals["gte_1000_kw"]

    model_groups = {
        "small_lt_25_kw": {
            "estimated_icps": round(small["icps"], 1),
            "capacity_mw": round(small["capacity_kw"] / 1000.0, 6),
            "average_system_kw": round(weighted_average_kw(small), 4),
        },
        "larger_distributed_25_kw_to_lt_1_mw": {
            "estimated_icps": round(larger_distributed_icps, 1),
            "capacity_mw": round(larger_distributed_kw / 1000.0, 6),
            "average_system_kw": round(larger_distributed_kw / larger_distributed_icps, 4) if larger_distributed_icps else 0.0,
        },
        "utility_gte_1_mw": {
            "estimated_icps": round(utility["icps"], 1),
            "capacity_mw": round(utility["capacity_kw"] / 1000.0, 6),
            "average_system_kw": round(weighted_average_kw(utility), 4),
        },
    }

    summary = {
        "source_latest_month": latest["month_end"],
        "street_sha256": digest,
        "method_id": METHOD,
        "national_observed": {
            "solar_icps": int(national_icps),
            "installed_capacity_mw": round(national_capacity_kw / 1000.0, 6),
        },
        "method": {
            "classification": "Only national All rows, once per SA2 and street, are classified by group-average installed kW per ICP. Residential and business rows overlap and are excluded.",
            "small_scale": "<25 kW; intended population for ICP-adoption S-curves.",
            "larger_distributed": "25 kW to <1 MW; intended for capacity-growth modelling.",
            "utility_scale": ">=1 MW; exclude from distributed-adoption model and treat with project pipeline.",
            "privacy_suppression": f"{suppressed_rows} rows report '3 or less'. Their combined ICP count is reconciled to the national monthly total and distributed evenly; missing capacity is reconciled to the national capacity total in proportion to reported average kW times estimated count.",
            "edge_case_note": "Because the source is street-level aggregated data, a group average can occasionally place individual installations on the other side of a threshold. The street extract is a rolling snapshot, not independent month-end evidence.",
            "history": "Each source-month snapshot is appended to solar_size_bucket_history.csv. Once enough snapshots exist, true month-to-month and year-over-year growth can replace provisional historical proxies.",
        },
        "buckets": ordered,
        "model_groups": model_groups,
    }

    if args.history_only:
        append_history(str(latest["month_end"]), ordered, model_groups, digest, args.history)
        return

    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with OUT_CSV.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(ordered[0].keys()))
        writer.writeheader()
        writer.writerows(ordered)
    OUT_JSON.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    append_history(str(latest["month_end"]), ordered, model_groups, digest, args.history)

    print(f"Wrote {OUT_CSV}")
    print(f"Wrote {OUT_JSON}")
    print(f"Source month: {latest['month_end']}; observed {int(national_icps):,} solar ICPs, {national_capacity_kw / 1000:.1f} MW")
    for row in ordered:
        print(
            f"{row['bucket']}: {row['estimated_icps']:,.1f} ICPs, "
            f"{row['capacity_mw']:,.1f} MW, average {row['average_system_kw']:.1f} kW"
        )


if __name__ == "__main__":
    main()
