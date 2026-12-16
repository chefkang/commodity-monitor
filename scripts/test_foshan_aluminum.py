"""All network calls are mocked and all writes stay in temporary directories."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import foshan_aluminum as foshan


TODAY = date(2026, 12, 1)
OBSERVED = "2026-12-01T12:00:00+08:00"
CLOCK = datetime.fromisoformat(OBSERVED)


def quote(day="2026-12-01", price=23230, low=23180, high=23280, change=-40, url=foshan.HOME_URL):
    return {"date": day, "price": price, "price_low": low, "price_high": high,
            "change_amount": change, "tax_basis": "含票", "source": foshan.SOURCE_NAME,
            "source_url": url, "observed_at": OBSERVED}


def html(*, day="20261201", price="23230", low="23180", high="23280", change="40", direction="arrow-down", include_no_tax=True):
    excluded = '<tr><td><a href="/price/nanhai2/">南海无票</a></td><td>40</td><td>￥20580</td><td>￥20530 ~ 20630</td><td><a href="/price/nanhai2/20261201.htm">12月1日</a></td></tr>' if include_no_tax else ""
    return (
        '<html><table><tr><th>推荐</th><th>涨跌</th><th>平均价</th><th>区间价</th><th>日期</th></tr>'
        f'<tr><td><a href="/price/nanhai1/">南海铝锭</a></td><td><i class="{direction}"></i>{change}</td>'
        f'<td>￥{price}</td><td>￥{low} ~ {high}</td><td><a href="/price/nanhai1/{day}.htm">12月1日</a></td></tr>'
        + excluded + '</table></html>'
    )


def write_fixture(path: Path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=foshan.FIELDS)
        writer.writeheader()
        writer.writerows(rows)


class ValidationTests(unittest.TestCase):
    def test_mobile_and_desktop_range_separators(self):
        row = html().replace('<td>￥23180 ~ 23280', '<td data-min="23180" data-max="23280">￥23180'
                             '<span class="popular-range-spaced"> ~ </span>'
                             '<span class="popular-range-tight">~</span>23280')
        self.assertEqual(foshan.parse_foshan_html(row,TODAY,OBSERVED)[0]["price"],23230)
        for bad in [row.replace('data-min="23180"','data-min="20530"'),
                    row.replace("popular-range-tight", "unknown")]:
            with self.assertRaises(ValueError):
                foshan.parse_foshan_html(bad,TODAY,OBSERVED)

    def test_strict_record_normalizes_public_fields(self):
        row = foshan.validate_quote(quote(), TODAY)
        self.assertEqual(row["change_amount"], -40)
        self.assertEqual(row["tax_basis"], "含票")
        self.assertEqual(set(row), set(foshan.FIELDS))

    def test_unknown_change_remains_none_and_round_trips(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            with patch.object(foshan, "now_cn", return_value=CLOCK):
                foshan.record_reference(quote(change=None), path, today=TODAY)
            self.assertIsNone(foshan.read_cache_rows(path, TODAY, strict=True)[0]["change_amount"])

    def test_rejects_future_invalid_range_nonfinite_or_wrong_tax(self):
        cases = [
            {"date": "2026-12-02"}, {"price_low": 23300}, {"price_high": 23100},
            {"price": 23231}, {"price": "NaN"}, {"price": "Infinity"},
            {"change_amount": "-Infinity"}, {"change_amount": "1e9999"}, {"tax_basis": "无票"},
            {"observed_at": "2026-12-01T12:00:00"}, {"observed_at": "2026-11-30T12:00:00+08:00"},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                foshan.validate_quote({**quote(), **change}, TODAY)

    def test_url_allowlist_rejects_other_product_or_dates(self):
        accepted = [foshan.HOME_URL, "https://www.lvdingjia.com/price/nanhai1/", "https://www.lvdingjia.com/price/nanhai1/20261201.htm", f"https://global.lvdingjia.com/search/?id={foshan.PRODUCT_ID}&long=30"]
        for url in accepted:
            self.assertEqual(foshan.validate_source_url(url, TODAY), url)
        rejected = [
            "http://www.lvdingjia.com/", "https://www.lvdingjia.com.evil.example/",
            "https://evil.example/price/nanhai1/", "https://www.lvdingjia.com/price/nanhai2/",
            "https://www.lvdingjia.com/price/nanhai1/20261120.htm",
            "https://global.lvdingjia.com/search/?id=01ecbbfc-d200-73fe-debc-7625bd106880&long=30",
            f"https://global.lvdingjia.com/search/?id={foshan.PRODUCT_ID}&id=other",
        ]
        for url in rejected:
            with self.subTest(url=url), self.assertRaises(ValueError):
                foshan.validate_source_url(url, TODAY)

    def test_relative_path_uses_script_root(self):
        self.assertEqual(foshan.resolve_cache_path("data/test.csv"), (foshan.ROOT / "data/test.csv").resolve())


class HtmlTests(unittest.TestCase):
    def test_exact_tax_included_row_and_same_row_full_date(self):
        rows = foshan.parse_foshan_html(html(), TODAY, OBSERVED)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["date"], rows[0]["price"], rows[0]["price_low"], rows[0]["price_high"], rows[0]["change_amount"]), ("2026-12-01", 23230, 23180, 23280, -40))
        self.assertEqual(rows[0]["source_url"], "https://www.lvdingjia.com/price/nanhai1/20261201.htm")

    def test_color_alone_does_not_invent_direction(self):
        row = foshan.parse_foshan_html(html(direction="red"), TODAY, OBSERVED)[0]
        self.assertIsNone(row["change_amount"])
        self.assertEqual(row["_change_magnitude"], 40)

    def test_signed_and_explicit_text_changes(self):
        for change, expected in [("-40", -40), ("+40", 40), ("下跌40", -40), ("上涨40", 40), ("持平", 0)]:
            with self.subTest(change=change):
                row = foshan.parse_foshan_html(html(change=change, direction=""), TODAY, OBSERVED)[0]
                self.assertEqual(row["change_amount"], expected)

    def test_missing_date_wrong_header_future_and_conflicting_duplicates_reject(self):
        candidates = [
            html().replace("/price/nanhai1/20261201.htm", "/price/nanhai1/"),
            html().replace("平均价", "期货价"), html(day="20261202"),
            html().replace("</html>", "") + html(price="23240", low="23190", high="23290").replace("<html>", ""),
            html().replace("南海铝锭", "南海无票"),
        ]
        for value in candidates:
            with self.subTest(value=value[:80]), self.assertRaises(ValueError):
                foshan.parse_foshan_html(value, TODAY, OBSERVED)

    def test_repeated_identical_tables_deduplicate(self):
        duplicate = html().replace("</html>", "") + html().replace("<html>", "")
        self.assertEqual(len(foshan.parse_foshan_html(duplicate, TODAY, OBSERVED)), 1)

    def test_date_first_header_layout(self):
        value = '<table><tr><th>日期</th><th>行情</th><th>涨跌</th><th>平均价</th><th>区间价</th></tr><tr><td><a href="/price/nanhai1/20261201.htm">12-1</a></td><td><a href="/price/nanhai1/">南海铝锭</a></td><td>-40</td><td>￥23230</td><td>￥23180~23280</td></tr></table>'
        self.assertEqual(foshan.parse_foshan_html(value, TODAY, OBSERVED)[0]["price"], 23230)


class CacheAndCollectionTests(unittest.TestCase):
    def test_upsert_preserves_history_backup_and_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            with patch.object(foshan, "now_cn", return_value=CLOCK):
                foshan.record_reference(quote(day="2026-11-30", price=23270, low=23220, high=23320), path, today=TODAY)
                initial = path.read_bytes()
                foshan.record_reference(quote(), path, today=TODAY)
                foshan.record_reference(quote(change=-40), path, today=TODAY)
            rows = foshan.read_cache_rows(path, TODAY, strict=True)
            self.assertEqual([row["date"] for row in rows], ["2026-11-30", "2026-12-01"])
            backups = sorted((path.parent / "backups").glob("*.csv"))
            self.assertEqual(len(backups), 2)
            self.assertIn(initial, [item.read_bytes() for item in backups])
            events = [json.loads(line) for line in path.with_suffix(".audit.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([event["action"] for event in events], ["insert", "insert", "update"])

    def test_bad_existing_csv_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            path.write_text("bad,columns\n1,2\n", encoding="utf-8")
            initial = path.read_bytes()
            with self.assertRaises(ValueError):
                foshan.record_reference(quote(), path, today=TODAY)
            self.assertEqual(path.read_bytes(), initial)

    def test_tls_failure_reuses_cache_without_changing_date_or_observed_at(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            cached = quote(day="2026-11-30", price=23270, low=23220, high=23320)
            write_fixture(path, [cached])
            before = path.read_bytes()
            warnings = []
            with patch.object(foshan, "fetch_public_html", side_effect=requests.exceptions.SSLError("TLS EOF")):
                rows = foshan.collect_foshan_rows(path, TODAY, warnings)
            self.assertEqual(rows[0]["date"], "2026-11-30")
            self.assertEqual(rows[0]["observed_at"], OBSERVED)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("不代表本站直连刷新成功" in warning for warning in warnings))

    def test_no_cache_and_failure_never_fabricates_quote(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "absent.csv"
            warnings = []
            with patch.object(foshan, "fetch_public_html", side_effect=requests.ConnectionError("offline")):
                self.assertEqual(foshan.collect_foshan_rows(path, TODAY, warnings), [])
            self.assertFalse(path.exists())
            self.assertTrue(warnings)

    def test_unsigned_live_change_matches_verified_previous_quote(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            write_fixture(path, [quote(day="2026-11-30", price=23270, low=23220, high=23320, change=None)])
            with patch.object(foshan, "fetch_public_html", return_value=html(direction="")), patch.object(foshan, "now_cn", return_value=CLOCK):
                rows = foshan.collect_foshan_rows(path, TODAY, [])
            self.assertEqual(rows[-1]["change_amount"], -40)
            self.assertEqual(len(foshan.read_cache_rows(path, TODAY)), 1)

    def test_unverified_unsigned_live_change_reuses_cache_and_warns(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            write_fixture(path, [quote(day="2026-11-30", price=23470, low=23420, high=23520)])
            warnings = []
            with patch.object(foshan, "fetch_public_html", return_value=html(direction="")), patch.object(foshan, "now_cn", return_value=CLOCK):
                rows = foshan.collect_foshan_rows(path, TODAY, warnings)
            self.assertEqual([row["date"] for row in rows], ["2026-11-30"])
            self.assertTrue(warnings)

    def test_same_day_conflict_does_not_replace_verified_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            write_fixture(path, [quote()])
            warnings = []
            with patch.object(foshan, "fetch_public_html", return_value=html(price="23240", low="23190", high="23290")), patch.object(foshan, "now_cn", return_value=CLOCK):
                rows = foshan.collect_foshan_rows(path, TODAY, warnings)
            self.assertEqual(rows[0]["price"], 23230)
            self.assertTrue(any("内容核验未通过" in warning for warning in warnings))


class NetworkAndCliTests(unittest.TestCase):
    def test_two_attempts_at_twenty_seconds_no_real_network(self):
        session = Mock()
        session.get.side_effect = requests.exceptions.SSLError("EOF")
        factory = Mock()
        factory.return_value.__enter__ = Mock(return_value=session)
        factory.return_value.__exit__ = Mock(return_value=False)
        with patch.object(foshan.requests, "Session", factory), patch.object(foshan.time, "sleep"), self.assertRaises(requests.exceptions.SSLError):
            foshan.fetch_public_html()
        self.assertEqual(session.get.call_count, 2)
        self.assertTrue(all(call.kwargs["timeout"] == 20 for call in session.get.call_args_list))

    def test_forbidden_stops_without_bypassing_or_retrying(self):
        session = Mock()
        response = requests.Response()
        response.status_code = 403
        response.url = foshan.HOME_URL
        session.get.return_value = response
        factory = Mock()
        factory.return_value.__enter__ = Mock(return_value=session)
        factory.return_value.__exit__ = Mock(return_value=False)
        with patch.object(foshan.requests, "Session", factory), patch.object(foshan.time, "sleep"), self.assertRaises(requests.HTTPError):
            foshan.fetch_public_html()
        self.assertEqual(session.get.call_count, 1)

    def test_cli_optional_change_and_rejected_future_date(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.csv"
            args = ["--record", "--date", "2026-12-01", "--price", "23230", "--low", "23180", "--high", "23280", "--source-url", foshan.HOME_URL, "--observed-at", OBSERVED, "--cache-path", str(path)]
            with patch.object(foshan, "now_cn", return_value=CLOCK), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(foshan.main(args), 0)
            self.assertIsNone(foshan.read_cache_rows(path, TODAY)[0]["change_amount"])
            before = path.read_bytes()
            args[args.index("2026-12-01")] = "2026-12-02"
            with patch.object(foshan, "now_cn", return_value=CLOCK), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(foshan.main(args), 2)
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
