import unittest
from datetime import datetime, timezone
from research.amt_ema19_3regime_val_backtest import indicators,regime,entries,breakout_signal,resolve,finish,MAX_HOLD
class RulesV2(unittest.TestCase):
 def lv(self):return {"VAL":90.,"POC":100.,"VAH":110.}
 def test_ema_atr_wilder_seed(self):
  b=[{"open":100.,"high":102.,"low":98.,"close":100.} for _ in range(22)];e,a=indicators(b)
  self.assertEqual(e[0],100.);self.assertIsNone(a[18]);self.assertEqual(a[19],4.);self.assertEqual(a[21],4.)
 def test_prior_bar_regime(self):
  b=[{"close":100.},{"close":101.},{"close":102.}];self.assertEqual(regime(2,b,[100.,100.2,100.4],[10.,10.,10.],.01)[0],"GREEN")
 def test_yellow_no_entries(self):self.assertEqual(entries("YELLOW",{"low":89.,"high":111.},100.,self.lv()),[])
 def test_green_poc_touch_from_above(self):
  self.assertEqual(entries("GREEN",{"low":99.,"high":105.},105.,self.lv())[0][0],"POC Long");self.assertEqual(entries("GREEN",{"low":99.,"high":105.},95.,self.lv()),[])
 def test_green_val_touch_from_above(self):self.assertEqual(entries("GREEN",{"low":89.,"high":95.},95.,self.lv())[0][0],"VAL Long")
 def test_red_poc_short_from_below_only(self):
  self.assertEqual(entries("RED",{"low":95.,"high":101.},95.,self.lv())[0][0],"POC Short");self.assertEqual(entries("RED",{"low":95.,"high":111.},105.,self.lv()),[])
 def test_red_vah_short_removed(self):self.assertEqual(entries("RED",{"low":95.,"high":111.},105.,self.lv()),[])
 def test_breakout_cross_conditions(self):
  b=[{"close":110.},{"close":111.},{"close":112.}];self.assertTrue(breakout_signal(2,b,"GREEN",self.lv()))
  b[0]["close"]=111.;self.assertFalse(breakout_signal(2,b,"GREEN",self.lv()));self.assertFalse(breakout_signal(2,b,"YELLOW",self.lv()))
 def test_long_stop_first(self):self.assertEqual(resolve({"side":"LONG","stop":95.,"target":105.},{"low":94.,"high":106.}),(95.,"STOP_FIRST_BOTH_HIT"))
 def test_short_stop_first(self):self.assertEqual(resolve({"side":"SHORT","stop":105.,"target":95.},{"low":94.,"high":106.}),(105.,"STOP_FIRST_BOTH_HIT"))
 def test_timeout_12_bars(self):self.assertEqual(MAX_HOLD,12)
 def test_gross_metrics_per_btc(self):
  x=finish({"side":"LONG","entry":100.,"risk":5.},{"time":datetime(2026,1,1,tzinfo=timezone.utc)},110.,"TARGET")
  self.assertEqual(x["gross_r"],2.);self.assertEqual(x["gross_points_per_btc"],10.);self.assertEqual(x["gross_usd_per_1_btc"],10.)
if __name__=="__main__":unittest.main()
