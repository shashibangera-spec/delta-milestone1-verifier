"""V8 clock-agnostic Swing Sweep & Reclaim historical study (SELECT-only)."""
import json, math, os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row

SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
PRODUCTION_BRANCH = "br-snowy-water-aog0ilqw"
SOURCE_HOST = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PRODUCTION_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE = "amt_dashboard_ro"
DB = "amt_research"
PROFILE_START = date(2026, 5, 21)
PROFILE_END = date(2026, 12, 7)
EVENT_END = PROFILE_END + timedelta(days=1)
ATR_N = 20
FIXED_NOTIONAL_USD = 10_000.0
# User-specified 0.0944% round-trip maker fee, split evenly across entry/exit;
# GST is charged on each maker fee.
ROUND_TRIP_MAKER_RATE = 0.000944
MAKER_RATE_PER_SIDE = ROUND_TRIP_MAKER_RATE / 2.0
GST = 0.18
TARGET_R_MULTIPLES = (1.5, 2.0)
NEAR_ATR_MULTIPLE = 0.5
STOP_ATR_MULTIPLE = 0.5
OUT = Path(os.getenv("BACKTEST_OUTPUT_DIR", "backtest-output"))


def connect_ro(env_name, expected_host):
    dsn = os.environ.get(env_name, "")
    if not dsn:
        raise RuntimeError("Missing secret mapping: " + env_name)
    parsed = urlparse(dsn)
    if parsed.scheme not in ("postgres", "postgresql") or parsed.hostname != expected_host or parsed.path.lstrip("/") != DB:
        raise RuntimeError(env_name + " endpoint/database mismatch")
    conn = psycopg.connect(
        dsn, autocommit=False, row_factory=dict_row,
        options="-c default_transaction_read_only=on", connect_timeout=20,
        application_name="btc_v8_swing_sweep_readonly",
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                "SELECT current_database() AS db, current_user AS role, "
                "session_user AS session_role, current_setting('transaction_read_only') AS ro"
            )
            identity = cur.fetchone()
        if (identity["db"] != DB or identity["role"] != ROLE or
                identity["session_role"] != ROLE or str(identity["ro"]).lower() != "on"):
            raise RuntimeError(env_name + " identity/read-only check failed: " + repr(identity))
        return conn
    except Exception:
        conn.close()
        raise


def fetch_data():
    source = connect_ro("V17_SOURCE_READONLY_DATABASE_URL", SOURCE_HOST)
    production = connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL", PRODUCTION_HOST)
    try:
        with source.cursor() as cur:
            cur.execute(
                "SELECT candle_time, open_value, high_value, low_value, close_value "
                "FROM research.delta_candles "
                "WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' "
                "ORDER BY candle_time"
            )
            bars = cur.fetchall()
        with production.cursor() as cur:
            cur.execute(
                "SELECT session_date, poc_lower, poc_upper, vah_upper, val_lower "
                "FROM amt_engine_v17.session_profiles "
                "WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' "
                "AND source='delta_india' AND profile_status='COMPLETE' "
                "AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48 "
                "AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 "
                "AND out_of_session_count=0 ORDER BY session_date"
            )
            profiles = cur.fetchall()
        source.rollback()
        production.rollback()
        return bars, profiles
    finally:
        source.close()
        production.close()


