import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
from research.amt_ema19_3regime_val_v6_backtest import simulate,resolve,close_trade,MAX_HOLD,STOP_ATR,TARGETS
class RulesV6(unittest.TestCase):
 def bars(self):
  return [
   {"time":datetime(2026,1,2,0,0,tzinfo=timezone.utc),"open":100.,"high":105.,"low":95.,"close":108.},
   {"time":datetime(2026,1,2,0,30,tzinfo=timezone.utc),"open":109.,"high":112.,"low":108.,"close":111.},
   {"time":datetime(2026,1,2,1,0,tzinfo=timezone.utc),"open":112.,"high":115.,"low":111.,"close":114.},
   {"time":datetime(2026,1,2,1,30,tzinfo=timezone.utc),"open":114.,"high":124.,"low":113.,"close":123.},
  ]
 def test_constants_and_targets(self):
  self.assertEqual(MAX_HOLD,12);self.assertEqual(STOP_ATR,.5);self.assertEqual(TARGETS,(("V6-A",1.5),("V6-B",2.0)))
 def test_stop_first_long_and_short(self):
  self.assertEqual(resolve({"side":"LONG","stop":100.,"target":120.},{"low":99.,"high":121.}),(100.,"STOP_FIRST_BOTH_HIT"))
  self.assertEqual(resolve({"side":"SHORT","stop":120.,"target":100.},{"low":99.,"high":121.}),(120.,"STOP_FIRST_BOTH_HIT"))
 def test_breakout_long_enters_next_open_and_stop_formula(self):
  profiles={self.bars()[2]["time"].date()-timedelta(days=1):{"VAL":90.,"POC":100.,"VAH":110.}}
  def fake_regime(i,*args,**kwargs):
   return ("YELLOW",0.01) if i==1 else ("GREEN",.15)
  with patch("research.amt_ema19_3regime_val_v6_backtest.regime",side_effect=fake_regime):
   ts,opened,d=simulate(self.bars(),profiles,[1]*4,[10]*4,1.5)
  self.assertEqual(d["long_signals"],1);self.assertEqual(d["short_signals"],0)
  self.assertEqual(opened["entry"],112.);self.assertEqual(opened["side"],"LONG")
  self.assertEqual(opened["stop"],min(self.bars()[1]["low"],110.)-0.5*10.);self.assertEqual(opened["target"],125.5)
  self.assertEqual(opened["profile_date"],"2026-01-01")
 def test_breakout_short_formula(self):
  b=self.bars();b[0]["close"]=92.;b[1]["close"]=88.;b[1]["high"]=91.;b[2]["open"]=88.;b[2]["low"]=85.;b[2]["high"]=89.
  emas=[91.,90.,89.,88.] # t-2 compression close 92 >= VAL; t-1 breakout close 88 < EMA19 90 and normSlope is RED <= -0.12
  profiles={b[2]["time"].date()-__import__("datetime").timedelta(days=1):{"VAL":90.,"POC":100.,"VAH":110.}}
  def fake_regime(i,*args,**kwargs):
   return ("YELLOW",-.01) if i==1 else ("RED",-.15)
  with patch("research.amt_ema19_3regime_val_v6_backtest.regime",side_effect=fake_regime):
   ts,opened,d=simulate(b,profiles,emas,[10]*4,2.)
  self.assertEqual(d["short_signals"],1);self.assertEqual(len(ts),1)
  trade=ts[0]
  self.assertEqual(trade["side"],"SHORT")
  self.assertEqual(trade["entry"],88.);self.assertEqual(trade["stop"],96.);self.assertEqual(trade["target"],72.)
if __name__=="__main__":unittest.main()
