import unittest
from datetime import datetime,timezone
from research.amt_ema19_3regime_val_backtest import indicators,regime,entries,resolve,finish,position_size,effective_fee_rate,stats,SETUPS,FIXED_NOTIONAL_USD,STOP_MULTIPLE,VARIANTS
class RulesV5(unittest.TestCase):
 def lv(self):return {"VAL":90.,"POC":100.,"VAH":110.}
 def test_atr20_seed(self):
  b=[{"open":100.,"high":102.,"low":98.,"close":100.} for _ in range(22)];e,a=indicators(b);self.assertEqual(e[0],100.);self.assertIsNone(a[18]);self.assertEqual(a[19],4.);self.assertEqual(a[21],4.)
 def test_regime_prior_closed_bar_threshold(self):
  b=[{"close":100.},{"close":101.},{"close":102.}];self.assertEqual(regime(2,b,[100.,100.2,100.4],[10.,10.,10.],.01)[0],"GREEN");self.assertEqual(regime(2,b,[100.,100.2,100.4],[10.,10.,10.],.12)[0],"YELLOW")
 def test_red_yellow_entries_disabled(self):
  self.assertEqual(entries("RED",{"low":89.,"high":111.},100.,self.lv()),[]);self.assertEqual(entries("YELLOW",{"low":89.,"high":111.},100.,self.lv()),[])
 def test_only_val_long_setup(self):
  self.assertEqual(SETUPS,("VAL Long",));self.assertEqual(entries("GREEN",{"low":99.,"high":105.},105.,self.lv()),[])
 def test_val_long_touch_from_above_returns_poc_target(self):
  self.assertEqual(entries("GREEN",{"low":89.,"high":95.},95.,self.lv()),[("VAL Long","LONG",90.,100.)])
 def test_green_no_touch_from_below(self):
  self.assertEqual(entries("GREEN",{"low":89.,"high":105.},85.,self.lv()),[])
 def test_stop_first_long_both_hit(self):
  self.assertEqual(resolve({"side":"LONG","stop":85.,"target":105.},{"low":84.,"high":106.}),(85.,"STOP_FIRST_BOTH_HIT"))
 def test_fixed_notional_qty(self):
  self.assertAlmostEqual(position_size(60000.),10000./60000.);self.assertAlmostEqual(position_size(60000.)*60000.,FIXED_NOTIONAL_USD)
 def test_stop_multiple_fixed(self):self.assertEqual(STOP_MULTIPLE,1.5)
 def test_variants_are_exact(self):self.assertEqual(VARIANTS,(("V5-A","POC",None),("V5-B","R",1.5),("V5-C","R",2.0)))
 def test_invalid_entry_rejected(self):
  with self.assertRaises(ValueError):position_size(0.)
  with self.assertRaises(ValueError):position_size(-1.)
 def test_fee_with_gst(self):self.assertAlmostEqual(effective_fee_rate(),.000472)
 def test_gross_r_and_fee_math(self):
  qty=position_size(100000.);dist=100.;t={"side":"LONG","entry":100000.,"stop_distance":dist,"position_size_btc":qty,"risk_usd":qty*dist};b={"time":datetime(2026,1,1,tzinfo=timezone.utc)};x=finish(t,b,100100.,"TARGET")
  self.assertAlmostEqual(x["gross_usd"],qty*100.);self.assertAlmostEqual(x["gross_r"],1.);self.assertAlmostEqual(x["fees_usd"],(100000.*qty+100100.*qty)*.000472);self.assertAlmostEqual(x["net_usd"],x["gross_usd"]-x["fees_usd"])
 def test_drawdown_net_usd(self):
  ts=[{"gross_r":1.,"net_r":.5,"gross_usd":1000.,"net_usd":500.,"fees_usd":500.},{"gross_r":-1.,"net_r":-1.5,"gross_usd":-1000.,"net_usd":-1500.,"fees_usd":500.}];m=stats(ts);self.assertEqual(m["total_trades"],2);self.assertAlmostEqual(m["max_drawdown_net_usd"],1500.)
if __name__=="__main__":unittest.main()
