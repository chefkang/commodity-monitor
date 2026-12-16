"""Exercise the actual browser logic and a public build in isolated temporary files."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import test_build_public_site as build_cases
    from test_market_payload_preference import actual_sources, payload, row
except ModuleNotFoundError:
    from scripts import test_build_public_site as build_cases
    from scripts.test_market_payload_preference import actual_sources, payload, row

ROOT = Path(__file__).resolve().parents[1]


def run_js(source, fixtures):
    runner = """
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const sandbox = {input:input.fixtures, PUBLIC_LAG_TOLERANCE_MS:180000, publicLagToleranceMs:180000};
const answer = require("node:vm").runInNewContext(input.source, sandbox);
process.stdout.write(JSON.stringify(answer));
"""
    result = subprocess.run([shutil.which("node"), "-e", runner],
                            input=json.dumps({"source": source, "fixtures": fixtures}),
                            capture_output=True, encoding="utf-8", check=True, timeout=15)
    return json.loads(result.stdout)


@unittest.skipUnless(shutil.which("node"), "Node is required for browser functions")
class AccuracyDisplay(unittest.TestCase):
    def test_each_loader_blocks_partial_history_and_downgrade(self):
        rows = [row("cu", "2026-12-01"), row("al", "2026-12-01")]
        history = [row("cu", "2026-11-25"), row("al", "2026-11-25"), *rows]
        base = dict(payload("10:00:00", rows), history=history, quality_version=2)
        newer = dict(payload("15:00:00", rows), history=history, quality_version=2)
        cases = [
            [base, dict(newer, history=rows), False],
            [base, dict(newer, history=[row("al", "2026-11-26"), *history[1:]]), False],
            [base, dict(newer, history=[dict(history[0], price=0), *history[1:]]), False],
            [base, dict(newer, history=rows, summary={"history_start_date": "2026-12-01"}), False],
            [base, dict(newer, quality_version=1), False],
            [base, newer, True],
            [dict(base, history=[row("cu", "2025-01-01"), *history]), newer, True],
        ]
        for path, code, function in actual_sources():
            with self.subTest(source=path):
                answers = run_js(code + f"\ninput.map(([a,b])=>{function}(a,b))", cases)
                self.assertEqual(answers, [case[2] for case in cases])

    def test_score_null_and_trade_dates_are_consistent_on_both_pages(self):
        snapshot = {
            "summary": {"as_of_date": "2026-12-01", "index_coverage_pct": 46.74},
            "index_history": [{"date": "2026-11-30", "value": 93.1}],
            "latest": [
                dict(row("cu", "2026-12-01"), risk_score=71, change_1d=3, risk_level="高"),
                dict(row("foil", "2026-12-01"), provider="derived_from", risk_score=71, change_1d=3, risk_level="高"),
                dict(row("al", "2026-11-30"), up_probability=71, risk_score=None, change_1d=4,
                     risk_note="缺90日基期", base_dates={"7d": "2026-11-23"}, base_prices={"7d": 102}),
                dict(row("abs", "2026-12-01"), change_1d=-1, risk_level="待核"),
                dict(row("proxy", "2026-12-01"), change_1d=2, source_material_id="cu"),
                dict(row("stale", "2026-12-01"), change_1d=2, source_date="2026-11-30"),
            ],
        }
        for file in ("app.js", "report.js"):
            text = (ROOT / "dashboard" / file).read_text(encoding="utf-8")
            self.assertIn("const baselinePayload = data;", text)
            src = text[text.index("  function independent("):text.index("  function riskClass(")]
            for fn in ("finite", "escapeHtml"):
                src += re.search(r"  function " + fn + r"\(.*?\n  \}", text, re.S).group() + "\n"
            src += """
const data = input;
({moves:data.latest.map(dayMove), labels:data.latest.map(scoreLabel), highs:data.latest.filter(highRisk).length,
  basis:relativeBasis(data.latest[2]), coverage:coverageLine(), index:indexCoverageText()})
"""
            with self.subTest(source=file):
                result = run_js(src, snapshot)
                self.assertEqual(result["moves"], [3, 0, 0, -1, 0, 0])
                self.assertEqual(result["labels"], ["71 分", "71 分", "待核", "待核", "待核", "待核"])
                self.assertEqual(result["highs"], 1)
                self.assertIn("缺90日基期", result["basis"])
                self.assertIn("2026-11-23", result["basis"])
                self.assertIn("2/4", result["coverage"])
                self.assertIn("2026-11-30", result["index"])
                self.assertIn("46.7%", result["index"])


class PublicOutput(unittest.TestCase):
    def setUp(self):
        self.case = build_cases.PublicSiteBuildTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def test_private_nested_values_and_arbitrary_code_fail_before_writes(self):
        case = self.case
        case.build()
        snapshot = case.public_snapshot()
        for value in (
            '{"latest": [], "history": [{"provider": "manual"}]};',
            '{"latest": [], "brief": {"supplier_name": "private"}};',
            '{"latest": []}; alert("not data");',
            '{"latest": [{"provider":"sunsirs_vane"}]};',
        ):
            with self.subTest(value=value):
                (case.dashboard / "data.js").write_text("window.COMMODITY_MONITOR_DATA = " + value, encoding="utf8")
                with self.assertRaises(ValueError):
                    case.build()
                self.assertEqual(case.public_snapshot(), snapshot)

    def test_private_body_cannot_hide_under_public_date_name(self):
        case = self.case
        name = "2026-11-20.md"
        case.build()
        private = "# 大宗商品价格监测简报 2026-11-20\n\n" + build_cases.CANARY
        (case.briefs / name).write_text(private, encoding="utf8")
        case.build()
        self.assertFalse((case.public / "briefs" / name).exists())
        self.assertEqual((case.briefs / name).read_text(encoding="utf8"), private)


if __name__ == "__main__":
    unittest.main()
