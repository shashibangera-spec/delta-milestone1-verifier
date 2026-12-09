"""V6 BTCUSD coiled-spring balance breakout historical backtest; read-only Neon source."""
import json, math, os
from datetime import date, timedelta
from pathlib import Path
from research.amt_ema19_3regime_val_backtest import (
    fetch_data, normalize, indicators, regime, stats, position_size,
    effective_fee_rate, THRESHOLD, FIXED_NOTIONAL_USD, STOP_MULTIPLE,
)
TARGETS=(("V6-A",1.5),("V6-B",2.0))
MAX_HOLD=12
STOP_ATR=.5
OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))

def close_trade(t,b,px,reason):
    points=px-t["entry"] if t["side"]=="LONG" else t["entry"]-px
    gross=points*t["qty"]; fees=(t["entry"]*t["qty"]+px*t["qty"])*effective_fee_rate()
    r=gross/t["risk_usd"]
    return {**t,"exit_time":b["time"].isoformat(),"exit_price":px,"exit_reason":reason,
            "gross_r":r,"gross_usd":gross,"fees_usd":fees,"net_usd":gross-fees,
            "net_r":(gross-fees)/t["risk_usd"],"win":gross>0}

def resolve(t,b):
    stop=b["low"]<=t["stop"] if t["side"]=="LONG" else b["high"]>=t["stop"]
    target=b["high"]>=t["target"] if t["side"]=="LONG" else b["low"]<=t["target"]
    if stop: return t["stop"],("STOP_FIRST_BOTH_HIT" if target else "STOP")
    if target: return t["target"],"TARGET"
    return None

def simulate(bars,profiles,emas,atrs,target_r):
    trades=[];open_trade=None;diagnostics={"candidate_signals":0,"yellow_compression_bars":0,"missing_profile_bars":0,"long_signals":0,"short_signals":0}
    for i in range(2,len(bars)):
        b,breakout,compression=bars[i],bars[i-1],bars[i-2]
        levels=profiles.get(b["time"].date()-timedelta(days=1))
        if levels is None: diagnostics["missing_profile_bars"]+=1
        if open_trade:
            age=i-open_trade["entry_index"]
            hit=resolve(open_trade,b)
            if hit: trades.append(close_trade(open_trade,b,*hit));open_trade=None
            elif age>=MAX_HOLD: trades.append(close_trade(open_trade,b,b["close"],"TIMEOUT_12_BARS"));open_trade=None
            continue
        if levels is None or atrs[i-1] is None or atrs[i-1]<=0 or atrs[i-2] is None or atrs[i-2]<=0: continue
        comp_reg,comp_slope=regime(i-1,bars,emas,atrs,THRESHOLD) # regime candle t-2
        br_reg,br_slope=regime(i,bars,emas,atrs,THRESHOLD) # regime candle t-1
        if comp_reg=="YELLOW": diagnostics["yellow_compression_bars"]+=1
        side=None
        if comp_reg=="YELLOW" and abs(comp_slope)<THRESHOLD and compression["close"]<=levels["VAH"] and breakout["close"]>levels["VAH"] and br_reg=="GREEN" and br_slope>=THRESHOLD:
            side="LONG"
        elif comp_reg=="YELLOW" and abs(comp_slope)<THRESHOLD and compression["close"]>=levels["VAL"] and breakout["close"]<levels["VAL"] and br_reg=="RED" and br_slope<=-THRESHOLD:
            side="SHORT"
        if not side: continue
        diagnostics["candidate_signals"]+=1;diagnostics["long_signals" if side=="LONG" else "short_signals"]+=1
        entry=b["open"];atr=atrs[i-1]
        stop=(min(breakout["low"],levels["VAH"])-STOP_ATR*atr) if side=="LONG" else (max(breakout["high"],levels["VAL"])+STOP_ATR*atr)
        risk_distance=entry-stop if side=="LONG" else stop-entry
        if not math.isfinite(entry) or entry<=0 or risk_distance<=0: continue
        qty=position_size(entry);risk_usd=qty*risk_distance
        target=entry+(risk_distance*target_r if side=="LONG" else -risk_distance*target_r)
        t={"setup":"Coiled-Spring Balance Breakout","side":side,"compression_regime":comp_reg,"breakout_regime":br_reg,
           "compression_slope":comp_slope,"breakout_slope":br_slope,"entry":entry,"stop":stop,"target":target,
           "stop_distance":risk_distance,"target_r_multiple":target_r,"qty":qty,"notional_usd":qty*entry,
           "risk_usd":risk_usd,"entry_time":b["time"].isoformat(),"entry_index":i,"profile_date":str(b["time"].date()-timedelta(days=1))}
        hit=resolve(t,b)
        if hit: trades.append(close_trade(t,b,*hit))
        else: open_trade=t
    return trades,open_trade,diagnostics

