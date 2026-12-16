"""Offline calculation checks. Never refresh the production store."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import commodity_monitor as monitor


DAY = date(2026, 12, 16)


def observation(item, age, price, **extra):
    stamp = (DAY - timedelta(days=age)).isoformat()
    row = dict(date=stamp, source_date=stamp, material_id=item, material_name=item,
               provider="sunsirs_vane", price=price, unit="元/吨")
    row.update(extra)
    return row


class AccuracyTest(unittest.TestCase):
    def setUp(self):
        self.cfg = monitor.load_config()
        clock = patch.object(monitor, "now_cn", return_value=datetime(2026, 12, 16, 10, tzinfo=monitor.TIMEZONE))
        clock.start()
        self.addCleanup(clock.stop)

    def latest(self, rows, news=None):
        latest, summary = monitor.make_latest(self.cfg, pd.DataFrame(rows), news or [])
        json.dumps([latest, summary], allow_nan=False)
        return {x["material_id"]: x for x in latest}, summary

    def test_missing_abs_baseline_does_not_use_june_or_return_flat(self):
        rows = [observation("abs", 184, 9300)]
        rows += [observation("abs", i, 11716.67) for i in range(7)]
        a, s = self.latest(rows)
        self.assertIsNone(a["abs"]["change_30d"])
        self.assertIsNone(a["abs"]["change_90d"])
        self.assertIsNone(a["abs"]["base_dates"]["30d"])
        self.assertIsNone(a["abs"]["up_probability"])
        self.assertIsNone(a["abs"]["volatility_30d"])
        self.assertEqual(a["abs"]["risk_level"], "待核")
        self.assertEqual(a["abs"]["trend"], "待核")
        self.assertIsNone(s["pressure_index"])
        self.assertEqual(s["high_risk_count"], 0)
        self.assertTrue(s["quality_warnings"])

    def test_valid_abs_uses_real_observation_and_reports_basis(self):
        rows = [observation("abs", i, 11933.33) for i in range(1, 100)]
        rows += [observation("abs", 0, 11716.67, daily_change_pct=25.99)]
        a, _ = self.latest(rows)
        self.assertEqual(a["abs"]["change_30d"], -1.82)
        self.assertEqual(a["abs"]["change_1d"], -1.82)
        self.assertEqual(a["abs"]["base_dates"]["30d"], "2026-11-16")
        self.assertEqual(a["abs"]["base_prices"]["30d"], 11933.33)
        self.assertEqual(a["abs"]["source_change_pct"], 25.99)
        self.assertEqual(a["abs"]["risk_score"], a["abs"]["up_probability"])
        self.assertLess(a["abs"]["risk_score"], 50)

    def test_weekend_and_tolerance_cutoff(self):
        for age in (30, 33, 34):
            a, _ = self.latest([observation("copper",age,100), observation("copper",0,110)])
            self.assertEqual(a["copper"]["change_30d"], 10 if age <= 33 else None)

    def test_units_nontax_future_and_invalid_prices_not_mixed(self):
        a, _ = self.latest([observation("aluminum",7,100,unit="元/克",tax_basis="含票"),
                            observation("aluminum",30,100,tax_basis="无票"),
                            observation("aluminum",1,-100,tax_basis="含票"),
                            observation("aluminum",0,110,tax_basis="含票"),
                            observation("aluminum",-1,1,tax_basis="含票")])
        self.assertEqual(a["aluminum"]["price"],110)
        for days in [1,7,30]:
            self.assertIsNone(a["aluminum"][f"change_{days}d"])

    def test_volatility_is_calendar_window_and_no_fake_risk(self):
        a, _ = self.latest([observation("abs",i,100) for i in range(100)]
                           + [observation("abs",105,100000)],
                           [{"title":"ABS大涨","signal":4}])
        self.assertEqual(a["abs"]["risk_score"],50)
        self.assertEqual(a["abs"]["volatility_30d"],0)
        self.assertEqual(a["abs"]["volatility_sample_count"],30)
        self.assertEqual(len(a["abs"]["matched_news"]),1)

    def test_stale_series_does_not_become_today_risk(self):
        a, s = self.latest([observation("abs",i,100) for i in range(6,120)]
                           + [observation("abs",5,300)])
        self.assertIsNone(a["abs"]["risk_score"])
        self.assertEqual(s["rising_count"],0)
        self.assertIn("滞后",a["abs"]["risk_note"])

    def test_ascii_abbreviations_and_duplicate_titles(self):
        news = [{"title":t,"signal":1} for t in ("PCB缺货","pcba成本","聚合物PC行情","聚合物PC行情","报价 PC/ABS 上涨")]
        signal, matched = monitor.news_signal_for_material({"keywords":["PC"]},news)
        self.assertEqual(signal,2)
        self.assertEqual(len(matched),2)
        self.assertEqual(monitor.news_signal_for_material({"keywords":["PE"]},[{"title":"copper"}]),(0.0,[]))

    def test_counts_and_rankings_use_only_todays_direct_direction(self):
        rows=[]
        for name,age,new,provider in [("steel_hc",0,102,"sunsirs_vane"),("clip_steel_proxy",0,102,"derived_from"),
                                      ("abs",0,100,"sunsirs_vane"),("tin",0,95,"sunsirs_vane"),
                                      ("copper",1,110,"sunsirs_vane")]:
            rows += [observation(name,age+1,100,provider=provider),observation(name,age,new,provider=provider)]
        a,s=self.latest(rows)
        self.assertEqual((s["rising_count"],s["falling_count"]),(1,1))
        self.assertEqual((s["independent_count"],s["today_independent_count"]),(4,3))
        brief=monitor.make_brief(self.cfg,list(a.values()),s,[])
        self.assertEqual([i["material_id"] for i in brief["top_risers"]],["steel_hc"])
        self.assertEqual([i["material_id"] for i in brief["top_fallers"]],["tin"])
        self.assertLess(s["index_coverage_pct"],100)

    def test_index_excludes_incomplete_days_and_uses_common_start(self):
        latest=[{"material_id":"copper","impact_weight":2},{"material_id":"abs","impact_weight":1},
                {"material_id":"foshan_aluminum","impact_weight":0}]
        rows=[observation("copper",5,30),observation("copper",4,100),observation("abs",4,200),
              observation("copper",3,150),observation("abs",1,200),observation("copper",1,130),
              observation("abs",0,300),observation("foshan_aluminum",0,20000)]
        index=monitor.make_index_history(rows,latest)
        self.assertEqual([i["value"] for i in index],[100,120])
        s={"as_of_date":DAY.isoformat()}
        monitor.attach_index_metadata(s,index)
        self.assertEqual(s["index_as_of_date"],"2026-12-15")
        self.assertEqual(s["index_base_date"],"2026-12-12")
        self.assertTrue(s["quality_warnings"])

    def test_markdown_includes_all_warnings_and_score_units(self):
        a,s=self.latest([observation("abs",i,100) for i in range(1,100)]+[observation("abs",0,150)])
        s.update(refresh_warnings=["读取异常"],reference_warnings=["含票沿用旧记录"],quality_warnings=["待复核"])
        brief=monitor.make_brief(self.cfg,list(a.values()),s,[])
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor,"BRIEFS_DIR",Path(folder)):
            report=monitor.write_brief_markdown(brief).read_text(encoding="utf-8")
        for needle in ["读取异常","含票沿用旧记录","待复核","上涨压力","暂无当日可比下跌行情"]:
            self.assertIn(needle,report)
        self.assertNotIn("涨价概率"+str(a["abs"]["risk_score"])+"%",report)


if __name__ == "__main__":
    unittest.main()