def utc_datetime(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def normalize(raw_bars, raw_profiles):
    bars = []
    for row in raw_bars:
        bar = {
            "time": utc_datetime(row["candle_time"]),
            "open": float(row["open_value"]),
            "high": float(row["high_value"]),
            "low": float(row["low_value"]),
            "close": float(row["close_value"]),
        }
        if not all(math.isfinite(bar[k]) for k in ("open", "high", "low", "close")):
            raise RuntimeError("Non-finite OHLC value")
        if bar["high"] < max(bar["open"], bar["close"], bar["low"]) or bar["low"] > min(bar["open"], bar["close"], bar["high"]):
            raise RuntimeError("Invalid OHLC geometry at " + bar["time"].isoformat())
        bars.append(bar)
    if not bars:
        raise RuntimeError("No BTCUSD 30m candles returned")
    for previous, current in zip(bars, bars[1:]):
        if current["time"] - previous["time"] != timedelta(minutes=30):
            raise RuntimeError("Duplicate or missing 30m candle interval between " +
                               previous["time"].isoformat() + " and " + current["time"].isoformat())

    profiles = {}
    for row in raw_profiles:
        session = row["session_date"]
        if not isinstance(session, date):
            session = date.fromisoformat(str(session))
        if not PROFILE_START <= session <= PROFILE_END:
            continue
        val = float(row["val_lower"])
        poc = (float(row["poc_lower"]) + float(row["poc_upper"])) / 2.0
        vah = float(row["vah_upper"])
        if not val < poc < vah:
            raise RuntimeError("Invalid stored V1.7 VA geometry on " + str(session))
        if session in profiles:
            raise RuntimeError("Duplicate V1.7 profile date " + str(session))
        profiles[session] = {"VAL": val, "POC": poc, "VAH": vah}
    if len(profiles) != 200:
        raise RuntimeError(f"Expected exactly 200 complete BTCUSD V1.7 profiles; got {len(profiles)}")
    return bars, profiles


def wilder_atr20(bars):
    atrs, true_ranges = [], []
    atr = None
    for i, bar in enumerate(bars):
        if i == 0:
            tr = bar["high"] - bar["low"]
        else:
            previous_close = bars[i - 1]["close"]
            tr = max(bar["high"] - bar["low"],
                     abs(bar["high"] - previous_close),
                     abs(bar["low"] - previous_close))
        true_ranges.append(tr)
        if i == ATR_N - 1:
            atr = sum(true_ranges[:ATR_N]) / ATR_N
        elif i >= ATR_N:
            atr = (atr * (ATR_N - 1) + tr) / ATR_N
        atrs.append(atr)
    return atrs


def is_pivot_low(bars, p):
    if p < 3 or p + 3 >= len(bars):
        return False
    value = bars[p]["low"]
    return all(value < bars[j]["low"] for j in range(p - 3, p)) and all(
        value < bars[j]["low"] for j in range(p + 1, p + 4)
    )


def is_pivot_high(bars, p):
    if p < 3 or p + 3 >= len(bars):
        return False
    value = bars[p]["high"]
    return all(value > bars[j]["high"] for j in range(p - 3, p)) and all(
        value > bars[j]["high"] for j in range(p + 1, p + 4)
    )


def classify_near_value(pivot_price, sweep_index, bars, atrs, profiles):
    atr = atrs[sweep_index]
    profile = profiles.get(bars[sweep_index]["time"].date() - timedelta(days=1))
    if atr is None or atr <= 0 or profile is None:
        return "UNCLASSIFIED_NO_PRIOR_PROFILE"
    threshold = NEAR_ATR_MULTIPLE * atr
    distances = {name: abs(pivot_price - level) for name, level in profile.items()}
    return "NEAR" if min(distances.values()) <= threshold else "AWAY"


def build_incidents(bars, atrs, profiles):
    # Only pivots belonging to the 200 profiled UTC sessions are in-scope.
    confirmations = defaultdict(list)
    pivot_count = Counter()
    for p in range(3, len(bars) - 3):
        pivot_date = bars[p]["time"].date()
        if not PROFILE_START <= pivot_date <= PROFILE_END:
            continue
        expiry = pivot_date + timedelta(days=1)
        if is_pivot_low(bars, p):
            confirmations[p + 3].append({
                "pivot_index": p, "confirm_index": p + 3, "pivot_date": pivot_date,
                "expiry_date": expiry, "side": "LONG", "pivot_type": "LOW",
                "pivot_price": bars[p]["low"],
            })
            pivot_count["LOW"] += 1
        if is_pivot_high(bars, p):
            confirmations[p + 3].append({
                "pivot_index": p, "confirm_index": p + 3, "pivot_date": pivot_date,
                "expiry_date": expiry, "side": "SHORT", "pivot_type": "HIGH",
                "pivot_price": bars[p]["high"],
            })
            pivot_count["HIGH"] += 1

    active = []
    incidents = []
    for q in range(len(bars) - 1):
        active.extend(confirmations.get(q, []))
        session = bars[q]["time"].date()
        if session > EVENT_END:
            break
        survivors = []
        for pivot in active:
            if session > pivot["expiry_date"]:
                continue
            if pivot["pivot_type"] == "LOW":
                swept = bars[q]["low"] < pivot["pivot_price"] and bars[q]["close"] >= pivot["pivot_price"]
                stop = bars[q]["low"] - STOP_ATR_MULTIPLE * atrs[q] if atrs[q] is not None else None
            else:
                swept = bars[q]["high"] > pivot["pivot_price"] and bars[q]["close"] <= pivot["pivot_price"]
                stop = bars[q]["high"] + STOP_ATR_MULTIPLE * atrs[q] if atrs[q] is not None else None
            if swept:
                delay = (session - pivot["pivot_date"]).days
                if delay not in (0, 1):
                    raise RuntimeError("Pivot expiry invariant violated")
                incidents.append({
                    **pivot,
                    "sweep_index": q,
                    "sweep_time": bars[q]["time"].isoformat(),
                    "sweep_date": session.isoformat(),
                    "sweep_low": bars[q]["low"],
                    "sweep_high": bars[q]["high"],
                    "sweep_close": bars[q]["close"],
                    "atr20_sweep_bar": atrs[q],
                    "stop_price": stop,
                    "age_bucket": "SAME_DAY" if delay == 0 else "NEXT_DAY",
                    "value_area_bucket": classify_near_value(pivot["pivot_price"], q, bars, atrs, profiles),
                })
                # Each pivot is consumed on its first sweep-and-reclaim.
            else:
                survivors.append(pivot)
        active = survivors
    incidents.sort(key=lambda x: (x["sweep_index"], x["confirm_index"], x["pivot_type"]))
    return incidents, dict(pivot_count)


def select_event(events):
    # At most one entry per 30m open. Prefer the swept level closest to the
    # reclaim close; ties resolve oldest-confirmed first, then LOW before HIGH.
    return sorted(events, key=lambda e: (
        abs(e["sweep_close"] - e["pivot_price"]), e["confirm_index"],
        0 if e["pivot_type"] == "LOW" else 1
    ))[0]


def resolve_trade(trade, bar):
    if trade["side"] == "LONG":
        stop_hit = bar["low"] <= trade["stop"]
        target_hit = bar["high"] >= trade["target"]
    else:
        stop_hit = bar["high"] >= trade["stop"]
        target_hit = bar["low"] <= trade["target"]
    if stop_hit:
        return trade["stop"], "STOP_FIRST_BOTH_HIT" if target_hit else "STOP"
    if target_hit:
        return trade["target"], "TARGET"
    return None


def effective_maker_fee_per_side():
    return MAKER_RATE_PER_SIDE * (1.0 + GST)


def close_trade(trade, bar, exit_price, reason):
    points = exit_price - trade["entry"] if trade["side"] == "LONG" else trade["entry"] - exit_price
    gross_usd = points * trade["quantity_btc"]
    exit_notional = exit_price * trade["quantity_btc"]
    fees = (trade["entry_notional_usd"] + exit_notional) * effective_maker_fee_per_side()
    net_usd = gross_usd - fees
    risk_usd = trade["risk_usd"]
    return {
        **trade,
        "exit_time": bar["time"].isoformat(),
        "exit_price": exit_price,
        "exit_reason": reason,
        "gross_usd": gross_usd,
        "gross_r": gross_usd / risk_usd,
        "fees_usd": fees,
        "net_usd": net_usd,
        "net_r": net_usd / risk_usd,
        "win": gross_usd > 0,
    }


def simulate(bars, incidents, target_r, near_only=False):
    by_sweep = defaultdict(list)
    for event in incidents:
        if near_only and event["value_area_bucket"] != "NEAR":
            continue
        by_sweep[event["sweep_index"]].append(event)

    trades, opened = [], None
    diagnostics = Counter()
    for entry_index in range(1, len(bars)):
        bar = bars[entry_index]
        # If a position existed at this bar's open, it owns the bar. Even if it
        # exits intrabar, no second position is opened at the same bar's open.
        if opened is not None:
            hit = resolve_trade(opened, bar)
            if hit:
                trades.append(close_trade(opened, bar, *hit))
                opened = None
            else:
                continue
            continue

        candidates = by_sweep.get(entry_index - 1, [])
        if not candidates:
            continue
        event = select_event(candidates)
        if event["stop_price"] is None or not math.isfinite(event["stop_price"]):
            diagnostics["missing_atr_or_stop"] += 1
            continue
        entry = bar["open"]
        stop = event["stop_price"]
        if (event["side"] == "LONG" and stop >= entry) or (event["side"] == "SHORT" and stop <= entry):
            diagnostics["invalid_gap_through_stop"] += 1
            continue
        risk_distance = abs(entry - stop)
        target = entry + risk_distance * target_r if event["side"] == "LONG" else entry - risk_distance * target_r
        quantity = FIXED_NOTIONAL_USD / entry
        opened = {
            "side": event["side"],
            "pivot_type": event["pivot_type"],
            "pivot_price": event["pivot_price"],
            "pivot_time": bars[event["pivot_index"]]["time"].isoformat(),
            "sweep_time": event["sweep_time"],
            "entry_time": bar["time"].isoformat(),
            "entry_index": entry_index,
            "entry": entry,
            "stop": stop,
            "target": target,
            "risk_distance": risk_distance,
            "target_r_multiple": target_r,
            "atr20_sweep_bar": event["atr20_sweep_bar"],
            "quantity_btc": quantity,
            "entry_notional_usd": quantity * entry,
            "risk_usd": quantity * risk_distance,
            "value_area_bucket": event["value_area_bucket"],
            "age_bucket": event["age_bucket"],
        }
        diagnostics["accepted_entries"] += 1
        hit = resolve_trade(opened, bar)
        if hit:
            trades.append(close_trade(opened, bar, *hit))
            opened = None
    return {"trades": trades, "open_trade_at_end": opened, "diagnostics": dict(diagnostics)}


def max_drawdown(values):
    equity = peak = drawdown = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return drawdown


def gross_profit_factor(trades):
    wins = sum(t["gross_usd"] for t in trades if t["gross_usd"] > 0)
    losses = abs(sum(t["gross_usd"] for t in trades if t["gross_usd"] < 0))
    return wins / losses if losses else ("INF" if wins else None)


def metrics(trades):
    wins = sum(1 for t in trades if t["gross_usd"] > 0)
    return {
        "total_trades": len(trades),
        "win_rate_pct": 100.0 * wins / len(trades) if trades else 0.0,
        "gross_profit_factor": gross_profit_factor(trades),
        "gross_r": sum(t["gross_r"] for t in trades),
        "gross_usd": sum(t["gross_usd"] for t in trades),
        "total_fees_usd": sum(t["fees_usd"] for t in trades),
        "net_usd_profit": sum(t["net_usd"] for t in trades),
        "net_r": sum(t["net_r"] for t in trades),
        "max_drawdown_net_usd": max_drawdown([t["net_usd"] for t in trades]),
        "max_drawdown_gross_usd": max_drawdown([t["gross_usd"] for t in trades]),
    }


def incident_summary(incidents, profile_count=200):
    age = Counter(e["age_bucket"] for e in incidents)
    location = Counter(e["value_area_bucket"] for e in incidents)
    return {
        "total_incidents": len(incidents),
        "average_incidents_per_profile_session": len(incidents) / profile_count,
        "same_day": age["SAME_DAY"],
        "next_day": age["NEXT_DAY"],
        "near_value_area": location["NEAR"],
        "away_from_value_area": location["AWAY"],
        "unclassified_no_prior_profile": location["UNCLASSIFIED_NO_PRIOR_PROFILE"],
        "by_side": dict(Counter(e["side"] for e in incidents)),
        "by_pivot_type": dict(Counter(e["pivot_type"] for e in incidents)),
    }


def fmt_pf(value):
    if value == "INF":
        return "∞"
    return "—" if value is None else f"{value:.3f}"


def build_report(bars, profiles, incidents, pivot_count, run_results, event_stats):
    lines = [
        "# BTCUSD V8 — Clock-Agnostic Swing Sweep & Reclaim",
        "",
        f"- Raw source: {SOURCE_BRANCH} / research.delta_candles (BTCUSD PRICE, 30m).",
        f"- V1.7 profile source: {PRODUCTION_BRANCH} / amt_engine_v17.session_profiles (BTCUSD only).",
        f"- Bars: {len(bars):,}; UTC span {bars[0]['time'].isoformat()} through {bars[-1]['time'].isoformat()}; 30m gaps: 0.",
        f"- Complete V1.7 profiles: {len(profiles)} ({PROFILE_START} through {PROFILE_END}, inclusive).",
        f"- Confirmed pivot lows: {pivot_count.get('LOW', 0):,}; confirmed pivot highs: {pivot_count.get('HIGH', 0):,}.",
        f"- Pivot expiry: through UTC date pivot_date + 1 day; no clock-hour/session reset rules.",
        f"- Near VA: swept pivot price within {NEAR_ATR_MULTIPLE:.1f} × ATR20 of prior completed UTC session VAL, POC, or VAH; ATR is measured on the closed sweep bar.",
        f"- Stops: sweep-bar extreme ± {STOP_ATR_MULTIPLE:.1f} × ATR20[sweep bar]; entry is next 30m bar open.",
        f"- Fixed notional USD {FIXED_NOTIONAL_USD:,.0f}; one trade at a time; stop-first same-bar resolution; targets 1.5R and 2.0R.",
        f"- Fees: {ROUND_TRIP_MAKER_RATE*100:.4f}% round-trip maker fee, split across entry/exit, plus {GST*100:.0f}% GST on fees; fees charged on actual entry and exit notionals.",
        "- Data access: SELECT-only Neon reads under amt_dashboard_ro with transaction_read_only=on; $0 real capital; SHADOW_ONLY.",
        "",
        "## Incident frequency",
        "",
        "| Measure | Count |",
        "|---|---:|",
        f"| Total sweep-reclaim incidents | {event_stats['total_incidents']} |",
        f"| Average per profiled session (200) | {event_stats['average_incidents_per_profile_session']:.3f} |",
        f"| Same-day (pivot session) | {event_stats['same_day']} |",
        f"| Next-day | {event_stats['next_day']} |",
        f"| Near value area | {event_stats['near_value_area']} |",
        f"| Away from value area | {event_stats['away_from_value_area']} |",
        f"| Unclassified (no prior-day profile / ATR) | {event_stats['unclassified_no_prior_profile']} |",
        f"| Bullish / pivot lows | {event_stats['by_side'].get('LONG', 0)} |",
        f"| Bearish / pivot highs | {event_stats['by_side'].get('SHORT', 0)} |",
        "",
        "## Simulated performance",
        "",
        "| Target | Slice | Trades | Win Rate | Gross PF (USD) | Gross R | Fees Paid USD | Net USD Profit | Max DD USD |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for target_r in TARGET_R_MULTIPLES:
        for slice_name in ("ALL", "NEAR_VALUE_AREA"):
            m = run_results[f"{target_r:.1f}R / {slice_name}"]["metrics"]
            lines.append(
                f"| {target_r:.1f}R | {slice_name} | {m['total_trades']} | {m['win_rate_pct']:.2f}% | "
                f"{fmt_pf(m['gross_profit_factor'])} | {m['gross_r']:+.2f} | {m['total_fees_usd']:,.2f} | "
                f"{m['net_usd_profit']:+,.2f} | {m['max_drawdown_net_usd']:,.2f} |"
            )
    lines += [
        "",
        "## Method details / interpretation limits",
        "- A pivot at p is confirmed only after p+3 closes. Strict comparisons are used against each of the three bars on both sides; equal highs/lows do not qualify.",
        "- A pivot is eligible only after confirmation and expires after the end of UTC date pivot_date+1. It is consumed only on its first same-bar sweep-and-reclaim; failed sweeps without reclaim do not consume it.",
        "- Incidents are pivot-specific. If several pivots trigger on one closed bar, all count as incidents; a simulation can enter only one at the next open, selecting the swept level closest to that bar's close, then oldest confirmation, then LOW before HIGH.",
        "- The near/away test compares the swept pivot price with prior completed UTC session V1.7 VAL/POC/VAH. Events without a prior profile or valid ATR are explicitly unclassified and excluded from the near-only slice.",
        "- One-position mechanics: a position already open at the next bar's open owns that full bar; even if it exits intrabar, no second entry is opened at that same open. Signals while occupied are still counted as incidents but are not traded.",
        "- Trades whose next-bar open is already through the stop are recorded as untradable candidates and excluded from trade metrics. Open trades at dataset end are retained in JSON and excluded from closed-trade statistics.",
        "- Win rate is based on gross positive P/L; gross PF is gross winning USD divided by absolute gross losing USD. Max drawdown is closed-trade net-equity peak-to-trough.",
        "- Historical observation only; no execution recommendation, no live capital, and no database writes.",
        "",
    ]
    return "\n".join(lines)


def main():
    raw_bars, raw_profiles = fetch_data()
    bars, profiles = normalize(raw_bars, raw_profiles)
    if len(bars) < 9686:
        raise RuntimeError(f"Expected at least 9,686 30m bars; got {len(bars)}")
    if bars[0]["time"].date() > PROFILE_START or bars[-1]["time"].date() < EVENT_END:
        raise RuntimeError("Candle history does not cover the 200-profile study and next-day expiry window")

    atrs = wilder_atr20(bars)
    incidents, pivot_count = build_incidents(bars, atrs, profiles)
    event_stats = incident_summary(incidents, len(profiles))
    runs = {}
    for target_r in TARGET_R_MULTIPLES:
        for slice_name, near_only in (("ALL", False), ("NEAR_VALUE_AREA", True)):
            result = simulate(bars, incidents, target_r, near_only)
            runs[f"{target_r:.1f}R / {slice_name}"] = {
                "metrics": metrics(result["trades"]),
                "diagnostics": result["diagnostics"],
                "trade_ledger": result["trades"],
                "open_trade_at_end": result["open_trade_at_end"],
            }

    report = build_report(bars, profiles, incidents, pivot_count, runs, event_stats)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.md").write_text(report, encoding="utf-8")
    payload = {
        "version": 8,
        "study": "CLOCK_AGNOSTIC_SWING_SWEEP_RECLAIM",
        "symbol": "BTCUSD",
        "resolution": "30m",
        "source_branch": SOURCE_BRANCH,
        "profile_branch": PRODUCTION_BRANCH,
        "read_only": True,
        "capital_mode": "SHADOW_ONLY",
        "real_capital_usd": 0,
        "fixed_notional_usd": FIXED_NOTIONAL_USD,
        "fees": {
            "round_trip_maker_rate": ROUND_TRIP_MAKER_RATE,
            "maker_rate_per_side": MAKER_RATE_PER_SIDE,
            "gst_on_fees": GST,
        },
        "rules": {
            "pivot_left_bars": 3,
            "pivot_right_bars": 3,
            "confirmation_delay_bars": 3,
            "expiry_utc_days_after_pivot": 1,
            "stop_atr_multiple": STOP_ATR_MULTIPLE,
            "near_value_area_atr_multiple": NEAR_ATR_MULTIPLE,
            "targets_r": list(TARGET_R_MULTIPLES),
            "one_trade_at_a_time": True,
            "stop_first_tie_break": True,
        },
        "data": {
            "bars": len(bars),
            "first_bar_utc": bars[0]["time"].isoformat(),
            "last_bar_utc": bars[-1]["time"].isoformat(),
            "gaps": 0,
            "eligible_profiles": len(profiles),
            "profile_start": PROFILE_START.isoformat(),
            "profile_end": PROFILE_END.isoformat(),
        },
        "pivot_counts": pivot_count,
        "incident_frequency": event_stats,
        "incidents": incidents,
        "results": runs,
    }
    (OUT / "results.json").write_text(json.dumps(payload, indent=2, allow_nan=False, default=str), encoding="utf-8")
    print(report)
    print("JSON ledger: " + str((OUT / "results.json").resolve()))


if __name__ == "__main__":
    main()
