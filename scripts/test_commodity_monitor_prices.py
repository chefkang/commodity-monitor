"""Synthetic collector regressions; no network, price files, or publication writes."""
from __future__ import annotations

import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

import commodity_monitor as monitor


MATERIALS = {
    "CU": {"id": "copper", "name": "铜", "category": "金属", "unit": "元/吨", "provider": "akshare_basis", "symbol": "CU"},
    "AG": {"id": "silver", "name": "白银", "category": "金属", "unit": "元/千克", "provider": "akshare_basis", "symbol": "AG"},
    "FG": {"id": "glass_proxy", "name": "玻璃/玻纤替代指标", "category": "玻璃", "unit": "元/吨", "provider": "akshare_basis", "symbol": "FG"},
}


def basis_html(day: str = "2026年11月30日", *, copper: str = "97068.33") -> str:
    def row(name: str, spot: str, near: str = "900", dominant: str = "910") -> str:
        return f"<tr><td>{name}</td><td>{spot}</td><td>2612</td><td>{near}</td><td>差</td><td>2701</td><td>{dominant}</td><td>差</td></tr>"
    return (
        f'<div class="title2">https://www.100ppi.com {day} 16:30 来源：生意社</div>'
        '<p>单位:元/吨</p><table id="fdata">'
        '<tr><td rowspan="2">商品</td><td>现货</td><td colspan="3">最近合约</td><td colspan="3">主力合约</td></tr>'
        '<tr><td>价格</td><td>代码</td><td>价格</td><td>现期差1</td><td>代码</td><td>价格</td><td>现期差2</td></tr>'
        + row("铜", copper, "94990", "92620")
        + row("白银", "10457.67", "10509", "10546")
        + row("氢氧化锂", "76000")
        + row("玻璃", "12.25", "878", "888")
        + '</table><p>黄金为元/克，白银为元/千克，玻璃现货为元/平方米，其余元/吨。</p>'
    )


def vane_html(*rows: tuple[str, str, str]) -> str:
    return "<html><table><tr><td>日期</td><td>价格</td><td>日涨跌</td></tr>" + "".join(
        f"<tr><td>{day}</td><td>{price}</td><td>{change}</td></tr>" for day, price, change in rows
    ) + "</table></html>"


def response(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, raise_for_status=Mock())


