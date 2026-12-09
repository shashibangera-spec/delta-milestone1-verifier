import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
from research.amt_ema19_3regime_val_v5_fee_gate_backtest import (
 simulate,entries,resolve,position_size,stats,SETUPS,TARGETS,FEE_MULTIPLES,REFERENCE_ROUND_TRIP_FEE_USD
)
class V5FeeHurdleTests(unittest.TestCase):
 def fixture(self,poc=90.1):
  start=datetime(2026,6,2,tzinfo=timezone.utc)
  bars=[{"time":start+timedelta(minutes=30*i),"open":100.,"high":101.,"low":99.,"close":100.} for i in range(4)]
  bars[1]["close"]=100.;bars[2].update({"low":89.,"high":90.05,"close":90.});bars[3].update({"low":90.2,"high":91.,"close":90.5})
  profiles={start.date()-timedelta(days=1):{"VAL":90.,"POC":poc,"VAH":110.}}
  return bars,profiles,[99.,100.,101.,102.],[10.]*4
 def test_six_requested_combinations_and_hurdles(self):
  self.assertEqual(TARGETS,(("POC","POC",None),("1.5R","R",1.5)));self.assertEqual(FEE_MULTIPLES,(2.5,3.0,4.0))
  self.assertEqual([round(x*REFERENCE_ROUND_TRIP_FEE_USD,2) for x in FEE_MULTIPLES],[23.60,28.32,37.76])
 def test_only_val_long_green_entry(self):
  lv={"VAL":90.,"POC":100.,"VAH":110.};self.assertEqual(SETUPS,("VAL Long",))
  self.assertEqual(entries("RED",{"low":89.,"high":91.},100.,lv),[]);self.assertEqual(entries("YELLOW",{"low":89.,"high":91.},100.,lv),[])
  self.assertEqual(entries("GREEN",{"low":89.,"high":91.},100.,lv),[("VAL Long","LONG",90.,100.)])
 def test_poc_target_gate_rejects_before_entry(self):
  bars,profiles,emas,atrs=self.fixture()
  with patch("research.amt_ema19_3regime_val_v5_fee_gate_backtest.regime",return_value=("GREEN",.2)):r=simulate(bars,profiles,emas,atrs,"POC",None,2.5)
  d=r["diagnostics"];self.assertEqual(d["candidate_signals"],1);self.assertEqual(d["fee_choked_candidates"],1);self.assertEqual(d["accepted_entries"],0);self.assertEqual(r["trades"],[])
 def test_ungated_poc_target_accepts_same_candidate(self):
  bars,profiles,emas,atrs=self.fixture()
  with patch("research.amt_ema19_3regime_val_v5_fee_gate_backtest.regime",return_value=("GREEN",.2)):r=simulate(bars,profiles,emas,atrs,"POC",None,None)
  self.assertEqual(r["diagnostics"]["accepted_entries"],1);self.assertEqual(r["diagnostics"]["fee_choked_candidates"],0);self.assertEqual(len(r["trades"]),1);self.assertEqual(r["trades"][0]["target"],90.1);self.assertEqual(r["trades"][0]["exit_reason"],"TARGET")
 def test_1_5r_target_uses_stop_distance_and_expected_gross(self):
  bars,profiles,emas,atrs=self.fixture()
  with patch("research.amt_ema19_3regime_val_v5_fee_gate_backtest.regime",return_value=("GREEN",.2)):r=simulate(bars,profiles,emas,atrs,"R",1.5,4.0)
  t=r["open_trade_at_end"];self.assertAlmostEqual(t["stop_distance"],15.);self.assertAlmostEqual(t["target"],112.5);self.assertAlmostEqual(t["expected_target_gross_usd_at_entry"],2500.);self.assertEqual(r["diagnostics"]["fee_choked_candidates"],0)
 def test_stop_first_same_bar(self):
  self.assertEqual(resolve({"side":"LONG","stop":85.,"target":105.},{"low":84.,"high":106.}),(85.,"STOP_FIRST_BOTH_HIT"))
 def test_fixed_notional_and_empty_metrics(self):
  self.assertAlmostEqual(position_size(50000.),.2);self.assertEqual(stats([])["total_trades"],0)
if __name__=="__main__":unittest.main()
