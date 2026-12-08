import unittest
from datetime import datetime,timedelta,timezone
from research.amt_v8_stop_hunt_reclaim import signals,run,FEE,LOOKBACK

def bar(i,c=100.,lo=None,hi=None):
 return {"time":datetime(2026,12,2,tzinfo=timezone.utc)+timedelta(minutes=30*i),"open":c,"high":c if hi is None else hi,"low":c if lo is None else lo,"close":c}

class V8Tests(unittest.TestCase):
 def bars(self):
  b=[bar(i) for i in range(30)]; b[29]=bar(29,101.,89.,102.); return b
 def prof(self,poc=105.): return {datetime(2026,12,1).date():{"VAL":95.,"POC":poc}}
 def test_strict_sweep_reclaim(self):
  s=signals(self.bars(),self.prof()); self.assertEqual([x["i"] for x in s],[29]); self.assertEqual(s[0]["stop"],88.5)
 def test_equal_low_not_sweep(self):
  b=self.bars(); b[29]=bar(29,101.,100.); self.assertEqual(signals(b,self.prof()),[])
 def test_close_must_exceed_val(self):
  b=self.bars(); b[29]=bar(29,95.,89.); self.assertEqual(signals(b,self.prof()),[])
 def test_v8a_skips_poc_not_above_entry(self):
  b=self.bars(); s=signals(b,self.prof(100.)); self.assertEqual(run(b,s,"V8-A")[0],[])
 def test_v8b_target_two_r(self):
  b=self.bars(); s=signals(b,self.prof()); self.assertAlmostEqual(run(b,s,"V8-B")[1]["target"],126.)
 def test_next_bar_stop_first(self):
  b=self.bars()+[bar(30,101.,88.,130.)]; s=signals(b,self.prof()); t=run(b,s,"V8-B")[0][0]; self.assertEqual(t["exit_reason"],"STOP_FIRST_BOTH_HIT")
 def test_fee(self): self.assertAlmostEqual(FEE,.00059)
 def test_lookback(self): self.assertEqual(LOOKBACK,24)

if __name__=="__main__": unittest.main()
