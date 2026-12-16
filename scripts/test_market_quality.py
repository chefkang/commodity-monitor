"""Public ledger tests. Synthetic data only."""
from datetime import date
import unittest
import market_quality as q

DAY=date(2026,12,16)
CONFIG={"materials":[{"id":"x","name":"测试","category":"金属","provider":"akshare_basis","sunsirs_url":"https://example.org"},
                     {"id":"copy","name":"测试代理","category":"金属","provider":"derived_from","source_material_id":"x"}]}
ROW=dict(date="2026-12-16",material_id="x",unit="元/吨",provider="akshare_basis",price=100)

class QualityTests(unittest.TestCase):
    def test_source_priority_and_input_boundary(self):
        bad=[dict(ROW,price=p) for p in (0,-1,"NaN","Infinity")]
        bad.extend([dict(ROW,provider="manual"),dict(ROW,source_date="2026-12-15"),
                    dict(ROW,date="2026-12-17"),dict(ROW,unit="元/克"),
                    dict(ROW,provider="derived_from",material_id="copy")])
        approved=dict(ROW,provider="sunsirs_vane",price=101)
        for rows in ([ROW,approved]+bad,bad+[approved,ROW]):
            result,failures=q.resolve(CONFIG,[rows],DAY)
            self.assertEqual([r["price"] for r in result],[101])
            self.assertEqual(sum(failures.values()),8)

    def test_history_shrink_and_ordinary_roll(self):
        old={"quality_version":2,"history":[dict(ROW,date="2026-06-18"),ROW]}
        new={"quality_version":2,"history":[ROW],"generated_at":str(DAY)}
        self.assertFalse(q.lost_history(old,new))
        self.assertTrue(q.lost_history(old,dict(new,quality_version=1)))
        self.assertTrue(q.lost_history(old,dict(new,history=[],summary={"history_start_date":"2027-01-01"})))

    def test_private_markers(self):
        for obj in ({"supplier_name":"fake"},{"provider":"manual"},{"description":"data/internal/quotes"}):
            with self.assertRaises(ValueError):q.assert_public_payload({"news":[obj]})

    def test_wrong_base_proxy_drift_or_digest(self):
        import copy
        hist=[dict(ROW,source_date=str(DAY)),dict(ROW,date="2026-12-09",source_date="2026-12-09",price=80)]
        hist+=[dict(r,material_id="copy",provider="derived_from") for r in hist]
        latest=[dict(r,base_dates={"7d":"2026-12-09"},base_prices={"7d":80},change_7d=25) for r in hist[::2]]
        data=dict(latest=latest,history=hist,history_digest=q.digest(hist),generated_at=str(DAY),summary={"history_start_date":"2026-06-19"})
        q.validate_history(data,CONFIG)
        for mode in ("wrong_day","drift","bad_digest","wrong_return"):
            bad=copy.deepcopy(data)
            if mode=="wrong_day":bad["latest"][0]["base_dates"]["7d"]="2026-06-16"
            if mode=="drift":
                bad["history"][-1]["price"]=70
                bad["history_digest"]=q.digest(bad["history"])
            if mode=="bad_digest":bad["history_digest"]="incorrect"
            if mode=="wrong_return":bad["latest"][0]["change_7d"]=30
            with self.assertRaises(ValueError):q.validate_history(bad,CONFIG)

if __name__ == "__main__": unittest.main()
