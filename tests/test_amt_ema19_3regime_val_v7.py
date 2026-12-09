import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from research.amt_ema19_3regime_val_v7_backtest import (
    simulate, resolve, position_size, stats, SETUPS
)

class V7FeeGateTests(unittest.TestCase):
    def make_case(self):
        start=datetime(2026,6,2,0,0,tzinfo=timezone.utc)
        bars=[{"time":start+timedelta(minutes=30*i),"open":100.,"high":102.,"low":99.,"close":101.} for i in range(4)]
        bars[1]["close"]=102.
        bars[2].update({"low":99.,"high":100.05,"close":100.02})
        bars[3]["low"]=100.2
        profiles={start.date()-timedelta(days=1):{"VAL":90.,"POC":100.,"VAH":100.1}}
        return bars,profiles,[99.,100.,101.,102.],[10.]*4

    def test_gate_thresholds_and_reference_fee(self):
        self.assertEqual([round(2.5*9.44,2),round(3.0*9.44,2),round(4.0*9.44,2)],[23.60,28.32,37.76])

    def test_position_size_and_expected_target_gross_boundary(self):
        self.assertAlmostEqual(position_size(50000.),.2)
        self.assertAlmostEqual(abs(50118.-50000.)*.2,23.6)
        self.assertLess(abs(50117.99-50000.)*.2,23.6)

    def test_stop_first_same_bar_behavior(self):
        self.assertEqual(resolve({"side":"LONG","stop":99,"target":110},{"low":98,"high":111}),(99,"STOP_FIRST_BOTH_HIT"))
        self.assertEqual(resolve({"side":"SHORT","stop":111,"target":99},{"low":98,"high":112}),(111,"STOP_FIRST_BOTH_HIT"))

    def test_gate_chokes_candidate_before_entry(self):
        bars,profiles,emas,atrs=self.make_case()
        with patch("research.amt_ema19_3regime_val_v7_backtest.regime",return_value=("GREEN",.2)):
            r=simulate(bars,profiles,emas,atrs,1.5,2.5)
        d=r["diagnostics"]
        self.assertEqual(d["candidate_signals"],1)
        self.assertEqual(d["fee_choked_candidates"],1)
        self.assertEqual(d["accepted_entries"],0)
        self.assertEqual(r["trades"],[])
        self.assertIsNone(r["open_trade_at_end"])

    def test_ungated_v4a_accepts_same_candidate(self):
        bars,profiles,emas,atrs=self.make_case()
        with patch("research.amt_ema19_3regime_val_v7_backtest.regime",return_value=("GREEN",.2)):
            r=simulate(bars,profiles,emas,atrs,1.5,None)
        self.assertEqual(r["diagnostics"]["accepted_entries"],1)
        self.assertEqual(r["diagnostics"]["fee_choked_candidates"],0)
        self.assertEqual(len(r["trades"]),1)
        self.assertEqual(r["trades"][0]["entry"],100.)
        self.assertEqual(r["trades"][0]["exit_reason"],"TARGET")

    def test_metrics_empty_and_nonempty(self):
        self.assertEqual(stats([])["total_trades"],0)
        self.assertEqual(stats([{"gross_r":1.,"gross_usd":20.,"fees_usd":1.,"net_usd":19.,"net_r":.95}])["total_trades"],1)

if __name__=="__main__":unittest.main()
