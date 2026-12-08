import unittest
from datetime import datetime, timezone, timedelta
from research.amt_v6_trap_reclaim import find_reclaim, inside, resolve, finish, quantity, fee_rate, metrics, simulate, MAX_RECLAIM_BARS, TICK_SIZE_USD, FIXED_NOTIONAL_USD

def bar(n, close, low=None, high=None):
    return {"time":datetime(2026,12,1,0,0,tzinfo=timezone.utc)+timedelta(minutes=30*n),"open":close,
      "high":close if high is None else high,"low":close if low is None else low,"close":close}

class RulesV6(unittest.TestCase):
    def setUp(self):
        self.lv={"VAL":90.,"POC":100.,"VAH":110.}
        self.profiles={datetime(2026,11,30).date():self.lv}
    def test_inside_is_strict(self):
        self.assertTrue(inside(95.,self.lv)); self.assertFalse(inside(90.,self.lv)); self.assertFalse(inside(110.,self.lv))
    def test_long_one_bar_structural_stop(self):
        bs=[bar(0,95),bar(1,88,low=85),bar(2,96)]; x=find_reclaim(2,bs,self.profiles,"LONG")
        self.assertEqual(x["reclaim_bars"],1); self.assertEqual(x["entry"],96); self.assertEqual(x["stop"],84.5); self.assertEqual(x["target"],100)
    def test_long_three_bar_reclaim(self):
        bs=[bar(0,95),bar(1,88,low=85),bar(2,87),bar(3,89),bar(4,96)]
        self.assertEqual(find_reclaim(4,bs,self.profiles,"LONG")["reclaim_bars"],3)
    def test_no_reclaim_after_window(self):
        bs=[bar(0,95),bar(1,88,low=85),bar(2,87),bar(3,89),bar(4,96),bar(5,97)]
        self.assertIsNone(find_reclaim(5,bs,self.profiles,"LONG"))
    def test_fresh_breakdown_required(self):
        self.assertIsNone(find_reclaim(2,[bar(0,88),bar(1,87,low=85),bar(2,96)],self.profiles,"LONG"))
    def test_short_reclaim_stop(self):
        x=find_reclaim(2,[bar(0,105),bar(1,112,high=115),bar(2,104)],self.profiles,"SHORT")
        self.assertEqual(x["stop"],115.5); self.assertEqual(x["target"],100)
    def test_first_reclaim_only(self):
        self.assertIsNone(find_reclaim(3,[bar(0,95),bar(1,88,low=85),bar(2,96),bar(3,97)],self.profiles,"LONG"))
    def test_regime_agnostic(self):
        self.assertIsNotNone(find_reclaim(2,[bar(0,95),bar(1,88,low=85),bar(2,96)],self.profiles,"LONG"))
    def test_wrong_side_poc_rejected(self):
        p={datetime(2026,11,30).date():{"VAL":90.,"POC":94.,"VAH":110.}}
        self.assertIsNone(find_reclaim(2,[bar(0,95),bar(1,88,low=85),bar(2,96)],p,"LONG"))
    def test_stop_first_both_hit(self):
        self.assertEqual(resolve({"side":"LONG","stop":85.,"target":100.},{"low":84.,"high":101.}),(85.,"STOP_FIRST_BOTH_HIT"))
        self.assertEqual(resolve({"side":"SHORT","stop":115.,"target":100.},{"low":99.,"high":116.}),(115.,"STOP_FIRST_BOTH_HIT"))
    def test_target_only(self):
        self.assertEqual(resolve({"side":"LONG","stop":85.,"target":100.},{"low":90.,"high":101.}),(100.,"TARGET"))
    def test_fixed_notional(self): self.assertAlmostEqual(quantity(100000.)*100000.,FIXED_NOTIONAL_USD)
    def test_fee_gst(self): self.assertAlmostEqual(fee_rate(),.000472)
    def test_fee_pnl(self):
        q=quantity(100000.); p={"side":"LONG","entry":100000.,"quantity_btc":q,"risk_usd":q*100.}
        x=finish(p,{"time":datetime(2026,12,1,tzinfo=timezone.utc)},100100.,"TARGET")
        self.assertAlmostEqual(x["gross_usd"],10.); self.assertAlmostEqual(x["fees_usd"],(100000.*q+100100.*q)*.000472)
        self.assertAlmostEqual(x["net_usd"],x["gross_usd"]-x["fees_usd"])
    def test_metrics(self):
        ts=[{"gross_r":1.,"net_r":.8,"net_usd":80.,"fees_usd":20.,"win":True},{"gross_r":-1.,"net_r":-1.2,"net_usd":-120.,"fees_usd":20.,"win":False}]
        m=metrics(ts); self.assertEqual(m["total_trades"],2); self.assertEqual(m["win_rate_pct"],50.); self.assertEqual(m["profit_factor_gross_r"],1.); self.assertEqual(m["max_drawdown_net_usd"],120.)
    def test_entry_bar_not_used_for_exit(self):
        bs=[bar(0,95),bar(1,88,low=85),bar(2,101,high=102),bar(3,101,high=102)]
        x=simulate(bs,self.profiles,"LONG"); self.assertEqual(x["trades"][0]["entry_index"],2)
        self.assertEqual(x["trades"][0]["exit_time"],bs[3]["time"].isoformat())
    def test_constants(self): self.assertEqual(MAX_RECLAIM_BARS,3); self.assertEqual(TICK_SIZE_USD,.5)

if __name__=="__main__": unittest.main()
