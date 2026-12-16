from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path("data/distributed_generation")
MODEL_DIR = DATA_DIR / "model"
ALL_TREND = DATA_DIR / "installed_dg_trends_solar_all.csv"
SOLAR_ONLY_TREND = DATA_DIR / "installed_dg_trends_solar_only.csv"
SOLAR_BATTERY_TREND = DATA_DIR / "installed_dg_trends_solar_with_battery.csv"
RES_TREND = DATA_DIR / "installed_dg_trends_solar_residential.csv"
REGION = DATA_DIR / "solar_installations_by_region.csv"
SOURCE_METADATA = Path("data/metadata/distributed_generation_sources.json")
OUT_ALL_PROVENANCE = MODEL_DIR / "national_solar_all_monthly_provenance.json"
OUT_ALL_TREND = MODEL_DIR / "national_solar_all_monthly.csv"
OUT_SOLAR_ONLY_TREND = MODEL_DIR / "national_solar_only_monthly.csv"
OUT_SOLAR_BATTERY_TREND = MODEL_DIR / "national_solar_with_battery_monthly.csv"
OUT_BATTERY_ATTACHMENT = MODEL_DIR / "national_solar_battery_attachment_monthly.csv"
OUT_RES_TREND = MODEL_DIR / "national_residential_solar_monthly.csv"
OUT_REGIONS = MODEL_DIR / "current_residential_solar_by_region.csv"
OUT_SUMMARY = MODEL_DIR / "distributed_solar_summary.json"

BATTERY_CATEGORY_RELIABLE_FROM = "2023-11-01"