class BasisParserTests(unittest.TestCase):
    def test_unknown_commodity_does_not_discard_requested_rows(self):
        warnings: list[str] = []
        records = monitor.parse_sunsirs_basis_records(basis_html(), date(2026, 11, 30), MATERIALS, warnings)
        by_id = {record.material_id: record for record in records}
        self.assertEqual(set(by_id), {"copper", "silver", "glass_proxy"})
        self.assertEqual(by_id["copper"].price, 97068.33)
        self.assertEqual(by_id["copper"].near_contract_price, 94990)
        self.assertEqual(by_id["copper"].dominant_contract_price, 92620)
        self.assertAlmostEqual(by_id["copper"].dom_basis_rate, (92620 - 97068.33) / 97068.33)
        self.assertEqual(by_id["silver"].price, 10457.67)
        self.assertEqual(by_id["silver"].unit, "元/千克")
        self.assertEqual(by_id["glass_proxy"].price, 980)
        self.assertEqual(by_id["glass_proxy"].unit, "元/吨")
        self.assertAlmostEqual(by_id["glass_proxy"].dom_basis_rate, (888 - 980) / 980)
        self.assertTrue(all(record.date == "2026-11-30" for record in records))
        self.assertFalse(warnings)

    def test_akshare_filter_isolates_unknown_row_before_library_parser(self):
        table = pd.DataFrame([
            ["铜", 97068.33, 2612, 94990, "", 2701, 92620, ""],
            ["氢氧化锂", 76000, 2706, 72600, "", 2706, 72600, ""],
            ["白银", 10457.67, 2612, 10509, "", 2702, 10546, ""],
            ["玻璃", 12.25, 2612, 878, "", 2701, 888, ""],
        ])
        selected = monitor.filter_requested_basis_table(table, ["CU", "AG", "FG"])
        self.assertEqual(selected[0].tolist(), ["铜", "白银", "玻璃"])
        self.assertEqual(len(table), 4)

    def test_rejects_wrong_date_empty_table_and_unrecognized_columns(self):
        for html in [basis_html("2026年11月27日"), basis_html().replace('id="fdata"', 'id="other"'), basis_html().replace("现货", "期货")]:
            with self.subTest(html=html[:60]), self.assertRaises(ValueError):
                monitor.parse_sunsirs_basis_records(html, date(2026, 11, 30), MATERIALS, [])
        with self.assertRaises(ValueError):
            monitor.filter_requested_basis_table(pd.DataFrame({"spot": [99]}), ["CU"])

    def test_invalid_target_price_warns_without_discarding_other_targets(self):
        warnings: list[str] = []
        records = monitor.parse_sunsirs_basis_records(basis_html(copper="-"), date(2026, 11, 30), MATERIALS, warnings)
        self.assertEqual({record.material_id for record in records}, {"silver", "glass_proxy"})
        self.assertTrue(any("铜" in warning for warning in warnings))

    def test_missing_unit_evidence_never_creates_silver_or_glass_price(self):
        warnings: list[str] = []
        html = basis_html().replace("白银为元/千克", "白银单位未知").replace("玻璃现货为元/平方米", "玻璃单位未知")
        records = monitor.parse_sunsirs_basis_records(html, date(2026, 11, 30), MATERIALS, warnings)
        self.assertEqual([record.material_id for record in records], ["copper"])
        self.assertEqual(len(warnings), 2)

    def test_empty_akshare_uses_verified_recent_direct_table(self):
        config = {"materials": list(MATERIALS.values())}
        with patch.object(monitor, "published_basis_end", return_value=date(2026, 11, 30)), patch.object(monitor, "fetch_akshare_rows", return_value=[]), patch.object(monitor, "get_with_100ppi_check", return_value=basis_html()) as request:
            records = monitor.fetch_akshare_records(config, date(2026, 11, 30), date(2026, 12, 1), [])
        self.assertEqual(len(records), 3)
        self.assertIn("day-2026-11-30.html", request.call_args.args[1])

    def test_unpublished_current_daily_comparison_is_not_requested(self):
        with patch.object(monitor, "now_cn", return_value=datetime(2026, 12, 1, 10, 0, tzinfo=monitor.TIMEZONE)):
            self.assertEqual(monitor.published_basis_end(date(2026, 12, 1)), date(2026, 11, 30))
        with patch.object(monitor, "now_cn", return_value=datetime(2026, 12, 1, 16, 30, tzinfo=monitor.TIMEZONE)):
            self.assertEqual(monitor.published_basis_end(date(2026, 12, 1)), date(2026, 12, 1))


