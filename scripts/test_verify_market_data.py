from __future__ import annotations

import unittest

from verify_market_data import parse_public_payload, verify_payload


def payload(day="2026-11-30", generated="2026-12-01T10:00:00+08:00"):
    return {"generated_at": generated, "latest": [
        {"material_id": "copper", "date": day, "price": 97068.33, "unit": "元/吨", "provider": "sunsirs_vane"},
        {"material_id": "abs", "date": "2026-12-01", "price": 11533.33, "unit": "元/吨", "provider": "sunsirs_vane"},
    ]}


class PublicMarketGateTests(unittest.TestCase):
    def test_new_optional_reference_may_await_first_verified_quote(self):
        result = verify_payload(payload(), payload(), {"copper", "abs"}, optional_ids={"foshan_aluminum"})
        self.assertEqual(result["materials"], 2)
        self.assertEqual(result["optional_missing"], ["foshan_aluminum"])
        self.assertTrue(any("foshan_aluminum" in warning for warning in result["warnings"]))

    def test_new_optional_reference_can_publish_first_verified_quote(self):
        candidate = payload()
        candidate["latest"].append({
            "material_id": "foshan_aluminum", "date": "2026-12-01",
            "price": 20770, "unit": "元/吨", "provider": "public_reference",
        })
        result = verify_payload(candidate, payload(), {"copper", "abs"}, optional_ids={"foshan_aluminum"})
        self.assertEqual(result["materials"], 3)
        self.assertEqual(result["optional_missing"], [])
        self.assertEqual(result["warnings"], [])

    def test_previously_published_optional_reference_cannot_disappear(self):
        previous = payload()
        previous["latest"].append({
            "material_id": "foshan_aluminum", "date": "2026-12-01",
            "price": 20770, "unit": "元/吨", "provider": "public_reference",
        })
        with self.assertRaisesRegex(ValueError, "foshan_aluminum"):
            verify_payload(payload(), previous, {"copper", "abs"}, optional_ids={"foshan_aluminum"})

    def test_previously_published_optional_reference_cannot_roll_back(self):
        previous = payload()
        previous["latest"].append({
            "material_id": "foshan_aluminum", "date": "2026-12-01",
            "price": 20770, "unit": "元/吨", "provider": "public_reference",
        })
        candidate = payload(generated="2026-12-01T10:15:00+08:00")
        candidate["latest"].append({**previous["latest"][-1], "date": "2026-11-30"})
        with self.assertRaisesRegex(ValueError, "foshan_aluminum"):
            verify_payload(candidate, previous, {"copper", "abs"}, optional_ids={"foshan_aluminum"})

    def test_removed_config_cannot_remove_a_previously_published_material(self):
        candidate = payload()
        candidate["latest"].pop()
        with self.assertRaisesRegex(ValueError, "abs"):
            verify_payload(candidate, payload(), {"copper"})

    def test_removed_config_cannot_bypass_date_or_unit_checks(self):
        for key, value in (("date", "2026-11-29"), ("unit", "美元/吨")):
            candidate = payload()
            candidate["latest"][0][key] = value
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, "copper"):
                verify_payload(candidate, payload(), {"abs"})

    def test_optional_reference_still_requires_valid_price_and_true_date(self):
        for key, value in (("price", 0), ("price", float("nan")), ("date", "2026-02-30")):
            candidate = payload()
            candidate["latest"].append({
                "material_id": "foshan_aluminum", "date": "2026-12-01",
                "price": 20770, "unit": "元/吨", "provider": "public_reference", key: value,
            })
            with self.subTest(field=key, value=value), self.assertRaisesRegex(ValueError, "foshan_aluminum"):
                verify_payload(candidate, payload(), {"copper", "abs"}, optional_ids={"foshan_aluminum"})

    def test_later_build_cannot_roll_copper_back(self):
        with self.assertRaisesRegex(ValueError, "copper"):
            verify_payload(payload("2026-11-25", "2026-12-01T10:09:00+08:00"), payload(), {"copper", "abs"})

    def test_actual_dates_advance_despite_earlier_build_time(self):
        result = verify_payload(payload("2026-12-01", "2026-12-01T09:58:00+08:00"), payload(), {"copper", "abs"})
        self.assertEqual(result["advanced"], ["copper"])

    def test_missing_material_blocks_release(self):
        candidate = payload()
        candidate["latest"].pop()
        with self.assertRaisesRegex(ValueError, "abs"):
            verify_payload(candidate, payload(), {"copper", "abs"})

    def test_equal_dates_allow_normal_weekend_and_holiday_snapshots(self):
        self.assertEqual(verify_payload(payload(), payload(), {"copper", "abs"})["regressed"], 0)

    def test_invalid_price_or_unit_or_quote_blocks_release(self):
        for key, value in (("price", float("inf")), ("unit", "美元/吨"), ("provider", "manual")):
            candidate = payload()
            candidate["latest"][0][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                verify_payload(candidate, payload(), {"copper", "abs"})

    def test_public_script_is_parsed_as_json_without_execution(self):
        self.assertEqual(parse_public_payload('window.COMMODITY_MONITOR_DATA = {"latest": []};')["latest"], [])
        with self.assertRaises(ValueError):
            parse_public_payload('window.COMMODITY_MONITOR_DATA = {}; fetch("https://untrusted.invalid");')


if __name__ == "__main__":
    unittest.main()