def main():
    raw,profile_rows=fetch_data();bars,profiles=normalize(raw,profile_rows)
    # Apples-to-apples window: exact same 200 complete profiles used by V1–V5.
    profiles={d:p for d,p in profiles.items() if date(2026,5,21)<=d<=date(2026,12,7)}
    if len(bars)<9686: raise RuntimeError(f"Expected >=9,686 30m bars; found {len(bars)}")
    if len(profiles)!=200: raise RuntimeError(f"Expected 200 complete true V1.7 BTCUSD profiles; found {len(profiles)}")
    gaps=sum(y["time"]-x["time"]!=timedelta(minutes=30) for x,y in zip(bars,bars[1:]))
    if gaps: raise RuntimeError(f"30m candle series has {gaps} gaps")
    emas,atrs=indicators(bars);all_results={}
    for tag,target_r in TARGETS:
        ts,open_t,diag=simulate(bars,profiles,emas,atrs,target_r)
        overall=stats(ts);sides={s:stats([t for t in ts if t["side"]==s]) for s in ("LONG","SHORT")}
        all_results[tag]={"target_r":target_r,"overall":overall,"side_breakdown":sides,"trade_ledger":ts,"open_trade_at_end":open_t,"diagnostics":diag}
    v5={"V5-B 1.5R":419.00} # user-established net USD baseline for V5 VAL Long 1.5R
    lines=["# BTCUSD V6 Coiled-Spring Balance Breakout Backtest","",
      f"- Data: {len(bars):,} gap-free 30m candles ({bars[0]['time'].isoformat()} → {bars[-1]['time'].isoformat()}); {len(profiles)} complete eligible true V1.7 BTCUSD profiles.",
      f"- EMA19 alpha {0.10}; ATR20 Wilder; normSlope threshold ±{THRESHOLD:.2f}; existing price-side alignment included in GREEN/RED regime.",
      "- Signals: compression bar t−2 is YELLOW; breakout bar t−1 closes beyond VAH/VAL and aligned GREEN/RED; entry at Open[t].",
      f"- Stop: long min(Low[t−1], VAH) − {STOP_ATR}×ATR20[t−1]; short max(High[t−1], VAL) + {STOP_ATR}×ATR20[t−1].",
      f"- Targets {1.5}R and {2.0}R; maximum hold {MAX_HOLD} bars, timeout exit at close; one position at a time; stop-first ties; no reentry on exit bar.",
      f"- $10,000 fixed notional per entry; qty=notional/entry; maker fee .04% each side +18% GST on fee = {effective_fee_rate()*100:.5f}% per side; $0 real capital, SHADOW_ONLY; SELECT-only Neon reads.",
      "","## V6 overall target sensitivity","",
      "| Variant | Trades | Win % | Gross PF | Gross R | Gross USD | Fees | Net USD | Max DD (net USD) |",
      "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    def pf(v):return "∞" if v=="INF" else (f"{v:.3f}" if isinstance(v,(int,float)) else "—")
    for tag,x in all_results.items():
        m=x["overall"];lines.append(f'| {tag} · {x["target_r"]:.1f}R | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf(m["profit_factor_gross_r"])} | {m["gross_pl_r"]:+.2f} | {m["gross_pl_usd"]:+,.2f} | {m["fees_usd"]:,.2f} | {m["net_pl_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} |')
    lines+=["","## Long vs Short breakdown","",
      "| Target | Side | Trades | Win % | Gross PF | Gross R | Gross USD | Fees | Net USD | Max DD net USD |",
      "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for tag,x in all_results.items():
        for side,m in x["side_breakdown"].items():
            lines.append(f'| {x["target_r"]:.1f}R | {side} | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf(m["profit_factor_gross_r"])} | {m["gross_pl_r"]:+.2f} | {m["gross_pl_usd"]:+,.2f} | {m["fees_usd"]:,.2f} | {m["net_pl_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} |')
    lines+=["","## V5 baseline comparison","",
      "| Strategy/target | Net USD |",
      "|---|---:|",
      "| V5 VAL Long sniper · 1.5R (user-supplied baseline) | +$419.00 |"]
    for tag,x in all_results.items():
        net=x["overall"]["net_pl_usd"];lines.append(f'| V6 Coiled-Spring · {x["target_r"]:.1f}R | {net:+,.2f} |')
        lines.append(f'| V6 delta vs V5 +$419.00 | {net-419:+,.2f} |')
    lines+=["","## Notes","- Metrics count closed trades only; any end-of-series open trade is separately preserved in JSON and excluded. Gross PF uses sum of positive gross R divided by absolute sum negative gross R. Max drawdown is trade-sequence cumulative net USD peak-to-trough.","- Session profile level lookup follows existing V5 session_date mapping (candle date minus one calendar day); no profile data was written."]
    OUT.mkdir(parents=True,exist_ok=True)
    (OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    payload={"version":6,"symbol":"BTCUSD","resolution":"30m","read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,"fixed_notional_usd":FIXED_NOTIONAL_USD,"max_hold_bars":MAX_HOLD,"stop_atr_multiple":STOP_ATR,"target_variants":TARGETS,"fee_rate_per_side":effective_fee_rate(),"source_branch":"br-lingering-grass-ao07mgrx","profile_branch":"br-snowy-water-aog0ilqw","data":{"bars":len(bars),"gaps":gaps,"eligible_profiles":len(profiles),"start_utc":bars[0]["time"].isoformat(),"end_utc":bars[-1]["time"].isoformat()},"v5_val_long_1_5r_net_usd":419.00,"results":all_results}
    (OUT/"results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8")
    print("\n".join(lines));print("Artifacts:",OUT.resolve())
if __name__=="__main__":main()
