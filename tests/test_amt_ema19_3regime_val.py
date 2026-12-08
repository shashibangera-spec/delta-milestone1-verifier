import unittest
from research.amt_ema19_3regime_val_backtest import indicators, regime, entries, resolve
class BacktestRules(unittest.TestCase):
 def test_ema_and_wilder_atr(self):
  bars=[{'open':100.,'high':102.,'low':98.,'close':100.} for _ in range(22)]
  e,a=indicators(bars); self.assertEqual(e[0],100.); self.assertIsNone(a[18]); self.assertEqual(a[19],4.); self.assertEqual(a[21],4.)
 def test_prior_bar_regime(self):
  bars=[{'close':100.},{'close':101.},{'close':102.}]; e=[100.,100.2,100.4]; a=[10.,10.,10.]
  self.assertEqual(regime(2,bars,e,a,.01)[0],'GREEN')
 def test_yellow_opposite_edges_ambiguous(self):
  lv={'VAL':90.,'POC':100.,'VAH':110.}
  self.assertEqual(entries('YELLOW',{'low':89.,'high':111.},100.,lv),[])
 def test_green_first_touch_poc(self):
  lv={'VAL':90.,'POC':100.,'VAH':110.}
  self.assertEqual(entries('GREEN',{'low':89.,'high':105.},105.,lv)[0][0],'POC Long')
 def test_red_first_touch_poc(self):
  lv={'VAL':90.,'POC':100.,'VAH':110.}
  self.assertEqual(entries('RED',{'low':95.,'high':111.},95.,lv)[0][0],'POC Short')
 def test_stop_first_when_both_touched(self):
  self.assertEqual(resolve({'side':'LONG','stop':95.,'target':105.},{'low':94.,'high':106.}),(95.,'STOP_FIRST_BOTH_HIT'))
if __name__=='__main__': unittest.main()