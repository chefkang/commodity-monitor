"""Offline integration checks for an independent, zero-weight public reference."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import commodity_monitor as monitor


QUOTE = {
    "date": "2026-12-01", "price": 20770.0, "price_low": 20750.0,
    "price_high": 20790.0, "change_amount": -90.0, "tax_basis": "含票",
    "source": "大沥铝材网·南海灵通（含票）",
    "source_url": "https://www.lvdingjia.com/price/nanhai1/20261201.htm",
    "observed_at": "2026-12-01T12:00:00+08:00",
}


def price_record(material: dict, day: str = "2026-11-30", price: float = 100.0):
    return monitor.PriceRecord(
        day, material["id"], material["name"], material.get("category", ""),
        price, material.get("unit", "元/吨"), "既有测试来源", material["provider"],
    )


class FoshanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.config = monitor.load_config()
        self.material = next(item for item in self.config["materials"] if item["id"] == "foshan_aluminum")

    def reference(self):
        with patch.object(monitor, "collect_foshan_rows", return_value=[copy.deepcopy(QUOTE)]):
            return monitor.fetch_foshan_aluminum_records(self.config, date(2026, 12, 1), [])

    def test_configuration_keeps_existing_aluminum_and_proxy_sources(self):
        by_id = {item["id"]: item for item in self.config["materials"]}
        self.assertEqual(len(by_id), 37)
        self.assertEqual(by_id["aluminum"]["impact_weight"], 8)
        self.assertEqual(by_id["aluminum"]["provider"], "akshare_basis")
        for material_id in ("battery_aluminum_foil_proxy", "pump_aluminum_proxy"):
            self.assertEqual(by_id[material_id]["source_material_id"], "aluminum")
        self.assertEqual(self.material["impact_weight"], 0)
        self.assertTrue(self.material["reference_only"])
        self.assertFalse(self.material["required_for_publication"])
        bucket = next(item for item in self.config["cost_buckets"] if item["name"] == "充气泵、电机与散热结构")
        aluminum_index = bucket["materials"].index("aluminum")
        self.assertEqual(bucket["materials"][aluminum_index + 1], "foshan_aluminum")

    def test_collector_contract_preserves_true_date_and_all_source_fields(self):
        records = self.reference()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.material_id, "foshan_aluminum")
        self.assertEqual(record.provider, "lvdingjia_nanhai")
        self.assertEqual(record.source_date, QUOTE["date"])
        for key, value in QUOTE.items():
            self.assertEqual(record.to_dict()[key], value)

    def test_old_csv_and_history_survive_new_columns_and_remain_strict_json(self):
        aluminum = next(item for item in self.config["materials"] if item["id"] == "aluminum")
        old = price_record(aluminum, price=22000.0).to_dict()
        # Simulate the pre-extension CSV, including nullable existing strings.
        for key in ("price_low", "price_high", "change_amount", "tax_basis", "source_url", "observed_at"):
            old.pop(key)
        old["notes"] = old["symbol"] = old["source_date"] = None
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "prices.csv"
            pd.DataFrame([old]).to_csv(csv_path, index=False, encoding="utf-8-sig")
            before = pd.read_csv(csv_path, encoding="utf-8-sig")
            with patch.object(monitor, "PRICE_CSV", csv_path):
                merged = monitor.merge_price_records(self.reference())
            self.assertEqual(len(merged), 2)
            self.assertEqual(set(zip(merged["date"], merged["material_id"])), {
                ("2026-11-30", "aluminum"), (QUOTE["date"], "foshan_aluminum")})
            retained = merged[merged["material_id"] == "aluminum"].reset_index(drop=True)
            pd.testing.assert_frame_equal(retained[before.columns], before, check_dtype=False)
            latest, summary = monitor.make_latest(self.config, merged, [])
            history = monitor.make_history(merged, date(2024, 1, 1))
            json.dumps({"latest": latest, "history": history}, allow_nan=False)
            by_id = {item["material_id"]: item for item in latest}
            self.assertIsNone(by_id["aluminum"]["price_low"])
            self.assertEqual(by_id["aluminum"]["tax_basis"], "")
            self.assertEqual(by_id["aluminum"]["source_url"], "")
            self.assertEqual(by_id["aluminum"]["source_date"], "2026-11-30")
            self.assertTrue(by_id["foshan_aluminum"]["reference_only"])
            for collection in (latest, history):
                row = next(item for item in collection if item["material_id"] == "foshan_aluminum")
                for key in ("price_low", "price_high", "change_amount", "tax_basis", "source_url", "observed_at"):
                    self.assertEqual(row[key], QUOTE[key])

    def test_37th_benchmark_does_not_change_weighted_pressure_or_index(self):
        legacy_config = copy.deepcopy(self.config)
        legacy_config["materials"] = [item for item in self.config["materials"] if item["id"] != "foshan_aluminum"]
        old_records = []
        for index, material in enumerate(legacy_config["materials"]):
            old_records.extend([price_record(material, "2026-11-29", 100 + index), price_record(material, "2026-11-30", 101 + index)])
        old_prices = pd.DataFrame(record.to_dict() for record in old_records)
        new_prices = pd.concat([old_prices, pd.DataFrame(record.to_dict() for record in self.reference())], ignore_index=True)
        old_latest, old_summary = monitor.make_latest(legacy_config, old_prices, [])
        latest, summary = monitor.make_latest(self.config, new_prices, [])
        self.assertEqual(old_summary["tracked_count"], 36)
        self.assertEqual(summary["tracked_count"], 37)
        self.assertEqual(old_summary["pressure_index"], summary["pressure_index"])
        old_index = monitor.make_index_history(monitor.make_history(old_prices, date(2024, 1, 1)), old_latest)
        new_index = monitor.make_index_history(monitor.make_history(new_prices, date(2024, 1, 1)), latest)
        self.assertEqual(new_index, old_index)
        self.assertNotIn(QUOTE["date"], [item["date"] for item in new_index])
        ref_latest = [item for item in latest if item["material_id"] == "foshan_aluminum"]
        self.assertEqual(monitor.make_index_history([QUOTE | {"material_id": "foshan_aluminum"}], ref_latest), [])

    def test_existing_derived_records_continue_using_existing_aluminum(self):
        aluminum = next(item for item in self.config["materials"] if item["id"] == "aluminum")
        records = [price_record(aluminum, QUOTE["date"], 22000.0), *self.reference()]
        derived = monitor.build_derived_records(self.config, records)
        aluminum_proxies = [row for row in derived if row.material_id in {"battery_aluminum_foil_proxy", "pump_aluminum_proxy"}]
        self.assertEqual(len(aluminum_proxies), 2)
        self.assertTrue(all(row.price == 22000.0 and row.provider == "derived_from" for row in aluminum_proxies))

    def test_main_reference_warning_is_separate_from_refresh_health(self):
        reference_records = self.reference()
        def fetch(config, today, warnings):
            warnings.append("佛山铝价直连失败，保留已核验公开参考")
            return reference_records
        mocks = {
            "ensure_dirs": Mock(), "acquire_refresh_lock": Mock(return_value=None), "release_refresh_lock": Mock(),
            "load_config": Mock(return_value=self.config),
            "fetch_akshare_records": Mock(return_value=[]), "fetch_sunsirs_vane_records": Mock(return_value=[]),
            "fetch_foshan_aluminum_records": Mock(side_effect=fetch),
            "load_manual_records": Mock(return_value=[]), "build_derived_records": Mock(return_value=[]),
            "merge_price_records": Mock(return_value=pd.DataFrame()), "load_cached_news": Mock(return_value=[]),
            "fetch_news": Mock(return_value=([], [])), "make_latest": Mock(return_value=([], {})),
            "make_history": Mock(return_value=[]), "make_history_coverage": Mock(return_value=[]),
            "make_index_history": Mock(return_value=[]), "make_brief": Mock(return_value={}),
            "write_brief_markdown": Mock(return_value="not-written.md"), "write_dashboard_data": Mock(),
        }
        with patch.dict(monitor.__dict__, mocks), patch("sys.argv", ["commodity_monitor.py"]):
            self.assertEqual(monitor.main(), 0)
        summary = mocks["write_dashboard_data"].call_args.args[2]
        self.assertEqual(summary["reference_warnings"], ["佛山铝价直连失败，保留已核验公开参考"])
        self.assertNotIn("refresh_warnings", summary)

    def test_reference_collection_is_skipped_when_not_configured(self):
        with patch.object(monitor, "collect_foshan_rows") as collect:
            result = monitor.fetch_foshan_aluminum_records({"materials": []}, date(2026, 12, 1), [])
        self.assertEqual(result, [])
        collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
