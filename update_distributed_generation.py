from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import time
from datetime import datetime
from pathlib import Path

import requests

from normalize_distributed_generation import OUT_ALL_PROVENANCE, load_trend, plan_national_solar, read_optional_json

DATA_DIR = Path("data/distributed_generation")
META_PATH = Path("data/metadata/distributed_generation_sources.json")
CHART_STATE_PATH = Path("data/metadata/solar_size_split_chart_state.json")

DG_TRENDS_URL = "https://www.emi.ea.govt.nz/Retail/Download/DataReport/CSV/GUEHMT"
DG_TRENDS_BASE_PARAMS = {
    "DateFrom": "20130901",
    "FuelType": "solar_all",
    "Show": "CapacityAvg",
    "_rsdr": "ALL",
    "_si": "v|4",
}
DG_TRENDS_PATH = DATA_DIR / "installed_dg_trends_solar_all.csv"
DG_SOLAR_ONLY_TRENDS_PATH = DATA_DIR / "installed_dg_trends_solar_only.csv"
DG_SOLAR_BATTERY_TRENDS_PATH = DATA_DIR / "installed_dg_trends_solar_with_battery.csv"
DG_RESIDENTIAL_TRENDS_PATH = DATA_DIR / "installed_dg_trends_solar_residential.csv"

SOLAR_REGION_URL = (
    "https://emidatasets.blob.core.windows.net/publicdata/"
    "Datasets/Retail/SolarInstallations/SolarInstallationsByRegion.csv"
)
SOLAR_REGION_PATH = DATA_DIR / "solar_installations_by_region.csv"

