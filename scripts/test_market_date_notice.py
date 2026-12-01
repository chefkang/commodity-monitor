"""Exercise the actual dashboard date notices with synthetic market snapshots."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
FRONTENDS = ("dashboard/app.js", "dashboard/report.js")
FUNCTIONS = (
    "beijingParts",
    "completedMarketWeekdays",
    "staleMarketDateNotice",
    "freshnessNotice",
)

RUNNER = r"""
const fs = require('node:fs'), vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
let clock;
class TestDate extends Date {
  constructor(...args) { super(...(args.length ? args : [clock])); }
  static now() { return Date.parse(clock); }
}
const sandbox = {
  Date: TestDate,
  data: {},
  beijingFormatter: new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
  })
};
vm.createContext(sandbox);
vm.runInContext(input.source, sandbox);
const result = input.cases.map(item => {
  clock = item.now;
  sandbox.data = item.payload;
  const before = JSON.stringify(item.payload);
  const notice = item.full ? sandbox.freshnessNotice()
    : sandbox.staleMarketDateNotice(new TestDate());
  return { notice, unchanged: before === JSON.stringify(item.payload) };
});
process.stdout.write(JSON.stringify(result));
"""


def snapshot(days, generated="2026-12-01T10:09:00+08:00", declared="2026-12-01"):
    return {
        "generated_at": generated,
        "latest_trade_date": declared,
        "latest": [
            {"material_id": f"synthetic-{index}", "date": day, "price": 100}
            for index, day in enumerate(days)
        ],
    }


def actual_notice_source(path):
    text = path.read_text(encoding="utf-8")
    declarations = []
    for name in FUNCTIONS:
        match = re.search(
            rf"^  function {name}\([\s\S]*?(?=^  (?:function |const |let )|\Z)",
            text,
            re.MULTILINE,
        )
        if not match:
            raise AssertionError(f"Missing actual function {name} in {path}")
        declarations.append(match.group())
    return "\n".join(declarations)


@unittest.skipUnless(shutil.which("node"), "Node required for actual frontend date notices")
class MarketDateNoticeTests(unittest.TestCase):
    def run_cases(self, cases):
        for relative in FRONTENDS:
            result = subprocess.run(
                [shutil.which("node"), "-e", RUNNER],
                input=json.dumps({"source": actual_notice_source(ROOT / relative), "cases": cases}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 0, relative + ": " + result.stderr)
            actual = json.loads(result.stdout)
            self.assertEqual(len(actual), len(cases))
            for case, output in zip(cases, actual, strict=True):
                with self.subTest(frontend=relative, scenario=case["name"]):
                    self.assertTrue(output["unchanged"], "Date inspection must not rewrite market data")
                    notice = output["notice"]
                    if not case["warning"]:
                        self.assertIsNone(notice)
                        continue
                    self.assertEqual(notice["level"], "warning")
                    self.assertEqual(notice["mode"], "market-dates-stale")
                    self.assertIn("需检查采集", notice["title"])
                    message = " ".join(notice["lines"])
                    self.assertIn(case["latest"], message)
                    self.assertIn(case.get("count", "3 个完整工作日"), message)
                    self.assertNotIn("上游源尚未", message)

    def test_old_market_dates_override_recent_build_and_time_slot_grace(self):
        cases = []
        for label, now, generated in (
            ("before first slot", "2026-12-01T09:40:00+08:00", "2026-12-01T09:35:00+08:00"),
            ("morning 10:20 grace", "2026-12-01T10:05:00+08:00", "2026-11-30T15:30:00+08:00"),
            ("freshly generated stale result", "2026-12-01T11:00:00+08:00", "2026-12-01T10:09:00+08:00"),
            ("afternoon 15:20 grace", "2026-12-01T15:05:00+08:00", "2026-12-01T10:09:00+08:00"),
        ):
            cases.append({
                "name": label, "now": now, "payload": snapshot(["2026-11-25", "2026-06-14"], generated),
                "full": True, "warning": True, "latest": "2026-11-25",
            })
        self.run_cases(cases)

    def test_current_quotes_and_normal_weekends_do_not_mean_overall_failure(self):
        cases = [
            ("today", "2026-12-01T11:00:00+08:00", ["2026-12-01"]),
            ("previous weekday", "2026-12-01T11:00:00+08:00", ["2026-11-30"]),
            ("Saturday carries Friday", "2026-11-28T11:00:00+08:00", ["2026-11-27"]),
            ("Sunday carries Friday", "2026-11-29T11:00:00+08:00", ["2026-11-27"]),
            ("Monday carries Friday", "2026-11-30T09:00:00+08:00", ["2026-11-27"]),
            ("two complete weekdays still within threshold", "2026-12-01T11:00:00+08:00", ["2026-11-26"]),
            ("one ancient item cannot condemn fresh peers", "2026-12-01T11:00:00+08:00", ["2026-06-14", "2026-12-01"]),
            ("stale majority is not total failure if one real quote is fresh", "2026-12-01T11:00:00+08:00", ["2026-11-25"] * 35 + ["2026-12-01"]),
        ]
        self.run_cases([
            {"name": name, "now": now, "payload": snapshot(days), "warning": False}
            for name, now, days in cases
        ])

    def test_beijing_boundary_and_bad_dates_cannot_hide_stale_real_quotes(self):
        cases = [
            ("Beijing Tuesday while UTC is Monday", "2026-11-30T16:05:00Z", ["2026-11-25"]),
            ("impossible date ignored", "2026-12-01T11:00:00+08:00", ["2026-11-25", "2026-11-31"]),
            ("future date ignored", "2026-12-01T11:00:00+08:00", ["2026-11-25", "2026-12-03"]),
            ("three complete weekdays reached", "2026-12-02T11:00:00+08:00", ["2026-11-26"]),
        ]
        self.run_cases([
            {"name": name, "now": now, "payload": snapshot(days), "warning": True, "latest": days[0]}
            for name, now, days in cases
        ])

    def test_elapsed_full_weeks_are_counted_without_weekend_inflation(self):
        self.run_cases([{
            "name": "Friday to next following Tuesday", "now": "2026-12-01T11:00:00+08:00",
            "payload": snapshot(["2026-11-20"]), "warning": True,
            "latest": "2026-11-20", "count": "6 个完整工作日",
        }])

    def test_missing_or_unverifiable_dates_do_not_invent_a_latest_day(self):
        self.run_cases([
            {"name": name, "now": "2026-12-01T11:00:00+08:00", "payload": payload, "warning": False}
            for name, payload in (
                ("empty market list", snapshot([])),
                ("only malformed dates", snapshot(["", "unknown", "2026-02-30"])),
                ("missing market list", {"generated_at": "2026-12-01T10:09:00+08:00", "latest": None}),
            )
        ])


if __name__ == "__main__":
    unittest.main()
