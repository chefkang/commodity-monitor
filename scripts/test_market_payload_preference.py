"""Regression: a later build timestamp must never roll market dates backwards."""
from __future__ import annotations
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


def actual_sources():
    for name in ("dashboard/index.html", "dashboard/report.html", "dashboard/app.js", "dashboard/report.js"):
        text = (ROOT / name).read_text(encoding="utf-8")
        name_fn = "shouldPromoteCandidatePayload" if name.endswith(".js") else "shouldPreferCandidate"
        match = re.search(r"function parseGeneratedAtMs\([\s\S]*?(?=\n\s*(?:function ensurePreferredDataSource|const beijingFormatter))", text)
        if not match:
            raise AssertionError("Missing payload preference functions: " + name)
        yield name, match.group(), name_fn
    spec = importlib.util.spec_from_file_location("builder_preference_test", ROOT / "scripts/build_public_site.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    text = builder.runtime_loader("app.js", "synthetic")
    match = re.search(r"function parseGeneratedAtMs\([\s\S]*?(?=\n\s*function ensurePreferredDataSource)", text)
    if not match:
        raise AssertionError("Missing built loader preference functions")
    yield "public runtime loader", match.group(), "shouldPreferCandidate"


def row(material, day, price=100):
    return {"material_id": material, "date": day, "price": price, "provider": "sunsirs_vane"}


def payload(time, rows):
    return {"generated_at": "2026-12-01T" + time + "+08:00", "latest": rows}


@unittest.skipUnless(shutil.which("node"), "Node required for actual frontend functions")
class PayloadPreferenceTests(unittest.TestCase):
    def test_actual_loaders_and_background_checks_share_the_regression_guard(self):
        local = payload("10:04:00", [row("copper", "2026-11-30"), row("abs", "2026-12-01")])
        cases = [
            ("later generation, older prices", local, payload("10:09:00", [row("copper", "2026-11-25"), row("abs", "2026-11-25")]), False),
            ("same latest headline conceals copper rollback", local, payload("10:10:00", [row("copper", "2026-11-25"), row("abs", "2026-12-01")]), False),
            ("one newer cannot hide another rollback", local, payload("10:10:00", [row("copper", "2026-12-01"), row("abs", "2026-11-30")]), False),
            ("missing material cannot replace coverage", local, payload("10:10:00", [row("abs", "2026-12-01")]), False),
            ("invalid date cannot replace valid price", local, payload("10:10:00", [row("copper", "2026-11-31"), row("abs", "2026-12-01")]), False),
            ("invalid price cannot replace valid price", local, payload("10:10:00", [row("copper", "2026-12-01", "NaN"), row("abs", "2026-12-01")]), False),
            ("actual price dates advance despite older generation", local, payload("09:58:00", [row("copper", "2026-12-01"), row("abs", "2026-12-01")]), True),
            ("same dates allow later same-day corrections", local, payload("10:10:00", [row("copper", "2026-11-30", 102), row("abs", "2026-12-01")]), True),
            ("identical snapshot does not reload", local, local, False),
            ("empty payload cannot replace valid coverage", local, payload("10:10:00", []), False),
            ("valid dates recover empty payload", payload("10:10:00", []), local, True),
        ]
        # An ordinary weekend carries the same actual trading dates; it is not a rollback.
        weekend_base = {"generated_at": "2026-11-29T10:00:00+08:00", "latest": [row("copper", "2026-11-27")]}
        weekend_new = {"generated_at": "2026-11-29T15:00:00+08:00", "latest": [row("copper", "2026-11-27")]}
        cases.append(("weekend, equal trading dates", weekend_base, weekend_new, True))
        runner = """const fs=require('node:fs'),vm=require('node:vm'); const input=JSON.parse(fs.readFileSync(0,'utf8')); const sandbox={publicLagToleranceMs:180000,PUBLIC_LAG_TOLERANCE_MS:180000}; vm.createContext(sandbox); vm.runInContext(input.source,sandbox); const out=input.cases.map(c=>sandbox[input.name](c[1],c[2])); process.stdout.write(JSON.stringify(out));"""
        for source_name, source, function_name in actual_sources():
            result = subprocess.run([shutil.which("node"), "-e", runner], input=json.dumps({"source": source, "name": function_name, "cases": cases}), capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, source_name + ": " + result.stderr)
            actual = json.loads(result.stdout)
            for case, value in zip(cases, actual, strict=True):
                with self.subTest(source=source_name, scenario=case[0]):
                    self.assertEqual(value, case[3])


if __name__ == "__main__":
    unittest.main()
