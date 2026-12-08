import unittest
from datetime import datetime, timezone, timedelta
from research.amt_v6c_maker_reclaim import reclaim_signal, simulate, metrics, fee_rate, LIMIT_LIFETIME_BARS, TARGET_R
def bar(n,close,low=None,high=None):
 return {"time":datetime(2026,12,1,tzinfo=timezone.utc)+timedelta(minutes=30*n),"open":close,"high":close if high is None else high,"low":close if low is None else low,"close":close}
class V6CMakerReclaimTests(unittest.TestCase):
 def setUp(self):
  self.lv={"VAL":90.,"POC":100.,"VAH":110.}; self.profiles={datetime(2026,11,30).date():self.lv}
 def test_signal_uses_val_limit(self):
  s=reclaim_signal(2,[bar(0,95),bar(1,88,85),bar(2,96)],self.profiles)
  self.assertEqual(s["entry"],90.); self.assertEqual(s["stop"],84.5); self.assertEqual(s["target"],98.25)
 def test_reclaim_window_three(self):
  bs=[bar(0,95),bar(1,88,85),bar(2,87),bar(3,89),bar(4,96)]
  self.assertEqual(reclaim_signal(4,bs,self.profiles)["reclaim_bars"],3)
  self.assertIsNone(reclaim_signal(5,bs+[bar(5,97)],self.profiles))
 def test_no_fill_on_reclaim_bar(self):
  r=simulate([bar(0,95),bar(1,88,85),bar(2,96,89),bar(3,96)],self.profiles)
  self.assertEqual(len(r["trades"]),0)
 def test_first_post_reclaim_touch_fills(self):
  bs=[bar(0,95),bar(1,88,85),bar(2,96),bar(3,92,90),bar(4,99,99),bar(5,99,99)]
  r=simulate(bs,self.profiles); self.assertEqual(len(r["trades"]),1)
  self.assertEqual(r["trades"][0]["fill_time"],bs[3]["time"].isoformat())
 def test_order_expires_after_three_bars(self):
  bs=[bar(0,95),bar(1,88,85),bar(2,96),bar(3,95,91),bar(4,95,91),bar(5,95,91),bar(6,95,90),bar(7,95)]
  r=simulate(bs,self.profiles); self.assertEqual(len(r["trades"]),0); self.assertIsNone(r["pending_order_at_end"])
 def test_third_bar_touch_fills(self):
  bs=[bar(0,95),bar(1,88,85),bar(2,96),bar(3,95,91),bar(4,95,91),bar(5,95,90),bar(6,99,99)]
  self.assertEqual(len(simulate(bs,self.profiles)["trades"]),1)
 def test_stop_first_same_fill_bar(self):
  bs=[bar(0,95),bar(1,88,85),bar(2,96),bar(3,95,84,100)]
  t=simulate(bs,self.profiles)["trades"][0]; self.assertEqual(t["exit_reason"],"STOP_FIRST_BOTH_HIT")
 def test_unfilled_order_excluded(self):
  r=simulate([bar(0,95),bar(1,88,85),bar(2,96),bar(3,95,91)],self.profiles)
  self.assertEqual(metrics(r["trades"])["total_trades"],0); self.assertIsNotNone(r["pending_order_at_end"])
 def test_fee_constants(self):
  self.assertAlmostEqual(fee_rate(),.000472); self.assertEqual(LIMIT_LIFETIME_BARS,3); self.assertEqual(TARGET_R,1.5)
if __name__=="__main__": unittest.main()