def read_guehmt(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    header_index = next((i for i, line in enumerate(lines) if line.lower().startswith("month end,")), None)
    if header_index is None:
        raise RuntimeError(f"Could not locate GUEHMT data header in {path}")
    return list(csv.DictReader(io.StringIO("\n".join(lines[header_index:]))))


def numeric(value: str | None, default: float = 0.0) -> float:
    """Parse EMI numeric cells, treating blank cells as zero/default.

    GUEHMT leaves average-capacity fields blank in months with no installations,
    rather than emitting a numeric zero.
    """
    if value is None or not str(value).strip():
        return default
    return float(value)


def integer(value: str | None, default: int = 0) -> int:
    return int(numeric(value, float(default)))


def trend_row(row: dict[str, str]) -> dict[str, object]:
    return {
        "month_end": datetime.strptime(row["Month end"], "%d/%m/%Y").date().isoformat(),
        "icp_count": integer(row.get("ICP count")),
        "icp_uptake_rate_pct": numeric(row.get("ICP uptake rate (%)")),
        "installed_capacity_mw": numeric(row.get("Total capacity installed (MW)")),
        "average_capacity_kw": numeric(row.get("Avg. capacity installed (kW)")),
        "new_installations": integer(row.get("ICP count - new installations")),
        "average_new_install_capacity_kw": numeric(row.get("Avg. capacity - new installations (kW)")),
    }


def load_trend(path: Path) -> list[dict[str, object]]:
    return [trend_row(row) for row in read_guehmt(path) if row.get("Month end")]


def write_trend(rows: list[dict[str, object]], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {output} ({len(rows)} rows)")


def normalize_trend(path: Path, output: Path) -> list[dict[str, object]]:
    rows = load_trend(path)
    write_trend(rows, output)
    return rows


def read_optional_json(path: Path) -> dict[str, object]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def component_report(path: Path, expected: str) -> tuple[str, dict[str, object]] | None:
    """Require unambiguous national category and a recorded GUEHMT export date."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    run = next((line[8:].strip() for line in lines if line.startswith("Run at: ")), "")
    try:
        day = datetime.strptime(run, "%Y%m%d%H%M%S").date().isoformat()
    except ValueError:
        return None
    if not {"Region type,New Zealand", "Market segment,All ICPs",
            "Capacity,All combined", f"Fuel type,{expected}"}.issubset(lines):
        return None
    rows = read_guehmt(path)
    expected_row_types = {expected, "Solar"} if expected == "Solar (without battery)" else {expected}
    if not rows or any(
        row.get("Region ID") != "NZ" or row.get("Capacity") != "All combined"
        or row.get("Fuel type") not in expected_row_types
        for row in rows
    ):
        return None
    latest = max(rows, key=lambda row: datetime.strptime(row["Month end"], "%d/%m/%Y"))
    if sum(row["Month end"] == latest["Month end"] for row in rows) != 1:
        return None
    required = ("ICP count", "ICP uptake rate (%)", "Total capacity installed (MW)",
                "ICP count - new installations")
    if any(not latest.get(key, "").strip() for key in required):
        return None
    if integer(latest["ICP count - new installations"]) and not latest.get(
        "Avg. capacity - new installations (kW)", ""
    ).strip():
        return None
    result = trend_row(latest)
    if any(not math.isfinite(float(value)) or float(value) < 0 for key, value in result.items() if key != "month_end"):
        return None
    return day, result


def plan_national_solar(
    direct_rows: list[dict[str, object]],
    solar_only_path: Path,
    battery_path: Path,
    region_path: Path,
    metadata: dict[str, object],
    previous: dict[str, object],
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Preserve verified derived rows across rolling snapshots; prefer direct rows."""
    direct = {str(row["month_end"]): row for row in direct_rows}
    if not direct:
        raise RuntimeError("National all-solar export has no monthly data")
    datasets = metadata.get("datasets", {})
    direct_key = "installed_distributed_generation_trends_solar_all"
    only_key = "installed_distributed_generation_trends_solar_only"
    battery_key = "installed_distributed_generation_trends_solar_with_battery"
    region_key = "solar_installations_by_region"
    past = dict(previous.get("derived_months", {}))
    reconciliations = dict(previous.get("official_reconciliations", {}))
    rows = {**{month: entry["row"] for month, entry in past.items()}, **direct}
    for month in sorted(direct.keys() & past.keys()):
        source_row = direct[month]
        derived_row = past[month]["row"]
        if reconciliations.get(month, {}).get("direct_row") == source_row:
            continue
        reconciliations[month] = {
            "direct_source": datasets.get(direct_key, {}).get("request_url"),
            "direct_sha256": datasets.get(direct_key, {}).get("sha256"),
            "direct_row": source_row,
            "official_minus_derived": {
                "icp_count": int(source_row["icp_count"]) - int(derived_row["icp_count"]),
                "installed_capacity_mw": round(float(source_row["installed_capacity_mw"]) - float(derived_row["installed_capacity_mw"]), 6),
                "new_installations": int(source_row["new_installations"]) - int(derived_row["new_installations"]),
            },
        }

    def source(key, path):
        item = datasets.get(key, {})
        if not item.get("sha256") or str(item.get("source_status", "")).startswith("stale_"):
            return None
        if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            return None
        return {"url": item.get("request_url"), "sha256": item["sha256"],
                "last_modified": item.get("last_modified")}

    only_source = source(only_key, solar_only_path)
    battery_source = source(battery_key, battery_path)
    region_source = source(region_key, region_path)
    if only_source and battery_source and region_source:
        only_report = component_report(solar_only_path, "Solar (without battery)")
        battery_report = component_report(battery_path, "Solar (with battery)")
        if only_report and battery_report:
            day, only = only_report
            battery_day, battery = battery_report
            month = str(only["month_end"])
            count = int(only["icp_count"]) + int(battery["icp_count"])
            mw = round(float(only["installed_capacity_mw"]) + float(battery["installed_capacity_mw"]), 6)
            regional = []
            try:
                # The remote snapshot timestamp corroborates release vintage, not
                # an observation date. Exact connections and rounded MW also must match.
                snapshot_day = parsedate_to_datetime(region_source["last_modified"]).astimezone(
                    ZoneInfo("Pacific/Auckland")
                ).date().isoformat()
            except (TypeError, ValueError, AttributeError):
                snapshot_day = None
            if (
                month == battery["month_end"] and month > max(direct)
                and month >= max(rows) and month >= BATTERY_CATEGORY_RELIABLE_FROM
                and day == battery_day == snapshot_day and count > 0 and mw >= 0
            ):
                with region_path.open("r", encoding="utf-8-sig", newline="") as handle:
                    regional = [row for row in csv.DictReader(handle)
                                if row.get("RegionType") == "NZ" and row.get("RegionCode") == "NZ"
                                and row.get("MarketSegment") == "All"]
            if (len(regional) == 1 and count == int(regional[0]["ICPs"])
                and abs(mw - float(regional[0]["GenerationCapacityKilowattsSum"]) / 1000) <= 0.00105):
                new_only = int(only["new_installations"])
                new_battery = int(battery["new_installations"])
                new = new_only + new_battery
                row = {
                    "month_end": month,
                    "icp_count": count,
                    "icp_uptake_rate_pct": round(float(only["icp_uptake_rate_pct"]) + float(battery["icp_uptake_rate_pct"]), 5),
                    "installed_capacity_mw": mw,
                    "average_capacity_kw": round(mw * 1000 / count, 3),
                    "new_installations": new,
                    "average_new_install_capacity_kw": round((new_only * float(only["average_new_install_capacity_kw"]) + new_battery * float(battery["average_new_install_capacity_kw"])) / new, 3) if new else 0.0,
                }
                past[month] = {
                    "method": "derived_ea_solar_without_plus_with_battery",
                    "release_day_nz": day,
                    "solar_without_battery": only_source,
                    "solar_with_battery": battery_source,
                    "corroborating_regional_snapshot": region_source,
                    "regional_total_icps": count,
                    "regional_total_capacity_mw": float(regional[0]["GenerationCapacityKilowattsSum"]) / 1000,
                    "row": row,
                }
                rows[month] = row

    latest = max(rows)
    return [rows[month] for month in sorted(rows)], {
        "latest_month": latest,
        "latest_source": "direct_ea_solar_all" if latest in direct else "derived_ea_solar_without_plus_with_battery",
        "direct_latest_month": max(direct),
        "derived_months": past,
        "official_reconciliations": reconciliations,
    }


def build_battery_attachment(
    all_rows: list[dict[str, object]],
    solar_only_rows: list[dict[str, object]],
    explicit_battery_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    solar_only_by_month = {str(row["month_end"]): row for row in solar_only_rows}
    explicit_by_month = {str(row["month_end"]): row for row in explicit_battery_rows}
    rows: list[dict[str, object]] = []

    for all_row in all_rows:
        month = str(all_row["month_end"])
        solar_only = solar_only_by_month.get(month)
        explicit = explicit_by_month.get(month)
        if solar_only is None or explicit is None:
            continue

        all_count = int(all_row["icp_count"])
        only_count = int(solar_only["icp_count"])
        explicit_count = int(explicit["icp_count"])
        subtraction_count = max(0, all_count - only_count)
        all_new = int(all_row["new_installations"])
        only_new = int(solar_only["new_installations"])
        explicit_new = int(explicit["new_installations"])
        subtraction_new = max(0, all_new - only_new)

        rows.append(
            {
                "month_end": month,
                "all_solar_icps": all_count,
                "solar_only_icps": only_count,
                "solar_plus_battery_icps": explicit_count,
                "solar_plus_battery_icps_subtraction_check": subtraction_count,
                "battery_attachment_share_of_solar_pct": round(explicit_count / all_count * 100.0, 5) if all_count else 0.0,
                "all_new_solar_installations": all_new,
                "new_solar_only_installations": only_new,
                "new_solar_plus_battery_installations": explicit_new,
                "new_solar_plus_battery_installations_subtraction_check": subtraction_new,
                "battery_attachment_share_of_new_solar_pct": round(explicit_new / all_new * 100.0, 5) if all_new else 0.0,
                "solar_plus_battery_registered_capacity_mw": float(explicit["installed_capacity_mw"]),
                "solar_plus_battery_average_registered_kw": float(explicit["average_capacity_kw"]),
                "solar_plus_battery_average_new_registered_kw": float(explicit["average_new_install_capacity_kw"]),
                "category_reliability": "post_2023_11_registry_categories" if month >= BATTERY_CATEGORY_RELIABLE_FROM else "legacy_category_caution",
            }
        )

    OUT_BATTERY_ATTACHMENT.parent.mkdir(parents=True, exist_ok=True)
    with OUT_BATTERY_ATTACHMENT.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {OUT_BATTERY_ATTACHMENT} ({len(rows)} rows)")
    return rows


def normalize_regions() -> tuple[list[dict[str, object]], dict[str, dict[str, float]]]:
    regional_rows: list[dict[str, object]] = []
    national: dict[str, dict[str, float]] = {}
    with REGION.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            segment = row["MarketSegment"]
            if row["RegionType"] == "NZ":
                national[segment] = {
                    "icps": int(row["ICPs"]),
                    "average_capacity_kw": float(row["GenerationCapacityKilowattsAvg"]),
                    "capacity_mw": float(row["GenerationCapacityKilowattsSum"]) / 1000.0,
                }
            if row["RegionType"] == "REG_COUNCIL" and segment == "Res":
                regional_rows.append(
                    {
                        "region_code": row["RegionCode"],
                        "region": row["Region"],
                        "residential_solar_icps": int(row["ICPs"]),
                        "average_capacity_kw": float(row["GenerationCapacityKilowattsAvg"]),
                        "installed_capacity_mw": round(float(row["GenerationCapacityKilowattsSum"]) / 1000.0, 6),
                    }
                )
    regional_rows.sort(key=lambda x: str(x["region"]))
    OUT_REGIONS.parent.mkdir(parents=True, exist_ok=True)
    with OUT_REGIONS.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(regional_rows[0].keys()))
        writer.writeheader()
        writer.writerows(regional_rows)
    print(f"Wrote {OUT_REGIONS} ({len(regional_rows)} regions)")
    return regional_rows, national


def latest_on_or_before(rows: list[dict[str, object]], date: str) -> dict[str, object] | None:
    candidates = [row for row in rows if str(row["month_end"]) <= date]
    return candidates[-1] if candidates else None


def main() -> None:
    all_rows, all_provenance = plan_national_solar(
        load_trend(ALL_TREND), SOLAR_ONLY_TREND, SOLAR_BATTERY_TREND, REGION,
        read_optional_json(SOURCE_METADATA), read_optional_json(OUT_ALL_PROVENANCE),
    )
    write_trend(all_rows, OUT_ALL_TREND)
    OUT_ALL_PROVENANCE.write_text(json.dumps(all_provenance, indent=2) + "\n", encoding="utf-8")
    print(f"National all-solar {all_provenance['latest_month']}: {all_provenance['latest_source']}")
    solar_only_rows = normalize_trend(SOLAR_ONLY_TREND, OUT_SOLAR_ONLY_TREND)
    explicit_battery_rows = normalize_trend(SOLAR_BATTERY_TREND, OUT_SOLAR_BATTERY_TREND)
    battery_rows = build_battery_attachment(all_rows, solar_only_rows, explicit_battery_rows)
    res_rows = normalize_trend(RES_TREND, OUT_RES_TREND)
    regional_rows, national_snapshot = normalize_regions()

    res_2024 = latest_on_or_before(res_rows, "2024-12-31")
    all_2024 = latest_on_or_before(all_rows, "2024-12-31")
    latest_res = res_rows[-1]
    latest_all = all_rows[-1]
    latest_battery = battery_rows[-1] if battery_rows else None

    summary = {
        "historical": {
            "2024_year_end": {
                "residential_solar": res_2024,
                "all_solar": all_2024,
            },
            "latest_trend": {
                "residential_solar": latest_res,
                "all_solar": latest_all,
                "all_solar_source": all_provenance["latest_source"],
                "solar_battery_attachment": latest_battery,
            },
        },
        "current_registry_snapshot": {
            "residential": national_snapshot.get("Res"),
            "business": national_snapshot.get("Bus"),
            "all": national_snapshot.get("All"),
            "regional_residential_capacity_mw_sum": round(sum(float(r["installed_capacity_mw"]) for r in regional_rows), 6),
            "regional_residential_icps_sum": sum(int(r["residential_solar_icps"]) for r in regional_rows),
        },
        "model_use": {
            "distributed_solar_scope": "Future distributed-solar scenarios use <25 kW ICP adoption plus a separate 25 kW to <1 MW capacity component; >=1 MW is treated as utility-scale.",
            "battery_attachment_observation": "Primary battery counts and connection-capacity figures use the explicit EA Solar (with battery) GUEHMT series. solar_all minus Solar-only is retained only as an audit cross-check. Treat pre-November-2023 category history cautiously because registry recategorisation is not reliably backdated.",
            "battery_power_interpretation": "Solar-with-battery registered generation capacity is the lesser of summed generating capacity or inverter/injection capacity. It is useful as an observed connection-power ceiling, especially for peak-support modelling, but is not battery-only power and is not storage energy capacity.",
            "battery_energy_duration": "Until public aggregated registry kWh data become available, model battery energy conservatively with 1.0 h low, 1.5 h central, and 2.0 h high duration assumptions. Replace these where defensible observed EA battery storage data are available.",
            "gross_generation_method": "Apply regional observed/representative solar yield (kWh per installed kW) to distributed installed capacity.",
        },
    }
    OUT_SUMMARY.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_SUMMARY}")
    if latest_battery:
        print(
            "Latest explicit solar+battery series: "
            f"{latest_battery['solar_plus_battery_icps']:,} ICPs, "
            f"{latest_battery['battery_attachment_share_of_solar_pct']:.1f}% of solar ICPs, "
            f"{latest_battery['solar_plus_battery_registered_capacity_mw']:.1f} MW registered connection capacity, "
            f"{latest_battery['battery_attachment_share_of_new_solar_pct']:.1f}% of new solar installs."
        )


if __name__ == "__main__":
    main()
