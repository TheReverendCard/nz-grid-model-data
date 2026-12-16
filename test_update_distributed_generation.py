import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
import update_distributed_generation as dg
import normalize_distributed_generation as norm


def monthly(month):
    return f"Month end,Region ID,Region name,Capacity,Fuel type,ICP count\n{month},NZ,New Zealand,All combined,Solar,12\n".encode()


def snapshot(key, area):
    return f"{key},MarketSegment,ICPs,GenerationCapacityKilowattsAvg,GenerationCapacityKilowattsSum\n{area},All,12,5,60\n".encode()


class SolarImportTest(unittest.TestCase):
    def setUp(self):
        original = Path.cwd()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, original)
        os.chdir(temp.name)
        dg.CHART_STATE_PATH.parent.mkdir(parents=True)
        dg.CHART_STATE_PATH.write_text('{"source_month":"2026-10-31"}')
        self.outputs = Path("outputs")
        self.old = monthly("31/10/2026")
        self.new = monthly("30/11/2026")
        self.region = snapshot("RegionCode", "NEW-REGION")
        self.street = snapshot("StatisticalArea2Code", "NEW-AREA")
        self.events = []
        self.reply = {}
        self.series = {"solar_all": self.old, "solar": self.old, "solarplusbattery": self.old, "Res": self.old}
        dg.DG_RESIDENTIAL_TRENDS_PATH.parent.mkdir(parents=True)
        for path in (dg.DG_TRENDS_PATH, dg.DG_SOLAR_ONLY_TRENDS_PATH,
                     dg.DG_SOLAR_BATTERY_TRENDS_PATH, dg.DG_RESIDENTIAL_TRENDS_PATH):
            path.write_bytes(self.old)
        dg.META_PATH.write_text(json.dumps({"datasets": {
            "installed_distributed_generation_trends_solar_residential": {
                "sha256": hashlib.sha256(self.old).hexdigest()
            }
        }}))

    def fake_get(self, url, params=None, headers=None, timeout=None):
        key = (params.get("MarketSegment") or params["FuelType"]) if params else url
        self.events.append(key)
        value = self.reply[key].pop(0) if self.reply.get(key) else (
            self.region if url == dg.SOLAR_REGION_URL else
            self.street if url == dg.SOLAR_STREET_URL else self.series[key]
        )
        if isinstance(value, Exception):
            raise value
        r = requests.Response()
        r.url = url
        if url == dg.SOLAR_REGION_URL:
            r.headers["Last-Modified"] = "Tue, 15 Dec 2026 19:07:05 GMT"
        r.status_code = value if isinstance(value, int) else 200
        r._content = b"" if isinstance(value, int) else value
        r._content_consumed = True
        return r

    def run_import(self):
        self.outputs.write_text("")
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.outputs)}), patch.object(
            dg.requests, "get", side_effect=self.fake_get
        ), patch.object(dg.time, "sleep"):
            dg.main()
        return dict(line.split("=", 1) for line in self.outputs.read_text().splitlines())

    def test_new_areas_are_captured_even_if_residential_ends_with_502(self):
        self.reply["Res"] = [requests.Timeout(), requests.Timeout(), 502]
        result = self.run_import()
        self.assertEqual(dg.SOLAR_REGION_PATH.read_bytes(), self.region)
        self.assertEqual(dg.SOLAR_STREET_PATH.read_bytes(), self.street)
        self.assertEqual(dg.DG_RESIDENTIAL_TRENDS_PATH.read_bytes(), self.old)
        self.assertEqual(result["distributed_generation_changed"], "true")
        self.assertEqual(result["solar_size_charts_changed"], "false")
        self.assertIn('"source_status": "stale_http"', dg.META_PATH.read_text())

    def test_delayed_battery_month_triggers_charts_when_it_arrives(self):
        self.series["solar_all"] = self.new
        first = self.run_import()
        self.assertEqual(first["solar_size_inputs_ready"], "false")
        self.assertEqual(first["solar_size_charts_changed"], "false")
        self.series["solarplusbattery"] = self.new
        second = self.run_import()
        self.assertEqual(second["solar_size_inputs_ready"], "true")
        self.assertEqual(second["solar_model_inputs_changed"], "true")
        self.assertEqual(second["solar_size_charts_changed"], "true")

    def test_battery_revision_redraws_without_recategorising_streets(self):
        self.run_import()
        self.series["solarplusbattery"] = self.old.replace(b",12", b",13")
        result = self.run_import()
        self.assertEqual(result["solar_size_charts_changed"], "true")
        self.assertEqual(result["solar_model_inputs_changed"], "false")

    def test_hard_failure_without_verified_cache(self):
        self.reply["Res"] = [502, 502, 502]
        dg.DG_RESIDENTIAL_TRENDS_PATH.write_bytes(b"untrusted")
        with self.assertRaises(requests.HTTPError):
            self.run_import()

    def test_304_is_not_a_stale_source(self):
        self.run_import()
        self.reply[dg.SOLAR_STREET_URL] = [304]
        result = self.run_import()
        self.assertEqual(result["distributed_generation_changed"], "false")
        self.assertEqual(result["solar_size_inputs_ready"], "true")
        self.assertNotIn('"source_status"', dg.META_PATH.read_text())

    def setup_reconciled_inputs(self, region_count=98644, battery_run="20261216132058"):
        def component(label, run, count, uptake, mw, new, new_kw):
            return (
                f"Run at: {run}\nRegion type,New Zealand\nMarket segment,All ICPs\n"
                f"Capacity,All combined\nFuel type,{label}\n"
                "Month end,Region ID,Region name,Capacity,Fuel type,ICP count,ICP uptake rate (%),"
                "Total capacity installed (MW),Avg. capacity installed (kW),ICP count - new installations,"
                "Avg. capacity - new installations (kW)\n"
                f"31/10/2026,NZ,New Zealand,All combined,{label},1,0.1,0.01,10,0,\n"
                f"30/11/2026,NZ,New Zealand,All combined,{label},{count},{uptake},{mw},5,{new},{new_kw}\n"
            ).encode()

        self.series["solar"] = component(
            "Solar (without battery)", "20261216132024", 72827, 3.05985, 1131.846, 825, 43.114
        )
        self.series["solarplusbattery"] = component(
            "Solar (with battery)", battery_run, 25817, 1.08471, 224.314, 839, 11.715
        )
        self.region = (
            "RegionType,RegionCode,Region,MarketSegment,ICPs,GenerationCapacityKilowattsAvg,GenerationCapacityKilowattsSum\n"
            f"NZ,NZ,New Zealand,All,{region_count},13.7,1356160.3\n"
            "REG_COUNCIL,1,Northland,Res,100,5.7,570\n"
        ).encode()

    def test_fallback_publishes_unchanged_inputs_and_reconciles_when_official_returns(self):
        self.setup_reconciled_inputs()
        self.run_import()  # Pretend the raw sources (but not derived data) were already on main.
        self.reply["solar_all"] = [requests.Timeout(), requests.Timeout(), 502]
        result = self.run_import()
        self.assertEqual(result["national_all_solar_derived"], "true")
        self.assertEqual(result["distributed_generation_changed"], "true")
        self.assertEqual(result["solar_model_inputs_changed"], "true")
        self.assertEqual(result["solar_size_charts_changed"], "true")
        self.assertEqual(dg.DG_TRENDS_PATH.read_bytes(), self.old)
        norm.main()
        prov = json.loads(norm.OUT_ALL_PROVENANCE.read_text())
        self.assertEqual(prov["latest_source"], "derived_ea_solar_without_plus_with_battery")
        new = prov["derived_months"]["2026-11-30"]["row"]
        self.assertEqual(new["icp_count"], 98644)
        self.assertEqual(new["installed_capacity_mw"], 1356.16)
        self.assertEqual(new["new_installations"], 1664)
        self.assertIn("2026-10-31,12,", norm.OUT_ALL_TREND.read_text())

        # Same-month source mismatch does not overwrite the documented fallback.
        self.setup_reconciled_inputs(region_count=98645)
        self.run_import()
        norm.main()
        self.assertEqual(json.loads(norm.OUT_ALL_PROVENANCE.read_text())["derived_months"],
                         prov["derived_months"])

        # Once available, the direct row takes precedence and any difference is auditable.
        self.series["solar_all"] = self.new
        result = self.run_import()
        self.assertEqual(result["national_all_solar_derived"], "false")
        norm.main()
        official = json.loads(norm.OUT_ALL_PROVENANCE.read_text())
        self.assertEqual(official["latest_source"], "direct_ea_solar_all")
        self.assertEqual(official["official_reconciliations"]["2026-11-30"]["direct_row"]["icp_count"], 12)

    def test_unavailable_direct_export_can_use_reconciled_components(self):
        self.setup_reconciled_inputs()
        self.run_import()
        self.reply["solar_all"] = [410]
        result = self.run_import()
        self.assertEqual(result["national_all_solar_derived"], "true")
        self.assertIn('"source_status": "stale_unavailable"', dg.META_PATH.read_text())
        self.assertEqual(dg.DG_TRENDS_PATH.read_bytes(), self.old)

    def test_fallback_refuses_mixed_release_or_region_disagreement(self):
        for region_count, run in [(98644, "20261217132058"), (98645, "20261216132058")]:
            with self.subTest(region_count=region_count, battery_run=run):
                self.setup_reconciled_inputs(region_count=region_count, battery_run=run)
                result = self.run_import()
                self.assertEqual(result["national_all_solar_derived"], "false")
                self.assertEqual(result["solar_size_inputs_ready"], "false")


if __name__ == "__main__":
    unittest.main()
