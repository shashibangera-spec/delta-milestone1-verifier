import unittest
from datetime import datetime,timezone
from research.amt_ema19_3regime_val_backtest import indicators,regime,entries,resolve,finish,position_size,effective_fee_rate,stats,SETUPS,FIXED_RISK_USD
class RulesV3(unittest.TestCase):
 def lv(self):return {"VAL":90.,"POC":100.,"VAH":110.}
 def test_ema_atr_wilder_seed(self):
  b=[{"open":100.,"high":102.,"low":98.,"close":100.} for _ in range(22)];e,a=indicators(b);self.assertEqual(e[0],100.);self.assertIsNone(a[18]);self.assertEqual(a[19],4.);self.assertEqual(a[21],4.)
 def test_prior_bar_regime_and_threshold(self):
  b=[{"close":100.},{"close":101.},{"close":102.}];self.assertEqual(regime(2,b,[100.,100.2,100.4],[10.,10.,10.],.01)[0],"GREEN");self.assertEqual(regime(2,b,[100.,100.2,100.4],[10.,10.,10.],.12)[0],"YELLOW")
 def test_yellow_disabled(self):self.assertEqual(entries("YELLOW",{"low":89.,"high":111.},100.,self.lv()),[])
 def test_poc_long_touch_from_above(self):self.assertEqual(entries("GREEN",{"low":99.,"high":105.},105.,self.lv())[0][0],"POC Long")
 def test_val_long_touch_from_above(self):self.assertEqual(entries("GREEN",{"low":89.,"high":95.},95.,self.lv())[0][0],"VAL Long")
 def test_green_neither_level_touch_from_below(self):self.assertEqual(entries("GREEN",{"low":89.,"high":105.},85.,self.lv()),[])
 def test_red_poc_short_from_below(self):self.assertEqual(entries("RED",{"low":95.,"high":101.},95.,self.lv())[0][0],"POC Short")
 def test_red_short_not_from_above(self):self.assertEqual(entries("RED",{"low":95.,"high":111.},105.,self.lv()),[])
 def test_breakout_and_vah_short_removed(self):self.assertEqual(SETUPS,("POC Long","VAL Long","POC Short"))
 def test_stop_first_long(self):self.assertEqual(resolve({"side":"LONG","stop":95.,"target":105.},{"low":94.,"high":106.}),(95.,"STOP_FIRST_BOTH_HIT"))
 def test_stop_first_short(self):self.assertEqual(resolve({"side":"SHORT","stop":105.,"target":95.},{"low":94.,"high":106.}),(105.,"STOP_FIRST_BOTH_HIT"))
 def test_risk_position_size(self):self.assertEqual(position_size(50.),20.);self.assertAlmostEqual(position_size(50.)*50.,FIXED_RISK_USD)
 def test_invalid_stop_distance(self):
  with self.assertRaises(ValueError):position_size(0.)
  with self.assertRaises(ValueError):position_size(-1.)
 def test_maker_fee_with_gst(self):self.assertAlmostEqual(effective_fee_rate(),.000472)
 def test_gross_usd_net_fee_calculation(self):
  t={"side":"LONG","entry":100000.,"stop_distance":100.,"position_size_btc":10.};b={"time":datetime(2026,1,1,tzinfo=timezone.utc)}
  x=finish(t,b,100100.,"TARGET");self.assertAlmostEqual(x["gross_r"],1.);self.assertAlmostEqual(x["gross_usd"],1000.);self.assertAlmostEqual(x["fees_usd"],(1000000.+1001000.)*.000472);self.assertAlmostEqual(x["net_usd"],1000.-x["fees_usd"])
 def test_stats_drawdown(self):
  ts=[{"gross_r":1.,"net_r":.5,"gross_usd":1000.,"net_usd":500.,"fees_usd":500.},{"gross_r":-1.,"net_r":-1.5,"gross_usd":-1000.,"net_usd":-1500.,"fees_usd":500.}]
  m=stats(ts);self.assertEqual(m["total_trades"],2);self.assertAlmostEqual(m["max_drawdown_net_r"],1.5);self.assertAlmostEqual(m["max_drawdown_net_usd"],1500.)
if __name__=="__main__":unittest.main()