SOLAR_STREET_URL = (
    "https://emidatasets.blob.core.windows.net/publicdata/"
    "Datasets/Retail/SolarInstallations/SolarInstallationsByStreet.csv"
)
SOLAR_STREET_PATH = DATA_DIR / "solar_installations_by_street.csv"


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def load_previous_metadata() -> dict[str, object]:
    if not META_PATH.exists():
        return {}
    try:
        return json.loads(META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def previous_dataset(metadata: dict[str, object], key: str) -> dict[str, object]:
    datasets = metadata.get("datasets", {})
    if not isinstance(datasets, dict):
        return {}
    record = datasets.get(key, {})
    return record if isinstance(record, dict) else {}


def cached_result(
    url: str, path: Path | None, previous: dict[str, object], status: str
) -> tuple[bytes, dict[str, str], bool] | None:
    if path is None or not path.is_file():
        return None
    content = path.read_bytes()
    recorded_hash = previous.get("sha256")
    if not recorded_hash or sha256_bytes(content) != recorded_hash:
        return None
    return content, {
        "url": str(previous.get("request_url") or url),
        "etag": str(previous.get("etag") or ""),
        "last_modified": str(previous.get("last_modified") or ""),
        "content_length": str(len(content)),
        "source_status": status,
    }, True


def fetch(
    url: str,
    *,
    params: dict[str, str] | None = None,
    previous: dict[str, object] | None = None,
    existing_path: Path | None = None,
    allow_unavailable: bool = False,
) -> tuple[bytes, dict[str, str], bool]:
    headers: dict[str, str] = {}
    previous = previous or {}
    if existing_path is not None and existing_path.exists():
        etag = str(previous.get("etag") or "")
        last_modified = str(previous.get("last_modified") or "")
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

    response: requests.Response | None = None
    retryable_statuses = {408, 429, 500, 502, 503, 504}
    max_attempts = 3

    for attempt in range(1, max_attempts + 1):
        try:
            # Keep a transient EMI outage from holding a daily source check open
            # for six minutes. Three 60-second read attempts are ample for this
            # lightweight CSV endpoint; after that we can safely retain the last
            # validated local copy when one exists.
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=(15, 60),
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt == max_attempts:
                fallback = cached_result(url, existing_path, previous, "stale_transport")
                if fallback is not None:
                    print(f"::warning:: {url}: {exc}; keeping validated cached copy (stale).")
                    return fallback
                raise
            delay = 5 * (2 ** (attempt - 1))
            print(
                f"Fetch attempt {attempt}/{max_attempts} failed for {url}: {exc}. "
                f"Retrying in {delay}s."
            )
            time.sleep(delay)
            continue

        if response.status_code in retryable_statuses and attempt < max_attempts:
            delay = 5 * (2 ** (attempt - 1))
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                delay = max(delay, int(retry_after))
            print(
                f"Fetch attempt {attempt}/{max_attempts} returned HTTP "
                f"{response.status_code} for {response.url}. Retrying in {delay}s."
            )
            response.close()
            time.sleep(delay)
            continue
        break

    if response is None:
        raise RuntimeError(f"No response received from {url}")
    if response.status_code == 304:
        cached = cached_result(response.url or url, existing_path, previous, "not_modified")
        if cached is None:
            raise RuntimeError(f"HTTP 304 without a verified cached copy for {url}")
        print(f"Unchanged {existing_path} (HTTP 304)")
        return cached
    unavailable = allow_unavailable and response.status_code in {404, 410}
    if response.status_code in retryable_statuses or unavailable:
        status = "stale_unavailable" if unavailable else "stale_http"
        fallback = cached_result(response.url or url, existing_path, previous, status)
        if fallback is not None:
            print(f"::warning:: {url}: HTTP {response.status_code}; keeping validated cached copy (stale).")
            return fallback

    response.raise_for_status()
    if not response.content:
        raise RuntimeError(f"Empty response from {response.url}")
    return response.content, {
        "url": response.url,
        "etag": response.headers.get("ETag", ""),
        "last_modified": response.headers.get("Last-Modified", ""),
        "source_status": "downloaded",
        "content_length": response.headers.get("Content-Length", str(len(response.content))),
    }, False


def validate_guehmt(content: bytes, label: str) -> None:
    sample = content[:4096]
    if b"Month end" not in sample and b"Month End" not in sample:
        raise RuntimeError(f"{label} GUEHMT download does not look like the expected CSV report")


def validate_csv(content: bytes, label: str, area_key: str) -> None:
    rows = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    required = {area_key, "MarketSegment", "ICPs", "GenerationCapacityKilowattsAvg", "GenerationCapacityKilowattsSum"}
    if not required.issubset(rows.fieldnames or ()) or next(rows, None) is None:
        raise RuntimeError(f"{label} download does not look like the expected nonempty CSV")


def canonicalize_guehmt(content: bytes) -> bytes:
    """Ignore EMI's per-request Run at header when deciding whether data changed."""
    normalized = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = normalized.split(b"\n")
    return b"\n".join(
        b"Run at: <volatile>" if line.startswith(b"Run at:") else line
        for line in lines
    )


def write_if_changed(path: Path, content: bytes, *, semantic_guehmt: bool = False) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        previous = path.read_bytes()
        same = (
            canonicalize_guehmt(previous) == canonicalize_guehmt(content)
            if semantic_guehmt
            else previous == content
        )
        if same:
            reason = "semantic data unchanged" if semantic_guehmt and previous != content else "byte-identical"
            print(f"Unchanged {path} ({reason})")
            return False
    path.write_bytes(content)
    print(f"Wrote {path} ({len(content):,} bytes)")
    return True


def metadata_record(description: str, path: Path, headers: dict[str, str]) -> dict[str, str]:
    content = path.read_bytes()
    record = {
        "description": description,
        "local_file": str(path),
        "request_url": headers["url"],
        "sha256": sha256_bytes(content),
        "etag": headers["etag"],
        "last_modified": headers["last_modified"],
        "content_length": str(len(content)),
    }
    if headers["source_status"].startswith("stale_"):
        record["source_status"] = headers["source_status"]
    return record


def latest_guehmt_month(content: bytes) -> str:
    rows = csv.reader(io.StringIO(content.decode("utf-8-sig")))
    months = []
    for row in rows:
        if len(row) < 6 or row[1] != "NZ":
            continue
        months.append(datetime.strptime(row[0], "%d/%m/%Y").date().isoformat())
    return max(months, default="")


def write_github_outputs(values: dict[str, bool]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        for name, value in values.items():
            handle.write(f"{name}={'true' if value else 'false'}\n")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    META_PATH.parent.mkdir(parents=True, exist_ok=True)
    previous_meta = load_previous_metadata()

    region_content, region_headers, region_not_modified = fetch(
        SOLAR_REGION_URL,
        previous=previous_dataset(previous_meta, "solar_installations_by_region"),
        existing_path=SOLAR_REGION_PATH,
    )
    validate_csv(region_content, "SolarInstallationsByRegion", "RegionCode")
    region_changed = False if region_not_modified else write_if_changed(SOLAR_REGION_PATH, region_content)

    street_content, street_headers, street_not_modified = fetch(
        SOLAR_STREET_URL,
        previous=previous_dataset(previous_meta, "solar_installations_by_street"),
        existing_path=SOLAR_STREET_PATH,
    )
    validate_csv(street_content, "SolarInstallationsByStreet", "StatisticalArea2Code")
    street_changed = False if street_not_modified else write_if_changed(SOLAR_STREET_PATH, street_content)

    trends_content, trends_headers, _ = fetch(
        DG_TRENDS_URL,
        params=DG_TRENDS_BASE_PARAMS,
        previous=previous_dataset(previous_meta, "installed_distributed_generation_trends_solar_all"),
        existing_path=DG_TRENDS_PATH,
        allow_unavailable=True,
    )
    validate_guehmt(trends_content, "All-solar")
    trends_changed = write_if_changed(DG_TRENDS_PATH, trends_content, semantic_guehmt=True)

    solar_only_params = dict(DG_TRENDS_BASE_PARAMS)
    solar_only_params["FuelType"] = "solar"
    solar_only_content, solar_only_headers, _ = fetch(
        DG_TRENDS_URL,
        params=solar_only_params,
        previous=previous_dataset(previous_meta, "installed_distributed_generation_trends_solar_only"),
        existing_path=DG_SOLAR_ONLY_TRENDS_PATH,
    )
    validate_guehmt(solar_only_content, "Solar-only")
    solar_only_changed = write_if_changed(DG_SOLAR_ONLY_TRENDS_PATH, solar_only_content, semantic_guehmt=True)

    solar_battery_params = dict(DG_TRENDS_BASE_PARAMS)
    solar_battery_params["FuelType"] = "solarplusbattery"
    solar_battery_content, solar_battery_headers, _ = fetch(
        DG_TRENDS_URL,
        params=solar_battery_params,
        previous=previous_dataset(previous_meta, "installed_distributed_generation_trends_solar_with_battery"),
        existing_path=DG_SOLAR_BATTERY_TRENDS_PATH,
    )
    validate_guehmt(solar_battery_content, "Solar-with-battery")
    solar_battery_changed = write_if_changed(
        DG_SOLAR_BATTERY_TRENDS_PATH,
        solar_battery_content,
        semantic_guehmt=True,
    )

    residential_params = dict(DG_TRENDS_BASE_PARAMS)
    residential_params["MarketSegment"] = "Res"
    residential_content, residential_headers, _ = fetch(
        DG_TRENDS_URL,
        params=residential_params,
        previous=previous_dataset(previous_meta, "installed_distributed_generation_trends_solar_residential"),
        existing_path=DG_RESIDENTIAL_TRENDS_PATH,
    )
    validate_guehmt(residential_content, "Residential all-solar")
    if b"Residential" not in residential_content[:2048] and b"Res" not in residential_content[:2048]:
        print("Warning: residential GUEHMT response header did not explicitly echo the market segment")
    residential_changed = write_if_changed(
        DG_RESIDENTIAL_TRENDS_PATH,
        residential_content,
        semantic_guehmt=True,
    )

    metadata = {
        "source": "New Zealand Electricity Authority EMI",
        "datasets": {
            "installed_distributed_generation_trends_solar_all": metadata_record(
                "Installed distributed generation trends (GUEHMT), national solar including solar+battery categories, all ICPs",
                DG_TRENDS_PATH,
                trends_headers,
            ),
            "installed_distributed_generation_trends_solar_only": metadata_record(
                "Installed distributed generation trends (GUEHMT), national Solar (without battery)",
                DG_SOLAR_ONLY_TRENDS_PATH,
                solar_only_headers,
            ),
            "installed_distributed_generation_trends_solar_with_battery": metadata_record(
                "Installed distributed generation trends (GUEHMT), national Solar (with battery), explicit EA fuel type solarplusbattery",
                DG_SOLAR_BATTERY_TRENDS_PATH,
                solar_battery_headers,
            ),
            "installed_distributed_generation_trends_solar_residential": metadata_record(
                "Installed distributed generation trends (GUEHMT), national solar including solar+battery categories, residential ICPs",
                DG_RESIDENTIAL_TRENDS_PATH,
                residential_headers,
            ),
            "solar_installations_by_region": metadata_record(
                "Current solar installation counts/capacity by region and market segment from the Electricity Registry",
                SOLAR_REGION_PATH,
                region_headers,
            ),
            "solar_installations_by_street": metadata_record(
                "Current street-level solar installation counts/capacity and market segment from the Electricity Registry",
                SOLAR_STREET_PATH,
                street_headers,
            ),
        },
    }
    encoded = (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode("utf-8")
    metadata_changed = write_if_changed(META_PATH, encoded)

    # Street/region snapshots can arrive ahead of the national monthly reports.
    # Publish the snapshots independently, but never replace the last chart with a
    # different month's snapshot reconciled to old or mismatched national totals.
    previous_provenance = read_optional_json(OUT_ALL_PROVENANCE)
    _, provenance = plan_national_solar(
        load_trend(DG_TRENDS_PATH), DG_SOLAR_ONLY_TRENDS_PATH, DG_SOLAR_BATTERY_TRENDS_PATH,
        SOLAR_REGION_PATH, metadata, previous_provenance,
    )
    national_month = provenance["latest_month"]
    national_derived = provenance["latest_source"] != "direct_ea_solar_all"
    national_provenance_changed = provenance != previous_provenance and (
        national_derived or bool(previous_provenance)
    )
    if national_derived:
        print(f"::notice:: Using reconciled EA component reports for national Solar (all), {national_month}.")
    battery_month = latest_guehmt_month(solar_battery_content)
    try:
        published_month = json.loads(CHART_STATE_PATH.read_text(encoding="utf-8")).get("source_month")
    except FileNotFoundError:
        published_month = None
    solar_size_inputs_ready = (
        bool(national_month)
        and national_month == battery_month
        and not any(
            headers["source_status"].startswith("stale_")
            for headers in (solar_battery_headers, street_headers)
        )
        and (national_derived or not trends_headers["source_status"].startswith("stale_"))
    )
    solar_size_inputs_changed = solar_size_inputs_ready and (
        trends_changed or national_provenance_changed or national_month != published_month
    )
    solar_size_charts_changed = solar_size_inputs_changed or (
        solar_size_inputs_ready and solar_battery_changed
    )
    if not solar_size_inputs_ready:
        print(f"::warning:: Keeping last solar size-split charts; national months {national_month!r} / {battery_month!r} or street snapshot are not ready.")
    solar_model_inputs_changed = solar_size_inputs_changed
    battery_model_inputs_changed = trends_changed or solar_only_changed or solar_battery_changed or national_provenance_changed
    distributed_generation_changed = (
        trends_changed
        or solar_only_changed
        or solar_battery_changed
        or residential_changed
        or region_changed
        or street_changed
        or national_provenance_changed
    )
    write_github_outputs(
        {
            "solar_model_inputs_changed": solar_model_inputs_changed,
            "battery_model_inputs_changed": battery_model_inputs_changed,
            "distributed_generation_changed": distributed_generation_changed,
            "metadata_changed": metadata_changed,
            "solar_size_inputs_ready": solar_size_inputs_ready,
            "national_all_solar_derived": national_derived,
            "solar_size_charts_changed": solar_size_charts_changed,
        }
    )
    print(
        "Change signals: "
        f"solar_model_inputs_changed={solar_model_inputs_changed}, "
        f"battery_model_inputs_changed={battery_model_inputs_changed}, "
        f"distributed_generation_changed={distributed_generation_changed}, "
        f"metadata_changed={metadata_changed}"
    )
    print("Distributed generation update completed; see warnings for stale sources.")


if __name__ == "__main__":
    main()