class SunsirsFetchTests(unittest.TestCase):
    def setUp(self):
        self.config = {"materials": [{"id": "copper", "name": "铜", "category": "金属", "provider": "sunsirs_vane", "url": "https://m1.100ppi.com/vane/test", "unit": "元/吨"}]}

    def test_empty_http_200_retries_then_fails(self):
        session = Mock()
        session.get.return_value = response("  ")
        with patch.object(monitor.time, "sleep"), self.assertRaisesRegex(ValueError, "Empty HTTP"):
            monitor.get_with_100ppi_check(session, "https://m1.100ppi.com/test")
        self.assertEqual(session.get.call_count, 2)

    def test_cookie_check_is_retried_and_final_content_checked(self):
        challenge = 'var _0x2 = "opaque-token"; document.cookie="HW_CHECK=";'
        session = Mock()
        session.get.side_effect = [response(challenge), response(vane_html(("11-30", "97068.33", "0.28%")))]
        self.assertIn("97068.33", monitor.get_with_100ppi_check(session, "https://m1.100ppi.com/test"))
        self.assertEqual(session.cookies.set.call_count, 1)
        session = Mock()
        session.get.return_value = response(challenge)
        with patch.object(monitor.time, "sleep"), self.assertRaisesRegex(ValueError, "cookie check"):
            monitor.get_with_100ppi_check(session, "https://m1.100ppi.com/test")
        self.assertEqual(session.get.call_count, 4)

    def test_blank_current_day_with_prior_valid_price_is_normal(self):
        warnings: list[str] = []
        with patch.object(monitor, "get_with_100ppi_check", return_value=vane_html(("12-01", "-", "-%"), ("11-30", "97068.33", "0.28%"))):
            records = monitor.fetch_sunsirs_vane_records(self.config, date(2026, 12, 1), warnings)
        self.assertEqual([(record.date, record.price) for record in records], [("2026-11-30", 97068.33)])
        self.assertFalse(warnings)

    def test_missing_table_and_no_valid_prices_warn_by_material(self):
        for html in ["<html>temporarily unavailable</html>", vane_html(("12-01", "-", "-%"))]:
            warnings: list[str] = []
            with self.subTest(html=html), patch.object(monitor, "get_with_100ppi_check", return_value=html):
                self.assertEqual(monitor.fetch_sunsirs_vane_records(self.config, date(2026, 12, 1), warnings), [])
            self.assertEqual(len(warnings), 1)
            self.assertIn("铜（copper）", warnings[0])

    def test_request_failure_reaches_material_warning(self):
        warnings: list[str] = []
        with patch.object(monitor, "get_with_100ppi_check", side_effect=ValueError("Empty HTTP response body")):
            self.assertEqual(monitor.fetch_sunsirs_vane_records(self.config, date(2026, 12, 1), warnings), [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("沿用已有历史", warnings[0])

    def test_invalid_date_does_not_abort_remaining_valid_rows(self):
        warnings: list[str] = []
        with patch.object(monitor, "get_with_100ppi_check", return_value=vane_html(("12-02", "99999", "1%"), ("02-30", "99999", "1%"), ("11-30", "97068.33", "0.28%"))):
            records = monitor.fetch_sunsirs_vane_records(self.config, date(2026, 12, 1), warnings)
        self.assertEqual([(record.date, record.price) for record in records], [("2026-11-30", 97068.33)])
        self.assertEqual(len(warnings), 2)

    def test_main_writes_collector_warning_into_summary(self):
        record = monitor.PriceRecord("2026-11-30", "copper", "铜", "金属", 97068.33, "元/吨", "测试", "sunsirs_vane")
        def fetch(config, today, warnings):
            warnings.append("铜抓取失败，沿用已有历史")
            return [record]
        mocks = {
            "ensure_dirs": Mock(), "acquire_refresh_lock": Mock(return_value=None), "release_refresh_lock": Mock(),
            "load_config": Mock(return_value={"settings": {"lookback_days": 7}, "materials": []}),
            "fetch_akshare_records": Mock(return_value=[]), "fetch_sunsirs_vane_records": Mock(side_effect=fetch),
            "load_manual_records": Mock(return_value=[]), "build_derived_records": Mock(return_value=[]),
            "merge_price_records": Mock(return_value=pd.DataFrame()), "load_cached_news": Mock(return_value=[]),
            "fetch_news": Mock(return_value=([], [])), "make_latest": Mock(return_value=([], {})),
            "make_history": Mock(return_value=[]), "make_history_coverage": Mock(return_value=[]),
            "make_index_history": Mock(return_value=[]), "make_brief": Mock(return_value={}),
            "write_brief_markdown": Mock(return_value="not-written.md"), "write_dashboard_data": Mock(),
        }
        with patch.dict(monitor.__dict__, mocks), patch("sys.argv", ["commodity_monitor.py"]):
            self.assertEqual(monitor.main(), 0)
        self.assertIn("铜抓取失败，沿用已有历史", mocks["write_dashboard_data"].call_args.args[2]["refresh_warnings"])


if __name__ == "__main__":
    unittest.main()
