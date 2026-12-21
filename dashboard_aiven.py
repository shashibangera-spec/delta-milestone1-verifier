import os, math, warnings, numpy as np, pandas as pd, plotly.graph_objects as go, psycopg2, streamlit as st
from plotly.subplots import make_subplots
from contextlib import closing
from datetime import timedelta

warnings.filterwarnings("ignore")
st.set_page_config(page_title="Market Structure Cockpit", layout="wide")

AIVEN_URL = os.environ.get("AIVEN_URL", "")
if not AIVEN_URL:
    st.error("AIVEN_URL not set. Run `set AIVEN_URL=...` first.")
    st.stop()


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_full_greeks(spot, strike, t_yrs, iv, side):
    if spot <= 0 or strike <= 0 or t_yrs <= 1e-6 or iv <= 1e-6:
        return 0.0, 0.0, 0.0, 0.0
    sqt = math.sqrt(t_yrs)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t_yrs) / (iv * sqt)
    gamma = norm_pdf(d1) / (spot * iv * sqt)
    vega = (spot * norm_pdf(d1) * sqt) / 100.0
    delta = norm_cdf(d1) if side == "CE" else (norm_cdf(d1) - 1.0)
    theta = (-(spot * norm_pdf(d1) * iv) / (2.0 * sqt)) / 365.0
    return delta, gamma, vega, theta


def options_cut_ist(asset):
    now_ist = pd.Timestamp.now(tz="Asia/Kolkata")
    if asset == "BTCUSD":
        cut = now_ist.replace(hour=17, minute=30, second=0, microsecond=0)
    elif asset == "XAUTUSD":
        cut = now_ist.replace(hour=21, minute=30, second=0, microsecond=0)
    else:
        cut = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    if now_ist < cut:
        cut = cut - pd.Timedelta(days=1)
    return cut


def valid_expiries(df):
    if df.empty or "expiry_date" not in df.columns:
        return list()
    if "expiry_ts" in df.columns:
        expiry_ts = pd.to_datetime(df["expiry_ts"], utc=True, errors="coerce")
        expired = expiry_ts.notna() & (expiry_ts <= pd.Timestamp.now(tz="UTC"))
        df = df.loc[~expired].copy()
        if df.empty:
            return list()
    today = pd.Timestamp.now(tz="Asia/Kolkata").normalize()
    exps = list()
    for e in sorted(pd.Series(df.get("expiry_date")).dropna().unique()):
        try:
            exp_ts = pd.Timestamp(e)
            if exp_ts.tzinfo is None:
                exp_ts = exp_ts.tz_localize("Asia/Kolkata")
            else:
                exp_ts = exp_ts.tz_convert("Asia/Kolkata")
            if exp_ts.normalize() >= today:
                exps.append(e)
        except Exception:
            continue
    return exps


def expiry_dte(cexp):
    exp_ts = pd.Timestamp(cexp)
    if exp_ts.tzinfo is None:
        exp_ts = exp_ts.tz_localize("Asia/Kolkata")
    else:
        exp_ts = exp_ts.tz_convert("Asia/Kolkata")
    today = pd.Timestamp.now(tz="Asia/Kolkata").normalize()
    return max((exp_ts.normalize() - today).days, 0)


def valid_gex_rows(df):
    if df.empty:
        return df
    return df[
        df.get("gamma").notna()
        & np.isfinite(df.get("gamma"))
        & (df.get("gamma") != 0)
        & df.get("iv").notna()
        & np.isfinite(df.get("iv"))
        & (df.get("iv") > 1e-4)
    ].copy()


def compute_paired_option_metrics(curr_exp_df, prev_exp_df, elapsed_min):
    """Return comparable strike/side rows with one shared Taylor residual."""
    required = (
        "oi", "iv", "ltp", "spot", "delta", "gamma", "vega", "theta",
        "expiry_ts", "snapshot_ts",
    )
    if curr_exp_df is None or prev_exp_df is None or curr_exp_df.empty or prev_exp_df.empty:
        return pd.DataFrame()
    if not all(col in curr_exp_df.columns for col in required):
        return pd.DataFrame()
    previous_required = ("oi", "iv", "ltp", "spot", "delta")
    if not all(col in prev_exp_df.columns for col in previous_required):
        return pd.DataFrame()

    current = curr_exp_df[["strike", "side", *required]].copy()
    previous = prev_exp_df[["strike", "side", *previous_required]].copy()
    current = current.rename(columns={col: f"c_{col}" for col in required})
    previous = previous.rename(columns={col: f"p_{col}" for col in previous_required})
    paired = current.merge(
        previous, on=["strike", "side"], how="inner", validate="one_to_one"
    )
    if paired.empty:
        return paired

    numeric = [f"c_{col}" for col in required if col not in ("expiry_ts", "snapshot_ts")]
    numeric += [f"p_{col}" for col in previous_required]
    for col in numeric:
        paired[col] = pd.to_numeric(paired[col], errors="coerce")
    paired["c_expiry_ts"] = pd.to_datetime(paired["c_expiry_ts"], utc=True, errors="coerce")
    paired["c_snapshot_ts"] = pd.to_datetime(paired["c_snapshot_ts"], utc=True, errors="coerce")
    paired = paired.replace([np.inf, -np.inf], np.nan).dropna(subset=numeric)
    if paired.empty:
        return paired

    dt_days = max(float(elapsed_min), 0.0) / (60.0 * 24.0)
    d_spot = paired["c_spot"] - paired["p_spot"]
    d_iv_pct = (paired["c_iv"] - paired["p_iv"]) * 100.0
    time_left_hours = (
        paired["c_expiry_ts"] - paired["c_snapshot_ts"]
    ).dt.total_seconds() / 3600.0
    mid_delta = 0.5 * (paired["p_delta"] + paired["c_delta"])
    theta_term = (paired["c_theta"] * dt_days).where(time_left_hours > 1.0, 0.0)
    theoretical_dv = (
        mid_delta * d_spot
        + 0.5 * paired["c_gamma"] * (d_spot ** 2)
        + paired["c_vega"] * d_iv_pct
        + theta_term
    )
    paired["oi_change"] = paired["c_oi"] - paired["p_oi"]
    paired["d_spot"] = d_spot
    paired["d_iv_pct"] = d_iv_pct
    paired["theoretical_dV"] = theoretical_dv
    paired["residual_dV"] = (paired["c_ltp"] - paired["p_ltp"]) - theoretical_dv
    return paired.replace([np.inf, -np.inf], np.nan).dropna(
        subset=["oi_change", "residual_dV"]
    )


def oi_bar_color(px_chg, oi_chg, z):
    if oi_chg > 0 and px_chg > 0:
        return "#00e676" if z >= 1.0 else "#26a69a"
    if oi_chg > 0 and px_chg < 0:
        return "#ef5350"
    if oi_chg < 0 and px_chg > 0:
        return "#26c6da"
    if oi_chg < 0 and px_chg < 0:
        return "#ffa726"
    if oi_chg > 0:
        return "#ef5350" if px_chg < 0 else "#26a69a"
    if oi_chg < 0:
        return "#26c6da" if px_chg > 0 else "#ffa726"
    return "rgba(160,160,160,0.5)"


@st.cache_data(ttl=60)
def load_crypto(sym):
    q = """
    SELECT p.candle_time,
           p.candle_time AT TIME ZONE 'Asia/Kolkata' AS ist_time,
           p.open_value::float AS open,
           p.high_value::float AS high,
           p.low_value::float AS low,
           p.close_value::float AS close,
           COALESCE(p.volume,0)::float AS volume,
           o.close_value::float AS futures_oi
    FROM research.delta_candles p
    LEFT JOIN research.delta_candles o
      ON p.symbol = REPLACE(o.symbol,'OI:','')
     AND p.candle_time = o.candle_time
     AND p.resolution = o.resolution
     AND o.series_type = 'OI'
    WHERE p.symbol = %s
      AND p.series_type = 'PRICE'
      AND p.resolution = %s
      AND p.candle_time + INTERVAL '30 minutes' <= NOW()
    ORDER BY p.candle_time DESC
    LIMIT 1000;
    """
    try:
        with closing(psycopg2.connect(AIVEN_URL)) as c:
            resolutions = pd.read_sql(
                """
                SELECT DISTINCT resolution
                FROM research.delta_candles
                WHERE symbol = %s AND series_type = 'PRICE'
                """,
                c,
                params=(sym,),
            )
            # Accept only explicit 30-minute encodings; pin the exact stored
            # string rather than silently selecting the newest resolution.
            valid_30m = {"30m", "30", "30min", "30 minute", "30 minutes"}
            matches = [
                (str(value), value)
                for value in resolutions.get("resolution", pd.Series(dtype=object)).dropna()
                if str(value).strip().lower() in valid_30m
            ]
            if not matches:
                st.error(f"No 30-minute PRICE rows found in research.delta_candles for {sym}.")
                return pd.DataFrame()
            # Prefer the conventional '30m' label when both encodings exist,
            # while passing the original database value/type into the query.
            resolution_30m = sorted(
                matches,
                key=lambda item: (item[0].strip().lower() != "30m", item[0]),
            )[0][1]
            df = pd.read_sql(q, c, params=(sym, resolution_30m))
    except Exception as e:
        st.error(f"Database error in load_crypto: {e}")
        return pd.DataFrame()

    if df.empty:
        return df

    df["candle_time"] = pd.to_datetime(df.get("candle_time"), utc=True)
    df = df.sort_values("ist_time").reset_index(drop=True)
    oi_numeric = pd.to_numeric(df["futures_oi"], errors="coerce")
    df["oi_is_missing"] = oi_numeric.isna()
    df["futures_oi"] = oi_numeric.ffill()
    df["oi_change"] = df["futures_oi"].diff()
    df.loc[df["oi_is_missing"], "oi_change"] = np.nan

    # Exclude thin-volume candles and calculate the baseline strictly from
    # observations available before the current candle.
    vol_floor = 0.25 * df["volume"].shift(1).rolling(24, min_periods=4).median()
    valid_volume = (df["volume"] > 0) & (df["volume"] >= vol_floor)
    df["vnoi"] = np.where(
        valid_volume,
        df["oi_change"] / df["volume"],
        0.0,
    )
    prior_vnoi = df["vnoi"].shift(1).rolling(24, min_periods=4)
    rm = prior_vnoi.mean().fillna(0.0)
    rs = prior_vnoi.std().fillna(0.0).clip(lower=1e-6)
    df["z_vnoi"] = ((df["vnoi"] - rm) / rs).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    missing_oi_rows = df["oi_is_missing"]
    df.loc[missing_oi_rows, ["oi_change", "vnoi", "z_vnoi"]] = np.nan
    df["px_change"] = df.get("close").diff().fillna(0.0)
    return df


@st.cache_data(ttl=60)
def load_nifty():
    q = """
    SELECT candle_time,
           candle_time AT TIME ZONE 'Asia/Kolkata' AS ist_time,
           open_value::float AS open,
           high_value::float AS high,
           low_value::float AS low,
           close_value::float AS close,
           COALESCE(volume,0)::float AS volume
    FROM research.nifty_ohlc_15m
    WHERE candle_time + INTERVAL '15 minutes' <= NOW()
    ORDER BY candle_time DESC
    LIMIT 1600;
    """
    try:
        with closing(psycopg2.connect(AIVEN_URL)) as c:
            df = pd.read_sql(q, c)
            try:
                futures_q = """
                SELECT snapshot_ts, total_fut_oi::float AS total_fut_oi
                FROM options_oi.nifty_futures_snapshots
                ORDER BY snapshot_ts ASC
                """
                futures_df = pd.read_sql(futures_q, c)
            except Exception:
                # Futures OI is an optional enrichment; retain the original
                # NIFTY spot-only behaviour if the table is unavailable.
                futures_df = pd.DataFrame()
    except Exception as e:
        st.error(f"Database error in load_nifty: {e}")
        return pd.DataFrame()

    if df.empty:
        return df

    df = df.sort_values("ist_time").reset_index(drop=True)
    df["candle_time"] = pd.to_datetime(df["candle_time"], utc=True)
    df["px_change"] = pd.to_numeric(df["close"], errors="coerce").diff().fillna(0.0)

    if not futures_df.empty:
        try:
            bars = df.copy()
            bars["_bar_idx"] = bars.index
            bars["bar_close_utc"] = bars["candle_time"] + pd.Timedelta(minutes=15)
            snapshots = futures_df.copy()
            snapshots["snapshot_ts"] = pd.to_datetime(snapshots["snapshot_ts"], utc=True)
            snapshots["total_fut_oi"] = pd.to_numeric(snapshots["total_fut_oi"], errors="coerce")
            snapshots = snapshots.dropna(subset=["snapshot_ts", "total_fut_oi"]).sort_values("snapshot_ts")
            bars = bars.sort_values("bar_close_utc")

            # Each 30m snapshot is assigned to its nearest completed 15m bar.
            # The signed offset is constrained to [-5m, +10m] as requested.
            snapshots = snapshots.reset_index(drop=True).rename_axis("_snapshot_idx").reset_index()
            bar_keys = bars[["_bar_idx", "bar_close_utc", "volume"]]
            # Search both sides because the permitted alignment window is
            # asymmetric: bar close may be 5m before or 10m after the snapshot.
            backward = pd.merge_asof(
                snapshots.sort_values("snapshot_ts"),
                bar_keys.sort_values("bar_close_utc"),
                left_on="snapshot_ts", right_on="bar_close_utc",
                direction="backward", tolerance=pd.Timedelta("5min"),
            )
            forward = pd.merge_asof(
                snapshots.sort_values("snapshot_ts"),
                bar_keys.sort_values("bar_close_utc"),
                left_on="snapshot_ts", right_on="bar_close_utc",
                direction="forward", tolerance=pd.Timedelta("10min"),
            )
            aligned = pd.concat([backward, forward], ignore_index=True)
            aligned["_offset"] = aligned["bar_close_utc"] - aligned["snapshot_ts"]
            aligned = aligned[aligned["_bar_idx"].notna()].copy()
            # First ensure each snapshot maps to at most one bar, choosing its
            # closest eligible bar; then prevent two snapshots claiming one bar.
            aligned["_distance"] = aligned["_offset"].abs()
            aligned = aligned.sort_values("_distance").drop_duplicates("_snapshot_idx", keep="first")
            aligned = aligned.drop_duplicates("_bar_idx", keep="first")
            aligned = aligned.sort_values("snapshot_ts").reset_index(drop=True)

            if not aligned.empty:
                aligned["oi_change"] = aligned["total_fut_oi"].diff()
                vol_floor = 0.25 * pd.to_numeric(aligned["volume"], errors="coerce").shift(1).rolling(24, min_periods=4).median()
                aligned["vnoi"] = np.where(
                    (pd.to_numeric(aligned["volume"], errors="coerce") > 0)
                    & (pd.to_numeric(aligned["volume"], errors="coerce") >= vol_floor)
                    & aligned["oi_change"].notna(),
                    aligned["oi_change"] / pd.to_numeric(aligned["volume"], errors="coerce"),
                    np.nan,
                )
                prior_vnoi = aligned["vnoi"].shift(1).rolling(24, min_periods=4)
                rm = prior_vnoi.mean()
                rs = prior_vnoi.std().clip(lower=1e-6)
                aligned["z_vnoi"] = ((aligned["vnoi"] - rm) / rs).replace([np.inf, -np.inf], np.nan)

                # Keep the raw snapshot observations sparse for OI-change and
                # z-score calculations, while carrying the latest OI level
                # across intervening 15m price bars for session/2-bar deltas.
                for col in ("total_fut_oi", "oi_change", "vnoi", "z_vnoi"):
                    df[col] = np.nan
                    df.loc[aligned["_bar_idx"].astype(int), col] = aligned[col].to_numpy()
                df["futures_oi"] = df["total_fut_oi"].ffill()
                df = df.rename(columns={"total_fut_oi": "_snapshot_futures_oi"})
                df["oi_snapshot_count"] = df["oi_change"].notna().cumsum()
            
        except Exception as e:
            # A malformed/temporarily unavailable futures feed must not break
            # the established NIFTY price and AMT view.
            st.warning(f"NIFTY futures OI alignment unavailable: {e}")

    return df


@st.cache_data(ttl=60)
def load_two_snapshots(asset, as_of_cutoff_utc=None):
    if asset == "BTCUSD":
        t_name, oi_col, vol_col, side_col, iv_expr = "options_oi.btc_chain_snapshots", "oi_btc", "COALESCE(volume_btc,0)", "contract_type", "mark_iv::float"
    elif asset == "XAUTUSD":
        t_name, oi_col, vol_col, side_col, iv_expr = "options_oi.xaut_chain_snapshots", "oi_contracts", "COALESCE(volume_contracts,0)", "option_type", "implied_volatility::float"
    else:
        t_name, oi_col, vol_col, side_col, iv_expr = "options_oi.nifty_chain_snapshots", "open_interest", "COALESCE(total_traded_volume,0)", "option_type", "COALESCE(implied_volatility,0)::float"

    cut = options_cut_ist(asset)
    g_cols = "delta::float AS delta, gamma::float AS gamma" if asset != "NIFTY 50" else "NULL::float AS delta, NULL::float AS gamma"
    snapshot_cutoff_sql = "WHERE snapshot_ts <= %s" if as_of_cutoff_utc is not None else ""
    q = f"""
    WITH eligible_snapshots AS (
        SELECT DISTINCT snapshot_ts
        FROM {t_name}
        {snapshot_cutoff_sql}
    ),
    target_ts AS (
        (SELECT snapshot_ts FROM eligible_snapshots ORDER BY snapshot_ts DESC LIMIT 1)
        UNION
        (SELECT snapshot_ts FROM eligible_snapshots
         WHERE snapshot_ts <= (SELECT MAX(snapshot_ts) FROM eligible_snapshots) - INTERVAL '20 minutes'
         ORDER BY snapshot_ts DESC LIMIT 1)
        UNION
        (SELECT snapshot_ts FROM eligible_snapshots WHERE snapshot_ts >= %s ORDER BY snapshot_ts ASC LIMIT 1)
    )
    SELECT snapshot_ts,
           snapshot_ts AT TIME ZONE 'Asia/Kolkata' AS ist_snap,
           expiry_date,
           expiry_ts,
           {side_col} AS side,
           strike_price::float AS strike,
           {oi_col}::float AS oi,
           {vol_col}::float AS opt_vol,
           {iv_expr} AS iv,
           {g_cols},
           last_price::float AS ltp,
           spot_price::float AS spot
    FROM {t_name}
    WHERE snapshot_ts IN (SELECT snapshot_ts FROM target_ts);
    """
    try:
        with closing(psycopg2.connect(AIVEN_URL)) as c:
            query_params = (
                (pd.to_datetime(as_of_cutoff_utc, utc=True), cut.tz_convert("UTC"))
                if as_of_cutoff_utc is not None
                else (cut.tz_convert("UTC"),)
            )
            df = pd.read_sql(q, c, params=query_params)
    except Exception as e:
        st.error(f"Database error in load_two_snapshots: {e}")
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    if df.empty:
        return df, df, df

    df["side"] = df.get("side").replace({"call_options": "CE", "put_options": "PE", "C": "CE", "P": "PE"})
    df["iv"] = pd.to_numeric(df.get("iv"), errors="coerce")
    # Normalize each snapshot independently: percentage-style feeds (e.g. 70)
    # become decimal IV (0.70); already-decimal feeds remain unchanged.
    for snapshot_ts, snapshot_rows in df.groupby("snapshot_ts"):
        positive_iv = snapshot_rows.loc[snapshot_rows["iv"] > 0, "iv"]
        if not positive_iv.empty and float(positive_iv.median()) > 3.0:
            df.loc[snapshot_rows.index, "iv"] = df.loc[snapshot_rows.index, "iv"] / 100.0

    snaps = sorted(df.get("snapshot_ts").unique())
    curr = df[df.get("snapshot_ts") == snaps[-1]].copy()
    prev = df[df.get("snapshot_ts") == snaps[-2]].copy() if len(snaps) >= 2 else pd.DataFrame()
    base = df[df.get("snapshot_ts") == next(iter(snaps))].copy()

    t_yrs = np.maximum(
        (pd.to_datetime(curr.get("expiry_ts")) - pd.to_datetime(curr.get("snapshot_ts"))).dt.total_seconds()
        / (365.0 * 86400.0),
        1e-5,
    )
    res = list(
        bs_full_greeks(s, k, t, v, sd)
        for s, k, t, v, sd in zip(curr.get("spot"), curr.get("strike"), t_yrs, curr.get("iv"), curr.get("side"))
    )
    if asset == "NIFTY 50":
        curr["delta"] = list(r.__getitem__(0) for r in res)
        curr["gamma"] = list(r.__getitem__(1) for r in res)
    curr["vega"] = list(r.__getitem__(2) for r in res)
    curr["theta"] = list(r.__getitem__(3) for r in res)
    return curr, prev, base


def calc_amt(
    df,
    tick=25.0,
    ib_bars=2,
    prior_amt=None,
    history_df=None,
    crypto_session=False,
):
    if df is None or len(df) < 4:
        return None

    df = df.copy().reset_index(drop=True)
    history_df = history_df.copy() if history_df is not None else pd.DataFrame()

    # The supplied history contains completed sessions only. Use the first
    # 2 crypto bars or first 4 NIFTY bars from each of the latest 20 sessions.
    session_ib_ranges = []
    if not history_df.empty:
        session_col = "utc_date" if crypto_session else "d"
        if session_col in history_df.columns:
            prior_sessions = sorted(pd.Series(history_df[session_col]).dropna().unique())[-20:]
            for session_key in prior_sessions:
                session = history_df[history_df[session_col] == session_key].sort_values(
                    "candle_time" if "candle_time" in history_df.columns else "ist_time"
                )
                if len(session) >= ib_bars:
                    first_bars = session.iloc[:ib_bars]
                    session_ib_ranges.append(
                        float(first_bars["high"].max() - first_bars["low"].min())
                    )

    ib_med_20 = (
        float(np.median(session_ib_ranges))
        if len(session_ib_ranges) >= 3
        else float(tick)
    )
    if not np.isfinite(ib_med_20) or ib_med_20 <= 0:
        ib_med_20 = float(tick)

    # ATR uses true range over the trailing 20 bars, including the prior
    # close immediately before this session when available.
    tr_source = pd.concat(
        [
            history_df.tail(1)[["high", "low", "close"]]
            if not history_df.empty and all(c in history_df.columns for c in ("high", "low", "close"))
            else pd.DataFrame(columns=["high", "low", "close"]),
            df[["high", "low", "close"]],
        ],
        ignore_index=True,
    )
    prev_close = pd.to_numeric(tr_source["close"], errors="coerce").shift(1)
    tr = pd.concat(
        [
            pd.to_numeric(tr_source["high"], errors="coerce")
            - pd.to_numeric(tr_source["low"], errors="coerce"),
            (pd.to_numeric(tr_source["high"], errors="coerce") - prev_close).abs(),
            (pd.to_numeric(tr_source["low"], errors="coerce") - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_values = tr.tail(20).dropna()
    atr_20 = float(atr_values.mean()) if not atr_values.empty else float(tick)
    if not np.isfinite(atr_20):
        atr_20 = float(tick)

    # Fixed Pine-matched TPO row sizes are passed through the existing tick
    # argument: BTCUSD=50, XAUTUSD=1, NIFTY 50=10.
    row_size = float(tick)
    bin_width = row_size

    ibh = float(df.iloc[:ib_bars]["high"].max())
    ibl = float(df.iloc[:ib_bars]["low"].min())
    lo, hi = float(df["low"].min()), float(df["high"].max())
    r_lo = math.floor(lo / row_size)
    r_hi = math.floor(hi / row_size)
    row_indices = list(range(r_lo, r_hi + 1))
    row_counts = {row: 0.0 for row in row_indices}
    for _, bar in df.iterrows():
        bar_r_lo = math.floor(float(bar["low"]) / row_size)
        bar_r_hi = math.floor(float(bar["high"]) / row_size)
        for row in range(bar_r_lo, bar_r_hi + 1):
            if row in row_counts:
                row_counts[row] += 1.0

    session_midpoint = (lo + hi) / 2.0
    max_count = max(row_counts.values()) if row_counts else 0.0
    poc_candidates = [row for row, count in row_counts.items() if count == max_count]
    poc_row = min(poc_candidates, key=lambda row: (abs((row + 0.5) * row_size - session_midpoint), row))
    poc = (poc_row + 0.5) * row_size

    total_tpo = float(sum(row_counts.values()))
    target_tpo = total_tpo * 0.70
    included_rows = {poc_row}
    cumulative = float(row_counts[poc_row])
    upper_row, lower_row = poc_row + 1, poc_row - 1

    # Expand the 70% value area one row at a time, comparing the immediately
    # adjacent upper and lower row counts at each step.
    while cumulative < target_tpo and (upper_row <= r_hi or lower_row >= r_lo):
        upper_count = row_counts.get(upper_row, -1.0)
        lower_count = row_counts.get(lower_row, -1.0)
        if upper_count < 0 and lower_count < 0:
            break
        if upper_count > lower_count:
            chosen_row = upper_row
            upper_row += 1
        elif lower_count > upper_count:
            chosen_row = lower_row
            lower_row -= 1
        else:
            upper_distance = (
                abs((upper_row + 0.5) * row_size - session_midpoint)
                if upper_count >= 0 else float("inf")
            )
            lower_distance = (
                abs((lower_row + 0.5) * row_size - session_midpoint)
                if lower_count >= 0 else float("inf")
            )
            if upper_distance < lower_distance:
                chosen_row = upper_row
                upper_row += 1
            else:
                chosen_row = lower_row
                lower_row -= 1
        included_rows.add(chosen_row)
        cumulative += float(row_counts[chosen_row])

    vah = (max(included_rows) + 0.5) * row_size
    val = (min(included_rows) + 0.5) * row_size
    tpo = pd.Series(
        {((row + 0.5) * row_size): count for row, count in row_counts.items()},
        dtype=float,
    )

    sh, sl = float(df["high"].max()), float(df["low"].min())
    closes = pd.to_numeric(df["close"], errors="coerce").dropna().reset_index(drop=True)
    if len(closes) < 2:
        return None
    c_last = float(closes.iloc[-1])
    c_prev = float(closes.iloc[-2])

    if prior_amt:
        p_vah = float(prior_amt.get("vah", ibh))
        p_val = float(prior_amt.get("val", ibl))
        p_poc = float(prior_amt.get("poc", (p_vah + p_val) / 2.0))
    else:
        p_vah, p_val = ibh, ibl
        p_poc = (p_vah + p_val) / 2.0

    # Acceptance requires two consecutive completed closes beyond prior value.
    accept_up = len(closes) >= 2 and bool((closes.iloc[-2:] > p_vah).all())
    accept_dn = len(closes) >= 2 and bool((closes.iloc[-2:] < p_val).all())
    dpoc_up = poc > p_vah
    dpoc_dn = poc < p_val

    # Inter-bar overlap ratio: overlap divided by the smaller of the two
    # adjacent bar ranges, bounded to [0, 1].
    ovr_values = []
    start_ovr = max(1, len(df) - 4)
    for idx in range(start_ovr, len(df)):
        prev_bar, curr_bar = df.iloc[idx - 1], df.iloc[idx]
        overlap = max(
            0.0,
            min(float(prev_bar["high"]), float(curr_bar["high"]))
            - max(float(prev_bar["low"]), float(curr_bar["low"])),
        )
        prev_range = max(float(prev_bar["high"]) - float(prev_bar["low"]), 0.0)
        curr_range = max(float(curr_bar["high"]) - float(curr_bar["low"]), 0.0)
        denom = min(prev_range, curr_range)
        ovr_values.append(min(overlap / denom, 1.0) if denom > 0 else 0.0)
    med_ovr_4 = float(np.median(ovr_values)) if ovr_values else 0.0

    # One-timeframing across the latest two bar-to-bar transitions.
    otf_dir = 0
    if len(df) >= 3:
        last_three = df.iloc[-3:].reset_index(drop=True)
        up_steps = all(
            float(last_three.iloc[i]["high"]) > float(last_three.iloc[i - 1]["high"])
            and float(last_three.iloc[i]["low"]) > float(last_three.iloc[i - 1]["low"])
            for i in (1, 2)
        )
        down_steps = all(
            float(last_three.iloc[i]["high"]) < float(last_three.iloc[i - 1]["high"])
            and float(last_three.iloc[i]["low"]) < float(last_three.iloc[i - 1]["low"])
            for i in (1, 2)
        )
        otf_dir = 1 if up_steps else (-1 if down_steps else 0)
    otf_label = "Up OTF" if otf_dir == 1 else ("Down OTF" if otf_dir == -1 else "2-Way")

    # The elapsed second half must have closes on both sides of developing POC.
    second_half = df.iloc[len(df) // 2:]
    second_half_closes = pd.to_numeric(second_half["close"], errors="coerce").dropna()
    interleaved = bool(
        (second_half_closes > poc).any() and (second_half_closes < poc).any()
    )

    # Count distinct local swing probes near the session extreme that close
    # back inside. Nearby consecutive probes are treated as one swing.
    rejection_tolerance = 0.15 * ib_med_20
    top_candidates, bot_candidates = [], []
    for idx in range(len(df)):
        bar = df.iloc[idx]
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])
        is_swing_high = (
            (idx == 0 or high >= float(df.iloc[idx - 1]["high"]))
            and (idx == len(df) - 1 or high >= float(df.iloc[idx + 1]["high"]))
        )
        is_swing_low = (
            (idx == 0 or low <= float(df.iloc[idx - 1]["low"]))
            and (idx == len(df) - 1 or low <= float(df.iloc[idx + 1]["low"]))
        )
        if high >= sh - rejection_tolerance and is_swing_high and close < high:
            top_candidates.append(idx)
        if low <= sl + rejection_tolerance and is_swing_low and close > low:
            bot_candidates.append(idx)

    def _distinct_swings(indices):
        distinct = []
        for idx in indices:
            if not distinct or idx - distinct[-1] > 1:
                distinct.append(idx)
        return len(distinct)

    rej_top = _distinct_swings(top_candidates)
    rej_bot = _distinct_swings(bot_candidates)

    # Track the most recent accepted excursion sequentially. A newer
    # opposite-side acceptance supersedes the earlier event.
    last_accept_dir = 0
    last_accept_idx = None
    for idx in range(3, len(closes)):
        if closes.iloc[idx - 1] > p_vah and closes.iloc[idx] > p_vah:
            last_accept_dir = 1
            last_accept_idx = idx
        elif closes.iloc[idx - 1] < p_val and closes.iloc[idx] < p_val:
            last_accept_dir = -1
            last_accept_idx = idx

    in_prior_value = p_val <= c_last <= p_vah
    failed_auction = bool(
        last_accept_idx is not None
        and last_accept_idx < len(closes) - 1
        and in_prior_value
        and (
            (last_accept_dir == 1 and c_last < p_poc)
            or (last_accept_dir == -1 and c_last > p_poc)
        )
    )
    failed_auction_dir = (
        "Bearish Reversal" if failed_auction and last_accept_dir == 1
        else "Bullish Reversal" if failed_auction and last_accept_dir == -1
        else ""
    )

    # Rebuild the pre-acceptance developing POC using the same TPO row
    # construction and tie-break rule as the current session profile.
    prior_session_poc = None
    if last_accept_idx is not None and last_accept_idx >= 2:
        prior_bars = df.iloc[:last_accept_idx]
        prior_lo = float(prior_bars["low"].min())
        prior_hi = float(prior_bars["high"].max())
        prior_counts = {}
        for _, prior_bar in prior_bars.iterrows():
            b_lo = math.floor(float(prior_bar["low"]) / row_size)
            b_hi = math.floor(float(prior_bar["high"]) / row_size)
            for row in range(b_lo, b_hi + 1):
                prior_counts[row] = prior_counts.get(row, 0.0) + 1.0
        if prior_counts:
            prior_mid = (prior_lo + prior_hi) / 2.0
            prior_max = max(prior_counts.values())
            prior_candidates = [
                row for row, count in prior_counts.items() if count == prior_max
            ]
            prior_row = min(
                prior_candidates,
                key=lambda row: (abs((row + 0.5) * row_size - prior_mid), row),
            )
            prior_session_poc = (prior_row + 0.5) * row_size

    fresh_dpoc_up = bool(
        accept_up and (poc > p_vah)
        and (prior_session_poc is None or poc > prior_session_poc)
    )
    fresh_dpoc_dn = bool(
        accept_dn and (poc < p_val)
        and (prior_session_poc is None or poc < prior_session_poc)
    )
    dpoc_up = poc > p_vah
    dpoc_dn = poc < p_val
    confirmed_imbalance = (
        accept_up and (fresh_dpoc_up or (med_ovr_4 < 0.50 and otf_dir == 1))
    ) or (
        accept_dn and (fresh_dpoc_dn or (med_ovr_4 < 0.50 and otf_dir == -1))
    )
    stale_dpoc = bool(
        (accept_up and dpoc_up and not fresh_dpoc_up
         and not (med_ovr_4 < 0.50 and otf_dir == 1))
        or
        (accept_dn and dpoc_dn and not fresh_dpoc_dn
         and not (med_ovr_4 < 0.50 and otf_dir == -1))
    )

    # Latest-bar boundary rejection is a diagnostic only; it never changes
    # the five core AMT state titles.
    last_bar = df.iloc[-1]
    last_high = float(last_bar["high"])
    last_low = float(last_bar["low"])
    rejected_probe = ""
    if last_high > p_vah and c_last <= p_vah and not accept_up:
        rejected_probe = "Rejected Upside Probe"
    elif last_low < p_val and c_last >= p_val and not accept_dn:
        rejected_probe = "Rejected Downside Probe"

    bar_range = max(last_high - last_low, 0.0)
    clv = (c_last - last_low) / max(bar_range, float(tick))
    bar_atr = bar_range / max(atr_20, float(tick))

    # Two-bar OI participation descriptor. Missing, zero, or unavailable
    # observations are descriptive only and do not gate AMT classification.
    oi_2bar = np.nan
    px_2bar = float(c_last - float(closes.iloc[-2]))
    if "futures_oi" in df.columns and len(df) >= 3:
        oi_values = pd.to_numeric(df["futures_oi"].iloc[[-1, -3]], errors="coerce")
        missing_flags = (
            df["oi_is_missing"].iloc[[-1, -3]].astype(bool).any()
            if "oi_is_missing" in df.columns else False
        )
        if oi_values.notna().all() and not missing_flags:
            oi_2bar = float(oi_values.iloc[-1] - oi_values.iloc[0])
    oi_participation = (
        "New Positioning" if pd.notna(oi_2bar) and oi_2bar > 0
        else "Position Unwinding" if pd.notna(oi_2bar) and oi_2bar < 0
        else "Participation Unavailable"
    )

    # Chronological session memory: confirmation persists across later trend
    # legs, but any close back inside prior value (or a failed auction) clears it.
    session_confirmed_dir = 0
    chronological_accept_dir = 0
    for idx in range(3, len(closes)):
        hist_prev = float(closes.iloc[idx - 1])
        hist_close = float(closes.iloc[idx])
        hist_accept_up = hist_prev > p_vah and hist_close > p_vah
        hist_accept_dn = hist_prev < p_val and hist_close < p_val
        hist_in_value = p_val <= hist_close <= p_vah

        hist_failed = bool(
            hist_in_value
            and (
                (chronological_accept_dir == 1 and hist_close < p_poc)
                or (chronological_accept_dir == -1 and hist_close > p_poc)
            )
        )
        if hist_failed or hist_in_value or failed_auction:
            session_confirmed_dir = 0

        if hist_accept_up:
            if chronological_accept_dir == -1:
                session_confirmed_dir = 0
            chronological_accept_dir = 1
            if poc > p_vah or (med_ovr_4 < 0.50 and otf_dir == 1):
                session_confirmed_dir = 1
        elif hist_accept_dn:
            if chronological_accept_dir == 1:
                session_confirmed_dir = 0
            chronological_accept_dir = -1
            if poc < p_val or (med_ovr_4 < 0.50 and otf_dir == -1):
                session_confirmed_dir = -1

    if failed_auction or in_prior_value:
        session_confirmed_dir = 0

    if failed_auction:
        main_st = "Failed Auction (Trap)"
        sub_st = (
            f"Most recent accepted excursion failed; price re-entered value "
            f"through prior POC ({failed_auction_dir})"
        )
    elif (
        not failed_auction and session_confirmed_dir == -1 and accept_dn
    ):
        if c_last > c_prev and pd.notna(oi_2bar) and oi_2bar < 0:
            main_st = "Confirmed Trend — Pullback"
            sub_st = "Established DOWN trend; latest bar is a counter-trend bounce with OI contraction"
        else:
            main_st = "Confirmed Imbalance (Trend)"
            sub_st = "Established DOWN trend; accepted downside continuation / resumption"
    elif (
        not failed_auction and session_confirmed_dir == 1 and accept_up
    ):
        if c_last < c_prev and pd.notna(oi_2bar) and oi_2bar < 0:
            main_st = "Confirmed Trend — Pullback"
            sub_st = "Established UP trend; latest bar is a counter-trend dip with OI contraction"
        else:
            main_st = "Confirmed Imbalance (Trend)"
            sub_st = "Established UP trend; accepted upside continuation / resumption"
    elif confirmed_imbalance:
        main_st = "Confirmed Imbalance (Trend)"
        sub_st = "Two-close acceptance with fresh POC migration or low-overlap one-timeframing"
    elif accept_up or accept_dn:
        main_st = "Unconfirmed Breakout (Drift)"
        sub_st = "Two-close acceptance outside prior value without fresh imbalance confirmation"
    elif (
        (sh <= p_vah and sl >= p_val) or (sh <= ibh and sl >= ibl)
    ) and interleaved and rej_top >= 1 and rej_bot >= 1:
        main_st = "Inside Balance (Rotational)"
        sub_st = "Range contained within prior value / Initial Balance with two-sided rejection"
    else:
        main_st = "Wide / Contested Range"
        sub_st = "Rotational or expanding multi-swing auction; no confirmed directional control"

    diagnostic_parts = [f"OVR {med_ovr_4:.0%}", otf_label]
    if stale_dpoc:
        diagnostic_parts.append("Stale dPOC")
    if rejected_probe:
        diagnostic_parts.append(rejected_probe)
    diagnostic_parts.extend((f"CLV {clv:.2f}", f"Range/ATR {bar_atr:.2f}"))
    diagnostic_parts.append(oi_participation)
    sub_st = f"{sub_st} | " + " | ".join(diagnostic_parts)

    main_st_display = main_st
    if main_st == "Failed Auction (Trap)":
        main_st_display = f"{main_st} — {failed_auction_dir}"
    elif main_st == "Confirmed Trend — Pullback":
        main_st_display = (
            "Confirmed Trend — Pullback (UP)" if session_confirmed_dir == 1
            else "Confirmed Trend — Pullback (DOWN)"
        )
    elif main_st in ("Confirmed Imbalance (Trend)", "Confirmed Trend — Pullback", "Unconfirmed Breakout (Drift)"):
        if accept_up:
            main_st_display = f"{main_st} — UP"
        elif accept_dn:
            main_st_display = f"{main_st} — DOWN"

    return {
        "val": val,
        "poc": poc,
        "vah": vah,
        "ibl": ibl,
        "ibh": ibh,
        "day_hi": sh,
        "day_lo": sl,
        "main_st": main_st,
        "main_st_display": main_st_display,
        "sub_st": sub_st,
        "close": c_last,
        "tpo": tpo,
        "ib_med_20": ib_med_20,
        "atr_20": atr_20,
        "bin_width": bin_width,
        "med_ovr_4": med_ovr_4,
        "otf_dir": otf_dir,
        "otf_label": otf_label,
        "accept_up": accept_up,
        "accept_dn": accept_dn,
        "last_accept_dir": last_accept_dir,
        "last_accept_idx": last_accept_idx,
        "failed_auction_dir": failed_auction_dir,
        "prior_session_poc": prior_session_poc,
        "fresh_dpoc_up": fresh_dpoc_up,
        "fresh_dpoc_dn": fresh_dpoc_dn,
        "stale_dpoc": stale_dpoc,
        "poc_up": dpoc_up,
        "poc_dn": dpoc_dn,
        "rejected_probe": rejected_probe,
        "clv": clv,
        "bar_atr": bar_atr,
        "oi_2bar": oi_2bar,
        "px_2bar": px_2bar,
        "oi_participation": oi_participation,
        "interleaved": interleaved,
        "rej_top": rej_top,
        "rej_bot": rej_bot,
    }


def draw_profile(fig, amt, xp, side="left", title="Profile", y_span=1000.0):
    if not amt:
        return
    tpo, mx, bw = amt.get("tpo"), max(float(amt.get("tpo").max()), 1.0), 0.042
    x0, x1 = (xp, xp + bw) if side == "left" else (xp - bw, xp)
    fill, brd = ("rgba(100,149,237,0.12)", "#6495ed") if side == "left" else ("rgba(255,179,0,0.12)", "#ffb300")
    fig.add_shape(
        type="rect", xref="paper", yref="y1", x0=x0, x1=x1,
        y0=amt.get("val"), y1=amt.get("vah"),
        fillcolor=fill, line=dict(color=brd, width=0.8),
    )
    for p, cnt in tpo.items():
        if cnt <= 0:
            continue
        w = (cnt / mx) * bw
        bx0, bx1 = (xp, xp + w) if side == "left" else (xp - w, xp)
        ispoc = abs(p - amt.get("poc")) < 1e-6
        col = "#ffd54f" if ispoc else (brd if amt.get("val") <= p <= amt.get("vah") else "rgba(180,180,180,0.25)")
        fig.add_shape(
            type="line", xref="paper", yref="y1", x0=bx0, x1=bx1,
            y0=p, y1=p, line=dict(color=col, width=3 if ispoc else 1.5),
        )
    min_gap = y_span * 0.048
    y_vah, y_poc, y_val = amt.get("vah"), amt.get("poc"), amt.get("val")
    if abs(y_vah - y_poc) < min_gap:
        y_vah = y_poc + min_gap
    if abs(y_poc - y_val) < min_gap:
        y_val = y_poc - min_gap
    xanchor = "left" if side == "left" else "right"
    label_x = (xp + bw + 0.008) if side == "left" else (xp - bw - 0.008)
    prefix = "p" if side == "left" else "d"
    for txt, y_pos, col in (
        (f"{prefix}VAH {amt.get('vah'):,.1f}", y_vah, "#ef5350"),
        (f"{prefix}POC {amt.get('poc'):,.1f}", y_poc, "#ffd54f"),
        (f"{prefix}VAL {amt.get('val'):,.1f}", y_val, "#26a69a"),
    ):
        fig.add_annotation(
            xref="paper", yref="y1", x=label_x, y=y_pos,
            text=f"<b>{txt}</b>", showarrow=False, xanchor=xanchor,
            font=dict(size=10, color=col), bgcolor="rgba(15,18,24,0.85)",
        )
    fig.add_annotation(
        xref="paper", yref="paper",
        x=(xp + bw / 2) if side == "left" else (xp - bw / 2),
        y=1.03, text=f"<b>{title}</b>", showarrow=False,
        font=dict(size=11, color=brd),
    )


def _finite_number(value):
    """Return a finite float, or None for missing/non-numeric values."""
    try:
        value = float(value)
        return value if np.isfinite(value) else None
    except (TypeError, ValueError):
        return None



@st.cache_data(ttl=60)
def load_session_options_history(asset, expiry, session_start_utc, effective_as_of_ts):
    """Load one expiry's session option history in one read-only batch."""
    if asset == "BTCUSD":
        table, oi_col, side_col, iv_expr = (
            "options_oi.btc_chain_snapshots", "oi_btc", "contract_type", "mark_iv::float"
        )
    elif asset == "XAUTUSD":
        table, oi_col, side_col, iv_expr = (
            "options_oi.xaut_chain_snapshots", "oi_contracts", "option_type",
            "implied_volatility::float"
        )
    else:
        table, oi_col, side_col, iv_expr = (
            "options_oi.nifty_chain_snapshots", "open_interest", "option_type",
            "COALESCE(implied_volatility,0)::float"
        )

    greek_cols = (
        "NULL::float AS gamma, NULL::float AS delta"
        if asset == "NIFTY 50" else "gamma::float AS gamma, delta::float AS delta"
    )
    query = f"""
        SELECT snapshot_ts, expiry_date, expiry_ts,
               {side_col} AS side, strike_price::float AS strike,
               {oi_col}::float AS oi, {iv_expr} AS iv,
               {greek_cols},
               last_price::float AS ltp, spot_price::float AS spot
        FROM {table}
        WHERE snapshot_ts >= %s
          AND snapshot_ts <= %s
          AND expiry_date = %s
        ORDER BY snapshot_ts ASC, strike_price ASC
    """
    start_ts = pd.to_datetime(session_start_utc, utc=True) - pd.Timedelta(minutes=45)
    end_ts = pd.to_datetime(effective_as_of_ts, utc=True) + pd.Timedelta(minutes=10)
    try:
        with closing(psycopg2.connect(AIVEN_URL)) as conn:
            history = pd.read_sql(
                query, conn,
                params=(start_ts, end_ts, expiry),
            )
    except Exception as exc:
        st.caption(f"Historical options unavailable: {type(exc).__name__}")
        return pd.DataFrame()

    if history.empty:
        return history

    history["snapshot_ts"] = pd.to_datetime(history["snapshot_ts"], utc=True, errors="coerce")
    history["side"] = history["side"].replace({
        "call_options": "CE", "put_options": "PE", "C": "CE", "P": "PE"
    })
    for col in ("strike", "oi", "iv", "gamma", "delta", "spot", "ltp"):
        history[col] = pd.to_numeric(history[col], errors="coerce")
    history = history.dropna(subset=["snapshot_ts", "strike", "oi", "iv", "spot"])
    history = history.replace([np.inf, -np.inf], np.nan)

    # Match load_two_snapshots(): percentage IV feeds are normalized per snapshot.
    for snap_ts, snap_rows in history.groupby("snapshot_ts"):
        positive_iv = snap_rows.loc[snap_rows["iv"] > 0, "iv"]
        if not positive_iv.empty and float(positive_iv.median()) > 3.0:
            history.loc[snap_rows.index, "iv"] = history.loc[snap_rows.index, "iv"] / 100.0

    if asset == "NIFTY 50":
        greeks = []
        for row in history.itertuples(index=False):
            expiry_ts = pd.to_datetime(row.expiry_ts, utc=True, errors="coerce")
            t_yrs = (
                max((expiry_ts - row.snapshot_ts).total_seconds() / (365.0 * 86400.0), 1e-5)
                if pd.notna(expiry_ts) else 1e-5
            )
            greeks.append(bs_full_greeks(row.spot, row.strike, t_yrs, row.iv, row.side))
        history["delta"] = [g[0] for g in greeks]
        history["gamma"] = [g[1] for g in greeks]

    return history


def _session_options_metrics(snapshot_rows, bar_close_ts, price_history, asset):
    """Calculate point-in-time Card 4/5 metrics for one already-selected snapshot."""
    rows = snapshot_rows.copy()
    rows = rows[
        rows["gamma"].notna() & np.isfinite(rows["gamma"]) & (rows["gamma"] != 0)
        & rows["iv"].notna() & np.isfinite(rows["iv"]) & (rows["iv"] > 1e-4)
        & rows["oi"].notna() & np.isfinite(rows["oi"]) & (rows["oi"] >= 0)
    ].copy()
    if rows.empty:
        return None

    spot = _finite_number(rows["spot"].iloc[0])
    if spot is None or spot <= 0:
        return None
    rows["abs_gamma_oi"] = (rows["gamma"] * rows["oi"]).abs()
    calls, puts = rows[rows["side"] == "CE"], rows[rows["side"] == "PE"]
    call_wall = (
        _finite_number(calls.loc[calls["abs_gamma_oi"].idxmax(), "strike"])
        if not calls.empty else None
    )
    put_wall = (
        _finite_number(puts.loc[puts["abs_gamma_oi"].idxmax(), "strike"])
        if not puts.empty else None
    )
    call_gamma = float((calls["gamma"] * calls["oi"]).sum()) if not calls.empty else 0.0
    put_gamma = float((puts["gamma"] * puts["oi"]).sum()) if not puts.empty else 0.0
    cp_gamma = call_gamma / put_gamma if put_gamma > 0 else None

    atm_rows = rows.iloc[(rows["strike"] - spot).abs().argsort()[:2]]
    atm_iv = float(atm_rows["iv"].mean() * 100.0) if not atm_rows.empty else np.nan

    put_delta = rows[
        (rows["side"] == "PE") & rows["delta"].notna() & (rows["delta"] < 0)
    ]
    call_delta = rows[
        (rows["side"] == "CE") & rows["delta"].notna() & (rows["delta"] > 0)
    ]
    put_25_iv = (
        float(put_delta.iloc[(put_delta["delta"] + 0.25).abs().argsort()[:1]]["iv"].iloc[0] * 100.0)
        if not put_delta.empty else None
    )
    call_25_iv = (
        float(call_delta.iloc[(call_delta["delta"] - 0.25).abs().argsort()[:1]]["iv"].iloc[0] * 100.0)
        if not call_delta.empty else None
    )
    skew_25d = put_25_iv - call_25_iv if put_25_iv is not None and call_25_iv is not None else None

    expiry_ts = pd.to_datetime(rows["expiry_ts"].iloc[0], utc=True, errors="coerce")
    bar_hrs = 0.25 if asset == "NIFTY 50" else 0.5
    if pd.notna(expiry_ts):
        snapshot_ts = pd.to_datetime(rows["snapshot_ts"].iloc[0], utc=True)
        effective_hrs = max((expiry_ts - snapshot_ts).total_seconds() / 3600.0, 0.0)
        if asset == "NIFTY 50":
            effective_hrs *= 6.25 / 24.0
        max_len = max(len(price_history) - 1, 1)
        n_bars = int(np.clip(max(3, round(effective_hrs / bar_hrs)), 3, max_len))
        closes = pd.to_numeric(price_history["close"], errors="coerce")
        log_rets = np.log(closes / closes.shift(1)).dropna().tail(n_bars)
        bars_per_year = (252.0 * 6.25 / bar_hrs) if asset == "NIFTY 50" else (365.0 * 24.0 / bar_hrs)
        rv_pct = float(log_rets.std() * math.sqrt(bars_per_year) * 100.0) if len(log_rets) >= 3 else np.nan
    else:
        rv_pct = np.nan

    iv_diff_pct = atm_iv - rv_pct if np.isfinite(atm_iv) and np.isfinite(rv_pct) else None
    return {
        "call_wall": call_wall, "put_wall": put_wall, "cp_gamma": cp_gamma,
        "atm_iv": atm_iv, "iv_diff_pct": iv_diff_pct, "skew_25d": skew_25d,
    }


def _snapshot_wall_summary(snapshot_df):
    """Return separate GEX and OI walls from one already-loaded expiry snapshot."""
    if snapshot_df is None or snapshot_df.empty:
        return {"call_gex": None, "put_gex": None, "call_oi": None, "put_oi": None}
    rows = snapshot_df.copy()
    rows["strike"] = pd.to_numeric(rows.get("strike"), errors="coerce")
    rows["oi"] = pd.to_numeric(rows.get("oi"), errors="coerce")
    rows = rows.dropna(subset=["strike", "oi"])
    rows = rows[np.isfinite(rows["strike"]) & np.isfinite(rows["oi"]) & (rows["oi"] >= 0)]
    out = {"call_gex": None, "put_gex": None, "call_oi": None, "put_oi": None}
    for side, prefix in (("CE", "call"), ("PE", "put")):
        side_rows = rows[rows.get("side") == side].copy()
        if not side_rows.empty:
            oi_idx = side_rows["oi"].idxmax()
            out[f"{prefix}_oi"] = _finite_number(side_rows.loc[oi_idx, "strike"])
        greeks = valid_gex_rows(side_rows)
        if not greeks.empty:
            spot = _finite_number(greeks.get("spot").iloc[0])
            if spot is not None:
                greeks["gross_gex"] = (
                    pd.to_numeric(greeks.get("oi"), errors="coerce")
                    * pd.to_numeric(greeks.get("gamma"), errors="coerce")
                    * spot
                )
                greeks = greeks.replace([np.inf, -np.inf], np.nan).dropna(subset=["gross_gex", "strike"])
                if not greeks.empty:
                    gex_idx = greeks["gross_gex"].idxmax()
                    out[f"{prefix}_gex"] = _finite_number(greeks.loc[gex_idx, "strike"])
    return out


def render_options_shift_tracker(
    curr_snapshot,
    prev_snapshot,
    expiry,
    asset,
    as_of_cutoff_utc=None,
    curr_amt=None,
    prev_bar_amt=None,
):
    """Read-only comparison of adjacent AMT bars and loaded option snapshots."""
    st.markdown(
        f"#### 30-Minute Shift Tracker (Bar-over-Bar Memory) — {asset} ({expiry})"
    )

    # Section A — Developing Value Area Memory. This remains available even
    # when option snapshots are missing or fail the freshness checks below.
    if curr_amt is not None and prev_bar_amt is not None:
        st.caption(
            "**Value Area Memory:** "
            f"{prev_bar_amt.get('main_st_display', 'N/A')} → "
            f"{curr_amt.get('main_st_display', 'N/A')}"
        )

        value_area_rows = []
        for label, key in (
            ("Developing VAH (dVAH)", "vah"),
            ("Developing POC (dPOC)", "poc"),
            ("Developing VAL (dVAL)", "val"),
        ):
            previous = _finite_number(prev_bar_amt.get(key))
            current = _finite_number(curr_amt.get(key))
            if previous is not None and current is not None:
                diff = current - previous
                if diff > 0:
                    shift = f"{diff:+,.1f} ↑"
                elif diff < 0:
                    shift = f"{diff:+,.1f} ↓"
                else:
                    shift = "0.0 (Unchanged)"
            else:
                shift = "—"

            value_area_rows.append({
                "Value Area Level": label,
                "Previous Bar": f"{previous:,.1f}" if previous is not None else "n/a",
                "Current Bar": f"{current:,.1f}" if current is not None else "n/a",
                "1-Bar Shift": shift,
            })

        st.dataframe(
            pd.DataFrame(value_area_rows),
            use_container_width=True,
            hide_index=True,
        )

    # Section B — Snapshot Header & Wall Migration.
    if curr_snapshot is None or curr_snapshot.empty or prev_snapshot is None or prev_snapshot.empty:
        st.caption("Unavailable: two comparable option snapshots are not available.")
        return

    try:
        curr_ts_values = pd.to_datetime(
            curr_snapshot.get("snapshot_ts"), utc=True
        ).dropna().unique()
        prev_ts_values = pd.to_datetime(
            prev_snapshot.get("snapshot_ts"), utc=True
        ).dropna().unique()
        if len(curr_ts_values) != 1 or len(prev_ts_values) != 1:
            st.caption("Unavailable: snapshot timestamps are missing or ambiguous.")
            return

        curr_ts = pd.Timestamp(curr_ts_values[0])
        prev_ts = pd.Timestamp(prev_ts_values[0])
        elapsed_min = (curr_ts - prev_ts).total_seconds() / 60.0
        reference_ts = (
            pd.to_datetime(as_of_cutoff_utc, utc=True)
            if as_of_cutoff_utc is not None
            else pd.Timestamp.now(tz="UTC")
        )
        age_min = (reference_ts - curr_ts).total_seconds() / 60.0

        curr_exp = curr_snapshot[curr_snapshot.get("expiry_date") == expiry].copy()
        prev_exp = prev_snapshot[prev_snapshot.get("expiry_date") == expiry].copy()
        if curr_exp.empty or prev_exp.empty:
            st.caption(
                "Unavailable: selected expiry is not present in both snapshots (expiry mismatch)."
            )
            return

        if elapsed_min <= 0 or elapsed_min > 45 or age_min > 45:
            st.caption(
                f"Unavailable: stale or invalid comparison | current age {age_min:.1f}m | "
                f"snapshot interval {elapsed_min:.1f}m."
            )
            return

        curr_exp = curr_exp.drop_duplicates(["strike", "side"], keep="last")
        prev_exp = prev_exp.drop_duplicates(["strike", "side"], keep="last")
        cw = _snapshot_wall_summary(curr_exp)
        pw = _snapshot_wall_summary(prev_exp)
        c_ist = curr_ts.tz_convert("Asia/Kolkata")
        p_ist = prev_ts.tz_convert("Asia/Kolkata")

        p_spot = (
            _finite_number(prev_exp["spot"].dropna().iloc[0])
            if "spot" in prev_exp and not prev_exp["spot"].dropna().empty
            else None
        )
        c_spot = (
            _finite_number(curr_exp["spot"].dropna().iloc[0])
            if "spot" in curr_exp and not curr_exp["spot"].dropna().empty
            else None
        )
        if p_spot is not None and c_spot is not None:
            spot_diff = c_spot - p_spot
            spot_text = f"{p_spot:,.2f} → {c_spot:,.2f} ({spot_diff:+,.2f})"
        else:
            spot_text = "n/a"

        st.caption(
            f"Options Memory: {p_ist:%H:%M:%S} IST → {c_ist:%H:%M:%S} IST "
            f"| Spot: {spot_text} | Actual elapsed: {elapsed_min:.1f} minutes "
            f"| Current snapshot age: {age_min:.1f} minutes"
        )

        wall_rows = []
        for label, key in (
            ("Call Gamma Proxy Wall", "call_gex"),
            ("Put Gamma Proxy Wall", "put_gex"),
            ("Max Call OI Wall", "call_oi"),
            ("Max Put OI Wall", "put_oi"),
        ):
            old, new = pw[key], cw[key]
            if old is not None and new is not None:
                diff = new - old
                if diff > 0:
                    migration = f"{diff:+,.0f} pts ↑"
                elif diff < 0:
                    migration = f"{diff:+,.0f} pts ↓"
                else:
                    migration = "Unchanged"
            else:
                migration = "—"

            wall_rows.append({
                "Wall": label,
                "Previous Strike": f"{old:,.0f}" if old is not None else "n/a",
                "Current Strike": f"{new:,.0f}" if new is not None else "n/a",
                "Migration": migration,
            })
        st.dataframe(pd.DataFrame(wall_rows), use_container_width=True, hide_index=True)

        # Shared comparable strike/side pairing and Taylor residual calculation.
        paired = compute_paired_option_metrics(curr_exp, prev_exp, elapsed_min)

        # Section C — Strike-Level Heuristic OI + Premium Shifts.
        if not paired.empty:
            paired = paired[paired["oi_change"] != 0].copy()
        if paired.empty:
            st.caption(
                "No matched strikes with non-zero OI change and valid residual dV; "
                "missing observations excluded."
            )
        else:
            st.caption(
                "Heuristic OI + model-adjusted premium residual across matched strikes "
                "(not observed aggressor trade flow)."
            )
            paired["abs_oi_change"] = paired["oi_change"].abs()
            paired = paired.sort_values("abs_oi_change", ascending=False).head(10).copy()

            def _flow_read(row):
                is_put = row["side"] == "PE"
                oi_change = row["oi_change"]
                residual = row["residual_dV"]
                if oi_change > 0 and residual < -0.05:
                    return "Put OI Build + Soft Premium (Writing Proxy)" if is_put else "Call OI Build + Soft Premium (Writing Proxy)"
                if oi_change > 0 and residual > 0.05:
                    return "Put OI Build + Firm Premium (Buying Proxy)" if is_put else "Call OI Build + Firm Premium (Buying Proxy)"
                if oi_change < 0 and residual < -0.05:
                    return "Put Unwinding" if is_put else "Call Unwinding"
                if oi_change < 0 and residual > 0.05:
                    return "Put Covering" if is_put else "Call Covering"
                return "Neutral / Balanced"

            paired["Flow Read"] = paired.apply(_flow_read, axis=1)
            display = pd.DataFrame({
                "Strike": paired["strike"],
                "Side": paired["side"],
                "Prev OI": paired["p_oi"],
                "Curr OI": paired["c_oi"],
                "OI Δ": paired["oi_change"],
                "LTP Δ": paired["c_ltp"] - paired["p_ltp"],
                "Residual dV": paired["residual_dV"],
                "Flow Read": paired["Flow Read"],
            })
            for col in ("Strike", "Prev OI", "Curr OI", "OI Δ"):
                display[col] = display[col].round(0)
            display["LTP Δ"] = display["LTP Δ"].round(2)
            display["Residual dV"] = display["Residual dV"].round(4)

            def _flow_read_style(value):
                if value in (
                    "Put OI Build + Soft Premium (Writing Proxy)",
                    "Call OI Build + Firm Premium (Buying Proxy)",
                    "Call Covering",
                ):
                    return "color: #00e676; font-weight: 600;"
                if value in (
                    "Call OI Build + Soft Premium (Writing Proxy)",
                    "Put OI Build + Firm Premium (Buying Proxy)",
                    "Put Unwinding",
                ):
                    return "color: #ef5350; font-weight: 600;"
                return "color: #cbd5e1;"

            st.dataframe(
                display.style.map(_flow_read_style, subset=["Flow Read"]),
                use_container_width=True,
                hide_index=True,
            )
    except Exception as exc:
        st.caption(
            f"Unavailable: tracker could not validate this snapshot pair ({type(exc).__name__})."
        )


def render_card(col, title, main_txt, sub_txt, accent="#64748b"):
    html = f"""
    <div style="border-left: 4px solid {accent}; padding: 0.65rem 0.75rem; margin-bottom: 0.5rem; background-color: #0f172a; border-radius: 4px; min-height: 172px; box-sizing: border-box; display: flex; flex-direction: column; justify-content: flex-start;">
        <div style="font-size: 0.72rem; color: #94a3b8; margin-bottom: 0.35rem; letter-spacing: 0.02em;">{title}</div>
        <div style="font-size: 1.0rem; font-weight: 700; color: {accent}; margin-bottom: 0.35rem; line-height: 1.25;">{main_txt}</div>
        <div style="font-size: 0.75rem; color: #cbd5e1; line-height: 1.35;">{sub_txt}</div>
    </div>
    """
    col.markdown(html, unsafe_allow_html=True)


c1, c2, c3, c4 = st.columns((4, 2, 2, 1))
c1.subheader("Market Structure Cockpit — Easy Plain-English View")
asset = c2.selectbox("Instrument", ("BTCUSD", "XAUTUSD", "NIFTY 50"), label_visibility="collapsed")
as_of_bar_slot = c3.empty()
if c4.button("Refresh Data"):
    st.cache_data.clear()
    st.rerun()

if asset in ("BTCUSD", "XAUTUSD"):
    tk, bar_hrs = (50.0 if asset == "BTCUSD" else 1.0), 0.5
    ib_bars = 2
    df = load_crypto(asset)
    if df.empty:
        st.error("No crypto data returned from database.")
        st.stop()

    df["utc_date"] = df.get("candle_time").dt.date
    latest_date = df.get("utc_date").max()
    full_today_cdf = df[df.get("utc_date") == latest_date].reset_index(drop=True)
    prev_date = latest_date - timedelta(days=1)
    prev_df = df[df.get("utc_date") == prev_date].reset_index(drop=True)

    # Never combine yesterday and today to manufacture a developing session.
    # calc_amt() returns None until at least four closed bars exist today.
    if len(prev_df) < 4:
        valid_prev_dates = [
            d for d in sorted(df["utc_date"].unique())
            if d < latest_date and (df["utc_date"] == d).sum() >= 4
        ]
        prev_df = (
            df[df["utc_date"] == valid_prev_dates[-1]].reset_index(drop=True)
            if valid_prev_dates else df.iloc[0:0].copy().reset_index(drop=True)
        )

    pamt_history = df[df["utc_date"] < prev_date]
    amt_history = df[df["utc_date"] < latest_date]
    pamt = calc_amt(
        prev_df,
        tk,
        ib_bars,
        history_df=pamt_history,
        crypto_session=True,
    )
else:
    tk, bar_hrs, ib_bars = 10.0, 0.25, 4
    df = load_nifty()
    if df.empty:
        st.error("No NIFTY data returned from database.")
        st.stop()
    df["d"] = df.get("ist_time").dt.date
    dts = sorted(df.get("d").unique())
    latest_date = dts[-1]
    full_today_cdf = df[df.get("d") == latest_date].reset_index(drop=True)
    pamt_history = df[df["d"] < dts[-2]] if len(dts) >= 2 else df.iloc[0:0]
    amt_history = df[df["d"] < latest_date]
    pamt = (
        calc_amt(
            df[df.get("d") == dts[-2]],
            tk,
            ib_bars,
            history_df=pamt_history,
            crypto_session=False,
        )
        if len(dts) >= 2
        else None
    )

# The selector is populated from the complete set of today's closed bars.
bar_minutes = 30 if asset in ("BTCUSD", "XAUTUSD") else 15
bar_choices = ["Latest Live"]
bar_choice_lookup = {}
for _, bar_row in full_today_cdf.iloc[::-1].iterrows():
    bar_start_utc = pd.to_datetime(bar_row.get("candle_time"), utc=True)
    bar_close_utc = bar_start_utc + pd.Timedelta(minutes=bar_minutes)
    bar_close_ist = bar_close_utc.tz_convert("Asia/Kolkata")
    label = f"{bar_close_ist:%H:%M} IST (Close {float(bar_row.get('close')):,.2f})"
    if label not in bar_choice_lookup:
        bar_choices.append(label)
        bar_choice_lookup[label] = (bar_start_utc, bar_close_utc, bar_close_ist)
selected_bar_label = as_of_bar_slot.selectbox(
    "As-Of Bar", bar_choices, index=0, key="as_of_bar", label_visibility="collapsed"
)
replay_mode = selected_bar_label != "Latest Live"
as_of_cutoff_utc = None
replay_bar_time_ist = None
if replay_mode:
    selected_bar_start_utc, selected_bar_close_utc, replay_bar_time_ist = bar_choice_lookup[selected_bar_label]
    as_of_cutoff_utc = selected_bar_close_utc + pd.Timedelta(minutes=10)
    cdf = full_today_cdf[
        pd.to_datetime(full_today_cdf.get("candle_time"), utc=True) <= selected_bar_start_utc
    ].reset_index(drop=True)
else:
    cdf = full_today_cdf.copy().reset_index(drop=True)

# Keep horizon-based price statistics inside the selected replay timestamp too.
if replay_mode:
    price_history_asof = df[
        pd.to_datetime(df.get("candle_time"), utc=True) <= selected_bar_start_utc
    ].copy()
else:
    price_history_asof = df

amt = calc_amt(
    cdf,
    tk,
    ib_bars,
    pamt,
    history_df=amt_history,
    crypto_session=asset in ("BTCUSD", "XAUTUSD"),
)

curr_opt, prev_opt, base_opt = load_two_snapshots(asset, as_of_cutoff_utc=as_of_cutoff_utc)
now_utc = pd.Timestamp.now(tz="UTC")
last_candle_close = pd.to_datetime(cdf.get("candle_time").iloc[-1], utc=True) + pd.Timedelta(
    minutes=30 if asset in ("BTCUSD", "XAUTUSD") else 15
)
candle_age_mins = max(0.0, (now_utc - last_candle_close).total_seconds() / 60.0)
opt_ts = pd.to_datetime(curr_opt.get("snapshot_ts").iloc.__getitem__(0), utc=True) if not curr_opt.empty else None
opt_age_min = (now_utc - opt_ts).total_seconds() / 60.0 if opt_ts is not None else 999.0
post_bar_mins = (opt_ts - last_candle_close).total_seconds() / 60.0 if opt_ts is not None and opt_ts > last_candle_close else None
data_ok = (candle_age_mins <= (35.0 if asset in ("BTCUSD", "XAUTUSD") else 20.0)) and (opt_age_min <= 45.0 or asset == "NIFTY 50")

latest_oi_missing = bool(cdf["oi_is_missing"].iloc[-1]) if "oi_is_missing" in cdf.columns and len(cdf) else False
if asset in ("BTCUSD", "XAUTUSD") and "futures_oi" not in cdf.columns:
    data_ok = False
if asset in ("BTCUSD", "XAUTUSD") and "futures_oi" in cdf.columns:
    valid_oi_rows = cdf.loc[~cdf["oi_is_missing"].astype(bool)] if "oi_is_missing" in cdf.columns else cdf.loc[pd.to_numeric(cdf["futures_oi"], errors="coerce").notna()]
    if valid_oi_rows.empty:
        data_ok = False
    else:
        latest_oi_time = pd.to_datetime(valid_oi_rows["candle_time"].iloc[-1], utc=True) + pd.Timedelta(minutes=30)
        oi_feed_age_min = (last_candle_close - latest_oi_time).total_seconds() / 60.0
        if oi_feed_age_min > 45.0:
            data_ok = False

pos_main, pos_sub = (
    ("OI Missing", "No matched OI: series in DB")
    if asset in ("BTCUSD", "XAUTUSD") and "futures_oi" not in cdf.columns
    else ("Index Spot Only", "No Futures OI on NSE Index")
)
conv_main, conv_sub = "Normal Volume", "Standard 15m index turnover"
if "futures_oi" in cdf.columns:
    valid_session_oi = pd.to_numeric(cdf.get("futures_oi"), errors="coerce").dropna()
    sess_oi_chg = (
        float(valid_session_oi.iloc[-1] - valid_session_oi.iloc[0])
        if not valid_session_oi.empty else 0.0
    )
    lpx = float(cdf.get("px_change").iloc[-1])
    valid_oi_changes = pd.to_numeric(cdf.get("oi_change"), errors="coerce").dropna()
    valid_z_scores = pd.to_numeric(cdf.get("z_vnoi"), errors="coerce").dropna()
    loi = float(valid_oi_changes.iloc[-1]) if not valid_oi_changes.empty else np.nan
    # Carry the most recent snapshot-derived z-score for display between
    # 30m updates; the rolling calculation itself remains snapshot-only.
    lzv = float(valid_z_scores.iloc[-1]) if not valid_z_scores.empty else np.nan
    oi_endpoints = pd.to_numeric(cdf.get("futures_oi").iloc[[-1, -3]] if len(cdf) >= 3 else cdf.get("futures_oi").iloc[[-1]], errors="coerce")
    if len(cdf) >= 3 and oi_endpoints.notna().all():
        oi_chg_2 = float(oi_endpoints.iloc[-1] - oi_endpoints.iloc[0])
        px_chg_2 = float(cdf.get("close").iloc[-1] - cdf.get("close").iloc[-3])
    elif asset == "NIFTY 50":
        oi_chg_2 = 0.0
        px_chg_2 = lpx
    else:
        oi_chg_2 = loi
        px_chg_2 = lpx

    if asset == "NIFTY 50" and (len(cdf) < 3 or oi_endpoints.isna().any()):
        bar_dir = "Building OI Baseline"
    elif px_chg_2 > 0 and oi_chg_2 > 0:
        bar_dir = "Buying"
    elif px_chg_2 < 0 and oi_chg_2 > 0:
        bar_dir = "Selling"
    elif px_chg_2 > 0 and oi_chg_2 < 0:
        bar_dir = "Short Cover"
    elif px_chg_2 < 0 and oi_chg_2 < 0:
        bar_dir = "Unwinding"
    else:
        bar_dir = "Mixed / Flat"
    session_oi_label = "Since 9:15 AM" if asset == "NIFTY 50" else "Since 5:30 AM"
    pos_sub = f"{session_oi_label}: OI {sess_oi_chg:+,.0f} | 2-Bar OI {oi_chg_2:+,.0f} ({bar_dir})"

    # Layer 2 explains participation; it never changes the independent
    # Layer 1 AMT state shown in Card 1.
    main_st = amt.get("main_st") if amt else ""
    if main_st == "Failed Auction (Trap)" and oi_chg_2 < 0:
        pos_main = "Confirmed Trap Unwind"
    elif main_st in ("Confirmed Imbalance (Trend)", "Confirmed Trend — Pullback", "Unconfirmed Breakout (Drift)"):
        if oi_chg_2 > 0 and lzv >= 1.0:
            pos_main = "Price–OI Expansion"
        elif oi_chg_2 < 0:
            pos_main = "OI-Contraction Breakout"
        else:
            pos_main = "Neutral Breakout Flow"
    else:
        if oi_chg_2 > 0 and lzv >= 1.0:
            pos_main = "Boundary Probe + OI Build"
        elif oi_chg_2 < 0:
            pos_main = "Range OI Contraction"
        else:
            pos_main = "Balanced Turnover"

    if asset == "NIFTY 50" and int(cdf.get("oi_change").notna().sum()) < 4:
        conv_main, conv_sub = "Building OI Baseline", "Waiting for 4 snapshots"
    elif asset == "NIFTY 50" and pd.isna(lzv):
        conv_main, conv_sub = "Building OI Baseline", "Waiting for 4 snapshots"
    elif lzv >= 1.0:
        conv_main, conv_sub = "High OI Expansion Spike", f"Z={lzv:+.1f} vs prior 24 bars"
    elif lzv <= -1.0:
        conv_main, conv_sub = "High OI Contraction Spike", f"Z={lzv:+.1f} vs prior 24 bars"
    else:
        conv_main, conv_sub = "Routine Turnover", f"Z={lzv:+.1f} vs prior 24 bars"

cexp = None
nexp = None
if not curr_opt.empty:
    exps = valid_expiries(curr_opt)
    if exps:
        col_e1, col_e2 = st.columns(2)
        cexp = col_e1.selectbox("Current Expiry (Left)", exps, index=0)
        nexp = col_e2.selectbox("Next Expiry (Right)", exps, index=1 if len(exps) >= 2 else 0)
    else:
        st.caption("No non-expired expiries available in chain snapshot.")

gam_main, gam_sub = "Waiting for Options", "Populates during market hours"
vol_main, vol_sub = "Waiting for Options", "Populates during market hours"
skew_25 = None
net_gex_sum = None
cp_gamma_ge_1 = None
atm_mid_price = 0.0
call_wall = None
put_wall = None
if not curr_opt.empty and cexp is not None:
    c_df_card = curr_opt[curr_opt.get("expiry_date") == cexp].copy()
    if not c_df_card.empty:
        sp_now = float(c_df_card.get("spot").iloc.__getitem__(0))
        dte = expiry_dte(cexp)
        exp_tag = f"{cexp} ({dte}DTE)"
        gex_df = valid_gex_rows(c_df_card)

        if gex_df.empty:
            gam_main, gam_sub = "No Valid Greeks", f"{exp_tag} | Chain snapshot missing valid IV/gamma"
            vol_main, vol_sub = "IV Unavailable", f"{exp_tag} | Missing/zero IV in chain snapshot"
        else:
            pe_25_iv = None
            ce_25_iv = None
            if "delta" in gex_df.columns:
                gex_df["delta"] = pd.to_numeric(gex_df.get("delta"), errors="coerce")
                pe_d = gex_df[(gex_df.get("side") == "PE") & gex_df.get("delta").notna() & (gex_df.get("delta") < 0)]
                ce_d = gex_df[(gex_df.get("side") == "CE") & gex_df.get("delta").notna() & (gex_df.get("delta") > 0)]
                if not pe_d.empty:
                    pe_25_iv = float(pe_d.iloc[(pe_d.get("delta") + 0.25).abs().argsort()[:1]].get("iv").iloc.__getitem__(0) * 100.0)
                if not ce_d.empty:
                    ce_25_iv = float(ce_d.iloc[(ce_d.get("delta") - 0.25).abs().argsort()[:1]].get("iv").iloc.__getitem__(0) * 100.0)
            if pe_25_iv is not None and ce_25_iv is not None:
                skew_25 = pe_25_iv - ce_25_iv

            gex_df["gross_gex"] = gex_df.get("oi") * gex_df.get("gamma") * sp_now
            gex_df["signed_gex"] = np.where(gex_df.get("side") == "CE", gex_df.get("gross_gex"), -gex_df.get("gross_gex"))
            ce_gam = float(gex_df[gex_df.get("side") == "CE"].get("gross_gex").sum())
            pe_gam = float(gex_df[gex_df.get("side") == "PE"].get("gross_gex").sum())
            gam_ratio_txt = f" | C/P Gamma {ce_gam / pe_gam:.2f}x" if pe_gam > 0 else ""

            net_gex_sum = float(gex_df.get("signed_gex").sum())
            cp_gamma_ge_1 = (net_gex_sum >= 0) and ((pe_gam > 0 and (ce_gam / pe_gam) >= 1.0) or (pe_gam == 0 and ce_gam > 0))
            call_rows = gex_df[gex_df.get("side") == "CE"]
            put_rows = gex_df[gex_df.get("side") == "PE"]
            call_wall = (
                float(call_rows.loc[call_rows["gross_gex"].idxmax(), "strike"])
                if not call_rows.empty else None
            )
            put_wall = (
                float(put_rows.loc[put_rows["gross_gex"].idxmax(), "strike"])
                if not put_rows.empty else None
            )

            walls_note = (
                f"Walls {put_wall:,.0f}–{call_wall:,.0f}"
                if put_wall is not None and call_wall is not None
                else f"Walls {put_wall:,.0f}–n/a" if put_wall is not None
                else f"Walls n/a–{call_wall:,.0f}" if call_wall is not None
                else "Walls n/a"
            )

            next_wall_note = ""
            if nexp is not None and nexp != cexp:
                n_df_card = curr_opt[curr_opt.get("expiry_date") == nexp].copy()
                if not n_df_card.empty:
                    next_sp_now = float(n_df_card.get("spot").iloc[0])
                    next_gex_df = valid_gex_rows(n_df_card)
                    if not next_gex_df.empty:
                        next_gex_df["gross_gex"] = (
                            next_gex_df.get("oi")
                            * next_gex_df.get("gamma")
                            * next_sp_now
                        )
                        next_call_rows = next_gex_df[next_gex_df.get("side") == "CE"]
                        next_put_rows = next_gex_df[next_gex_df.get("side") == "PE"]
                        nc_wall = (
                            float(next_call_rows.loc[next_call_rows["gross_gex"].idxmax(), "strike"])
                            if not next_call_rows.empty else None
                        )
                        np_wall = (
                            float(next_put_rows.loc[next_put_rows["gross_gex"].idxmax(), "strike"])
                            if not next_put_rows.empty else None
                        )
                        if np_wall is not None and nc_wall is not None:
                            next_wall_note = f" | Next Walls {np_wall:,.0f}–{nc_wall:,.0f}"

            amt_state = amt.get("main_st", "") if amt else ""
            if amt_state == "Failed Auction (Trap)":
                gam_main = "Gamma Flip Trap Reversal"
            elif amt_state in ("Confirmed Imbalance (Trend)", "Confirmed Trend — Pullback", "Unconfirmed Breakout (Drift)"):
                wall_breach = bool(
                    (amt.get("accept_up") and call_wall is not None and sp_now > call_wall)
                    or (amt.get("accept_dn") and put_wall is not None and sp_now < put_wall)
                )
                gam_main = (
                    "Trend Acceleration / Wall Breach"
                    if net_gex_sum < 0 or wall_breach
                    else "Breakout vs. Call-Heavy Gamma"
                )
            elif net_gex_sum >= 0:
                gam_main = "Call-Dominated Balance"
            else:
                gam_main = "Put-Dominated Breakout Risk"

            if net_gex_sum >= 0:
                gam_main = f"{gam_main} (+Gamma Proxy)"
            else:
                gam_main = f"{gam_main} (-Gamma Proxy)"

            gam_sub = f"{exp_tag} | {walls_note}{next_wall_note}{gam_ratio_txt}"

            hrs_to_exp = max(
                (pd.to_datetime(c_df_card.get("expiry_ts").iloc.__getitem__(0), utc=True) - pd.to_datetime(c_df_card.get("snapshot_ts").iloc.__getitem__(0), utc=True)).total_seconds() / 3600.0,
                0.0,
            )
            effective_hrs = hrs_to_exp * (6.25 / 24.0) if asset == "NIFTY 50" else hrs_to_exp
            max_len = max(len(price_history_asof) - 1, 1)
            # Use the expiry's remaining horizon; retain only a 3-return
            # statistical floor, then cap to the available price history.
            n_bars_rv = int(np.clip(max(3, round(effective_hrs / bar_hrs)), 3, max_len))
            log_rets = np.log(
                price_history_asof.get("close") / price_history_asof.get("close").shift(1)
            ).dropna().tail(n_bars_rv)

            if asset == "NIFTY 50":
                bars_per_year = 252.0 * 6.25 / bar_hrs
            elif asset == "XAUTUSD":
                bars_per_year = 365.0 * 24.0 / bar_hrs
            else:
                bars_per_year = 365.0 * 24.0 / bar_hrs

            matched_rv = float(log_rets.std() * math.sqrt(bars_per_year) * 100.0) if len(log_rets) >= 3 else float("nan")
            atm_rows = gex_df.iloc[(gex_df.get("strike") - sp_now).abs().argsort()[:2]]
            atm_iv = float(atm_rows.get("iv").mean() * 100.0) if not atm_rows.empty else 0.0
            atm_mid_price = float(atm_rows.get("ltp").mean()) if not atm_rows.empty else 0.0

            if not np.isfinite(atm_iv) or atm_iv <= 0:
                vol_main, vol_sub = "IV Unavailable", f"{exp_tag} | Missing/zero IV in chain snapshot"
            elif not np.isfinite(matched_rv):
                vol_main, vol_sub = "RV Sample Too Short", f"{exp_tag} | Insufficient completed bars for horizon-matched RV"
            else:
                diff_iv = atm_iv - matched_rv
                if diff_iv > 3.0:
                    vol_main, vol_sub = f"Expensive (+{diff_iv:.0f}% Rich)", f"{exp_tag} | IV {atm_iv:.0f}% vs Actual Move {matched_rv:.0f}%"
                elif diff_iv < -3.0:
                    vol_main, vol_sub = f"Cheap ({diff_iv:.0f}% Discount)", f"{exp_tag} | IV {atm_iv:.0f}% vs Actual Move {matched_rv:.0f}%"
                else:
                    vol_main, vol_sub = "Fairly Priced", f"{exp_tag} | IV {atm_iv:.0f}% matches Actual {matched_rv:.0f}%"

if skew_25 is not None:
    vol_sub = f"{vol_sub} | 25Δ Skew {skew_25:+.1f}%"

# Layer 3 option-flow interpretation: aggregate residual premium movement
# over the active expiry's 12 highest-OI strikes. This reads options data only.
if (
    not curr_opt.empty
    and cexp is not None
    and not prev_opt.empty
    and cexp in prev_opt.get("expiry_date").values
):
    flow_now = curr_opt[curr_opt.get("expiry_date") == cexp].copy()
    flow_prev = prev_opt[prev_opt.get("expiry_date") == cexp].copy()
    if not flow_now.empty and not flow_prev.empty:
        flow_now["oi"] = pd.to_numeric(flow_now.get("oi"), errors="coerce")
        flow_now["delta"] = pd.to_numeric(flow_now.get("delta"), errors="coerce")
        flow_now = flow_now[
            (flow_now.get("oi") > 0)
            & flow_now.get("delta").notna()
            & np.isfinite(flow_now.get("delta"))
            & (flow_now.get("delta").abs() >= 0.05)
            & (flow_now.get("delta").abs() <= 0.90)
        ].copy()
        flow_now = flow_now.sort_values("oi", ascending=False, kind="stable").head(12).copy()
        curr_flow_ts = pd.to_datetime(flow_now.get("snapshot_ts").iloc[0], utc=True)
        prev_flow_ts = pd.to_datetime(flow_prev.get("snapshot_ts").iloc[0], utc=True)
        flow_elapsed_min = (curr_flow_ts - prev_flow_ts).total_seconds() / 60.0
        flow_now = compute_paired_option_metrics(flow_now, flow_prev, flow_elapsed_min)

        # Match Card 5's existing cycle-OI definition: current OI minus
        # the selected expiry's cycle-baseline OI (not merely prior snapshot OI).
        base_cycle_ok = (
            not base_opt.empty
            and cexp in base_opt.get("expiry_date").values
            and pd.to_datetime(base_opt.get("snapshot_ts").iloc[0], utc=True)
                >= options_cut_ist(asset).tz_convert("UTC")
        )
        if base_cycle_ok:
            flow_base = base_opt[base_opt.get("expiry_date") == cexp].loc[
                :, ["strike", "side", "oi"]
            ].rename(columns={"oi": "base_oi"})
            flow_now = flow_now.merge(flow_base, on=["strike", "side"], how="left", validate="one_to_one")
            flow_now["base_oi"] = pd.to_numeric(flow_now.get("base_oi"), errors="coerce")
            flow_now["cycle_oi_chg"] = flow_now["c_oi"] - flow_now["base_oi"]

            flow_valid = flow_now[
                np.isfinite(pd.to_numeric(flow_now.get("residual_dV"), errors="coerce"))
                & np.isfinite(pd.to_numeric(flow_now.get("c_oi"), errors="coerce"))
                & (pd.to_numeric(flow_now.get("c_oi"), errors="coerce") > 0)
            ].copy()
            if len(flow_valid) < 4:
                flow_label = "Insufficient Matched Strikes"
            else:
                oi_weights = pd.to_numeric(flow_valid.get("c_oi"), errors="coerce")
                weight_sum = float(oi_weights.sum()) if not flow_valid.empty else 0.0
                net_res_dv = (
                    float((pd.to_numeric(flow_valid.get("residual_dV"), errors="coerce") * oi_weights).sum() / weight_sum)
                    if weight_sum > 0 else 0.0
                )
                net_cycle_oi_chg = float(flow_valid.get("cycle_oi_chg").sum())
                flow_threshold = max(0.15, 0.02 * atm_mid_price) if atm_mid_price > 0 else 0.15
                if net_res_dv < -flow_threshold and net_cycle_oi_chg > 0:
                    flow_label = "Net Residual Writing Proxy"
                elif net_res_dv > flow_threshold and net_cycle_oi_chg > 0:
                    flow_label = "Net Residual Buying Proxy"
                else:
                    flow_label = "Balanced Flow"
            vol_sub = f"{vol_sub} | {flow_label}"
        else:
            vol_sub = f"{vol_sub} | Insufficient Matched Strikes"

if latest_oi_missing:
    pos_main = "OI Bar Delayed"
    pos_sub = "Latest OI candle pending"
    conv_main = "OI Bar Delayed"
    conv_sub = "Latest OI candle pending"

if amt is None:
    pos_main = "Early Session — Awaiting Range"
    pos_sub = f"{len(cdf)}/4 closed session bars"
    if net_gex_sum is not None:
        gam_main = f"Early Session ({'+Gamma Proxy' if net_gex_sum >= 0 else '-Gamma Proxy'})"

if amt:
    disp = amt.get("main_st_display", "")
    is_up = disp.endswith("— UP") or disp.endswith("(UP)") or disp.endswith("Bullish Reversal")
    is_down = disp.endswith("— DOWN") or disp.endswith("(DOWN)") or disp.endswith("Bearish Reversal")
else:
    is_up = False
    is_down = False

amt_main_raw = amt.get("main_st", "") if amt else ""
if is_up:
    card1_accent = "#00e676"
elif is_down:
    card1_accent = "#ef5350"
elif amt_main_raw in ("Inside Balance (Rotational)", "Wide / Contested Range"):
    card1_accent = "#ffb300"
else:
    card1_accent = "#64748b"

if pos_main in ("Price–OI Expansion", "OI-Contraction Breakout", "Confirmed Trap Unwind", "Neutral Breakout Flow"):
    if is_down:
        card2_accent = "#ef5350"
    elif is_up:
        card2_accent = "#00e676"
    else:
        card2_accent = "#00e676" if pos_main == "Price–OI Expansion" else "#64748b"
elif pos_main in ("Balanced Turnover", "Boundary Probe + OI Build", "Range OI Contraction"):
    card2_accent = "#ffb300"
else:
    card2_accent = "#64748b"

if conv_main == "High OI Expansion Spike":
    card3_accent = "#ef5350" if is_down else "#00e676"
elif conv_main in ("Routine Turnover", "High OI Contraction Spike", "Normal Volume"):
    card3_accent = "#ffb300"
else:
    card3_accent = "#64748b"

if gam_main.startswith("Trend Acceleration") or gam_main.startswith("Breakout vs. Call-Heavy Gamma"):
    card4_accent = "#00e676" if is_up else ("#ef5350" if is_down else "#ffb300")
elif gam_main.startswith("Gamma Flip Trap"):
    card4_accent = "#00e676" if is_up else ("#ef5350" if is_down else "#64748b")
elif gam_main.startswith("Call-Dominated Balance"):
    card4_accent = "#ffb300"
elif gam_main.startswith("Put-Dominated Breakout Risk"):
    card4_accent = "#ef5350" if (net_gex_sum is not None and net_gex_sum < 0) else "#ffb300"
elif net_gex_sum is not None and net_gex_sum >= 0 and cp_gamma_ge_1:
    card4_accent = "#42a5f5"
else:
    card4_accent = "#64748b"

if vol_main.startswith("Fairly Priced"):
    card5_accent = "#42a5f5"
elif vol_main.startswith("Expensive"):
    card5_accent = "#ffb300"
elif vol_main.startswith("Cheap"):
    card5_accent = "#00e676"
else:
    card5_accent = "#64748b"

card6_accent = "#00e676" if data_ok else "#ffb300"

cols = st.columns(6)
if asset in ("BTCUSD", "XAUTUSD") and len(cdf) < 4:
    card1_main = "Waiting for session bars"
    card1_sub = f"{len(cdf)}/4 closed 30m bars since 05:30 IST"
else:
    card1_main = amt.get("main_st_display") if amt else "N/A"
    card1_sub = amt.get("sub_st") if amt else ""
render_card(cols.__getitem__(0), "1. WHERE IS PRICE?", card1_main, card1_sub, accent=card1_accent)
render_card(cols.__getitem__(1), "2. FUTURES FLOW & OI", pos_main, pos_sub, accent=card2_accent)
render_card(cols.__getitem__(2), "3. OI TURNOVER Z-SCORE", conv_main, conv_sub, accent=card3_accent)
render_card(cols.__getitem__(3), "4. OPTIONS PINNING", gam_main, gam_sub, accent=card4_accent)
render_card(cols.__getitem__(4), "5. OPTION PRICES", vol_main, vol_sub, accent=card5_accent)
opt_age_txt = f"{opt_age_min:.0f}m" if not curr_opt.empty else "n/a"
if post_bar_mins is not None:
    opt_age_txt = f"{opt_age_txt} (+{post_bar_mins:.0f}m post-bar)"
oi_age_txt = "n/a"
if asset in ("BTCUSD", "XAUTUSD") and "futures_oi" in cdf.columns:
    if not valid_oi_rows.empty:
        oi_age_txt = f"{max(0.0, oi_feed_age_min):.0f}m"
    else:
        oi_age_txt = "missing"
if replay_mode:
    data_status_main = "Replay Mode"
    data_status_sub = f"As of {replay_bar_time_ist:%H:%M} IST | OI {oi_age_txt}"
else:
    data_status_main = "Live & Fresh" if data_ok else "Check Delay"
    data_status_sub = f"Candle {candle_age_mins:.0f}m | OI {oi_age_txt} | Options {opt_age_txt}"
render_card(cols.__getitem__(5), "6. DATA STATUS", data_status_main, data_status_sub, accent=card6_accent)

if amt:
    # Presentation-only synthesis: consume the existing AMT, futures, GEX,
    # volatility and wall states without changing any underlying calculations.
    amt_state = amt.get("main_st", "")
    amt_display = amt.get("main_st_display", "")
    amt_dir = (
        "UP" if amt_display.endswith("— UP") or amt_display.endswith("(UP)")
        else "DOWN" if amt_display.endswith("— DOWN") or amt_display.endswith("(DOWN)")
        else "BEARISH REVERSAL" if amt_display.endswith("Bearish Reversal")
        else "BULLISH REVERSAL" if amt_display.endswith("Bullish Reversal")
        else ""
    )
    gam_state = gam_main
    vol_state = vol_main
    p_vah = pamt.get("vah") if pamt else amt.get("ibh")
    p_val = pamt.get("val") if pamt else amt.get("ibl")
    p_poc = pamt.get("poc") if pamt else (
        (float(p_vah) + float(p_val)) / 2.0
        if p_vah is not None and p_val is not None else None
    )
    poc = amt.get("poc")

    def _synthesis_level(value):
        try:
            return f"{float(value):,.1f}" if value is not None and pd.notna(value) else "n/a"
        except (TypeError, ValueError):
            return "n/a"

    put_wall_txt = _synthesis_level(put_wall)
    call_wall_txt = _synthesis_level(call_wall)
    p_vah_txt = _synthesis_level(p_vah)
    p_val_txt = _synthesis_level(p_val)
    p_poc_txt = _synthesis_level(p_poc)
    poc_txt = _synthesis_level(poc)
    futures_phrase = pos_main.replace("Session: ", "").lower()
    direction_word = "upward" if amt_dir == "UP" else "downward"
    vol_lower = vol_state.lower()
    is_cheap = vol_state.startswith("Cheap")
    is_expensive = vol_state.startswith("Expensive")
    is_fair = vol_state.startswith("Fairly Priced")
    # Volatility remains descriptive context; it does not independently authorize
    # directional option buying or override the auction/participation hierarchy.
    vol_guidance = (
        "IV is below the matched realized-move estimate"
        if is_cheap else
        "IV is above the matched realized-move estimate"
        if is_expensive else
        "IV is broadly in line with the recent realized-move estimate"
        if is_fair else
        f"option pricing is currently {vol_lower}"
    )

    # OI guardrails: do not infer a directional participation condition from
    # delayed, stale, incomplete, or index-spot-only observations.
    oi_guard_reason = None
    selected_oi_bar_delayed = bool(
        asset in ("BTCUSD", "XAUTUSD")
        and (
            "oi_change" not in cdf.columns
            or cdf.empty
            or pd.isna(pd.to_numeric(cdf.get("oi_change"), errors="coerce").iloc[-1])
        )
    )
    if asset == "NIFTY 50":
        if pos_main == "Index Spot Only":
            oi_guard_reason = "Index Spot Only — NIFTY spot has no usable futures OI context"
        elif pos_main == "Building OI Baseline" or conv_main == "Building OI Baseline":
            oi_guard_reason = "Building OI Baseline — insufficient aligned futures snapshots"
    elif selected_oi_bar_delayed:
        oi_guard_reason = "OI Bar Delayed — latest matched OI observation is unavailable"

    oi_change_latest = _finite_number(oi_chg_2) if "oi_chg_2" in locals() else None
    oi_z_latest = _finite_number(lzv) if "lzv" in locals() else None
    if oi_guard_reason is None:
        if oi_change_latest is None or oi_z_latest is None:
            oi_guard_reason = "OI context unavailable — no finite aligned OI change and baseline score"
        else:
            oi_observation_times = pd.to_datetime(
                cdf.loc[pd.to_numeric(cdf.get("oi_change"), errors="coerce").notna(), "candle_time"],
                utc=True, errors="coerce"
            ).dropna()
            if oi_observation_times.empty:
                oi_guard_reason = "OI context unavailable — no timestamped OI observation"
            else:
                # In replay mode, assess freshness against that replay's as-of
                # cutoff rather than wall-clock now; live mode uses current UTC.
                oi_age_reference = (
                    pd.to_datetime(as_of_cutoff_utc, utc=True)
                    if replay_mode and as_of_cutoff_utc is not None
                    else pd.Timestamp.now(tz="UTC")
                )
                oi_observation_age = (oi_age_reference - (oi_observation_times.iloc[-1] + pd.Timedelta(minutes=bar_minutes))).total_seconds() / 60.0
                if oi_observation_age > 45.0:
                    oi_guard_reason = f"OI observation stale ({oi_observation_age:.0f}m old) — directional OI interpretation suppressed"

    contraction_spike = conv_main == "High OI Contraction Spike" and oi_z_latest is not None
    # Three-tier conflict hierarchy with a symmetric bearish counterpart.
    participation_warning = None
    if oi_guard_reason is None and amt_state in ("Confirmed Imbalance (Trend)", "Confirmed Trend — Pullback"):
        if amt_dir == "UP":
            if bar_dir == "Selling" and amt.get("otf_label") == "Down OTF":
                participation_warning = (
                    "Selling + Down OTF conflict with the confirmed UP structure: "
                    "upward auction structure remains, but current participation is adverse; "
                    "wait for a relevant value/POC hold or reclaim before treating options as continuation exposure."
                )
            elif bar_dir == "Unwinding" and contraction_spike:
                participation_warning = (
                    "Unwinding + High OI Contraction Spike indicates a long-liquidation-type participation shift; "
                    "the broader UP auction is not automatically reversed, so require a VAL/POC response before reassessing."
                )
            elif contraction_spike:
                participation_warning = (
                    "High OI Contraction Spike alone signals unusually weak OI participation, not proven liquidation; "
                    "the confirmed UP auction remains structurally intact but continuation is not confirmed by OI."
                )
        elif amt_dir == "DOWN":
            if bar_dir == "Buying" and amt.get("otf_label") == "Up OTF":
                participation_warning = (
                    "Buying + Up OTF conflict with the confirmed DOWN structure: "
                    "downward auction structure remains, but current participation is adverse; "
                    "wait for a relevant value/POC rejection or loss before treating options as continuation exposure."
                )
            elif bar_dir == "Short Cover" and contraction_spike:
                participation_warning = (
                    "Short Cover + High OI Contraction Spike indicates a short-covering-type participation shift; "
                    "the broader DOWN auction is not automatically reversed, so require a VAH/POC response before reassessing."
                )
            elif contraction_spike:
                participation_warning = (
                    "High OI Contraction Spike alone signals unusually weak OI participation, not proven short covering; "
                    "the confirmed DOWN auction remains structurally intact but continuation is not confirmed by OI."
                )
    dvah_txt = _synthesis_level(amt.get("vah"))
    dval_txt = _synthesis_level(amt.get("val"))
    c_now = _finite_number(amt.get("close"))
    atr_now = _finite_number(amt.get("atr_20")) or float(tk)
    oi_z_txt = f"{oi_z_latest:+.1f}" if oi_z_latest is not None else "n/a"

    if amt_state == "Failed Auction (Trap)" and amt_dir == "BEARISH REVERSAL":
        action_line = (
            f"Bearish Trap Reversal active toward Put Wall {put_wall_txt} — "
            f"short bounces below pPOC {p_poc_txt}; invalidation > {p_poc_txt}."
        )
    elif amt_state == "Failed Auction (Trap)" and amt_dir == "BULLISH REVERSAL":
        action_line = (
            f"Bullish Trap Reversal active toward Call Wall {call_wall_txt} — "
            f"buy dips above pPOC {p_poc_txt}; invalidation < {p_poc_txt}."
        )
    elif amt_state == "Confirmed Trend — Pullback" and amt_dir == "DOWN":
        action_line = (
            f"Sit Flat / Wait Resistance — Downtrend in Short-Covering Pullback; "
            f"watch {dvah_txt} (dVAH) / {call_wall_txt} (Call Wall) for short entry, "
            f"or break < {dval_txt} (dVAL); invalidation > {p_val_txt} (pVAL)."
        )
    elif amt_state == "Confirmed Trend — Pullback" and amt_dir == "UP":
        action_line = (
            f"Sit Flat / Wait Support — Uptrend in Long-Unwinding Pullback; "
            f"watch {dval_txt} (dVAL) / {put_wall_txt} (Put Wall) for long entry, "
            f"or break > {dvah_txt} (dVAH); invalidation < {p_vah_txt} (pVAH)."
        )
    elif amt_state == "Confirmed Imbalance (Trend)" and amt_dir == "DOWN":
        if c_now is not None and poc is not None and abs(c_now - float(poc)) <= 0.35 * atr_now:
            action_line = (
                f"Sit Flat at dPOC ({poc_txt}) — Downtrend active, but price is mid-value; "
                f"wait for pullback to {dvah_txt} (dVAH) or break < {dval_txt} (dVAL); "
                f"invalidation > {p_val_txt} (pVAL)."
            )
        else:
            action_line = (
                f"Bearish Trend Active — Look for short continuations below {dval_txt} (dVAL) "
                f"or weak bounces into {dvah_txt} (dVAH); invalidation > {p_val_txt} (pVAL)."
            )
    elif amt_state == "Confirmed Imbalance (Trend)" and amt_dir == "UP":
        if c_now is not None and poc is not None and abs(c_now - float(poc)) <= 0.35 * atr_now:
            action_line = (
                f"Sit Flat at dPOC ({poc_txt}) — Uptrend active, but price is mid-value; "
                f"wait for pullback to {dval_txt} (dVAL) or break > {dvah_txt} (dVAH); "
                f"invalidation < {p_vah_txt} (pVAH)."
            )
        else:
            action_line = (
                f"Bullish Trend Active — Look for long continuations above {dvah_txt} (dVAH) "
                f"or dips into {dval_txt} (dVAL); invalidation < {p_vah_txt} (pVAH)."
            )
    elif amt_state == "Unconfirmed Breakout (Drift)" and amt_dir in ("UP", "DOWN"):
        action_line = (
            f"Caution (Unconfirmed {amt_dir} Drift) — Outside {p_val_txt}–{p_vah_txt} "
            f"without fresh POC migration; wait for confirmation or fade back inside pPOC {p_poc_txt}."
        )
    else:
        action_line = (
            f"Range / Balance Mode — Fade extremes between {p_val_txt} (pVAL) "
            f"and {p_vah_txt} (pVAH) around POC {poc_txt}; avoid middle chop."
        )

    if participation_warning:
        action_line += " ⚠️ Flow conflict vs. trend — wait for value/POC response."

    flow_tag = (
        f"Flow: {bar_dir} ({pos_main}, Z {oi_z_txt})"
        if oi_guard_reason is None
        else f"Flow: {oi_guard_reason}"
    )
    gamma_tag = (
        f"Gamma: {'+Gamma' if net_gex_sum is not None and net_gex_sum >= 0 else '-Gamma'} "
        f"(Walls {put_wall_txt}–{call_wall_txt})"
    )
    options_tag = f"Options: {vol_main}" + (
        f" (Skew {skew_25:+.1f}%)" if skew_25 is not None else ""
    )
    bar_bits = [
        f"CLV {amt.get('clv', float('nan')):.2f}",
        f"ATR {amt.get('bar_atr', float('nan')):.2f}x",
    ]
    if amt.get("rejected_probe"):
        bar_bits.append(amt["rejected_probe"])
    if amt.get("stale_dpoc"):
        bar_bits.append("Stale dPOC")
    bar_tag = f"Bar: {' · '.join(bar_bits)}"
    context_line = " | ".join((flow_tag, gamma_tag, options_tag, bar_tag))

    banner_msg = f"**ACTION:** {action_line}\\n\\n**CONTEXT:** {context_line}"
    if is_down:
        st.error(banner_msg)
    elif is_up:
        st.success(banner_msg)
    else:
        st.warning(banner_msg)
    y_lvl_txt = (
        f"**Yesterday Range:** {pamt.get('day_lo'):,.1f} – {pamt.get('day_hi'):,.1f}  |  "
        f"**Yesterday VA:** {pamt.get('val'):,.1f} / {pamt.get('poc'):,.1f} / {pamt.get('vah'):,.1f}  |  "
        if pamt else ""
    )
    st.caption(
        f"{y_lvl_txt}**Today VA:** {amt.get('val'):,.1f} / {amt.get('poc'):,.1f} / {amt.get('vah'):,.1f}  |  "
                f"**1h IB:** {amt.get('ibl'):,.1f} – {amt.get('ibh'):,.1f}"
    )

has_oi = "futures_oi" in cdf.columns
fig = make_subplots(
    rows=2 if has_oi else 1, cols=1, shared_xaxes=True, vertical_spacing=0.05,
    row_heights=list((0.72, 0.28)) if has_oi else list((1.0,)),
)
fig.add_trace(
    go.Ohlc(
        x=cdf.get("ist_time"),
        open=cdf.get("open"),
        high=cdf.get("high"),
        low=cdf.get("low"),
        close=cdf.get("close"),
        name="Price",
        increasing=dict(line=dict(color="#2e7d32", width=1.4)),
        decreasing=dict(line=dict(color="#2e7d32", width=1.4)),
        tickwidth=0.35,
    ),
    row=1, col=1,
)

all_y = list(cdf.get("low")) + list(cdf.get("high"))
if pamt:
    all_y += list((pamt.get("day_hi"), pamt.get("day_lo"), pamt.get("vah"), pamt.get("val")))
if amt:
    all_y += list((amt.get("ibl"), amt.get("ibh"), amt.get("vah"), amt.get("val")))
y_min, y_max = min(all_y) * 0.9985, max(all_y) * 1.0015
y_span = max(y_max - y_min, 1.0)

if pamt:
    fig.add_hline(y=pamt.get("day_hi"), line_dash="dot", line_color="rgba(255,255,255,0.28)", row=1, col=1)
    fig.add_hline(y=pamt.get("day_lo"), line_dash="dot", line_color="rgba(255,255,255,0.28)", row=1, col=1)
    fig.add_annotation(
        xref="paper", yref="y1", x=0.35, y=pamt.get("day_lo"),
        text=f"Yesterday Low {pamt.get('day_lo'):,.1f}", showarrow=False, yshift=9,
        font=dict(size=10, color="#cbd5e1"), bgcolor="rgba(15,18,24,0.8)",
    )
    fig.add_annotation(
        xref="paper", yref="y1", x=0.35, y=pamt.get("day_hi"),
        text=f"Yesterday High {pamt.get('day_hi'):,.1f}", showarrow=False, yshift=-9,
        font=dict(size=10, color="#cbd5e1"), bgcolor="rgba(15,18,24,0.8)",
    )
if amt:
    fig.add_hline(y=amt.get("poc"), line_dash="solid", line_color="rgba(255,179,0,0.45)", row=1, col=1)
    fig.add_hrect(
        y0=amt.get("ibl"), y1=amt.get("ibh"),
        fillcolor="rgba(100,149,237,0.14)",
        line_width=1, line_color="rgba(100,149,237,0.35)",
        row=1, col=1,
    )
    fig.add_annotation(
        xref="paper", yref="y1", x=0.68, y=amt.get("ibh"),
        text=f"IB {amt.get('ibl'):,.1f}–{amt.get('ibh'):,.1f}",
        showarrow=False, yshift=6,
        font=dict(size=9, color="#93c5fd"),
        bgcolor="rgba(15,18,24,0.8)",
    )
draw_profile(fig, pamt, 0.0, "left", "YESTERDAY VALUE", y_span=y_span)
draw_profile(fig, amt, 1.0, "right", "TODAY VALUE", y_span=y_span)

if amt and amt.get("close") is not None:
    last_price = float(amt.get("close"))
    fig.add_hline(
        y=last_price,
        line_color="#f23645",
        line_width=1,
        line_dash="dash",
        row=1,
        col=1,
    )
    fig.add_annotation(
        xref="paper",
        yref="y1",
        x=0.84,
        y=last_price,
        xanchor="right",
        yshift=10,
        text=f"<b>Last {last_price:,.1f}</b>",
        showarrow=False,
        bgcolor="#f23645",
        font=dict(size=10, color="#ffffff"),
    )

if has_oi:
    bar_cols = list(
        oi_bar_color(p, o, z)
        for p, o, z in zip(cdf.get("px_change"), cdf.get("oi_change"), cdf.get("z_vnoi"))
    )
    fig.add_trace(
        go.Bar(x=cdf.get("ist_time"), y=cdf.get("oi_change"), marker_color=bar_cols, name="Futures OI Change"),
        row=2, col=1,
    )
    fig.add_hline(y=0, line_color="rgba(255,255,255,0.2)", row=2, col=1)
    fig.update_yaxes(title_text="OI Δ", row=2, col=1, title_font=dict(size=10))

tmin, tmax = cdf.get("ist_time").min(), cdf.get("ist_time").max()
span_t = (tmax - tmin) if len(cdf) > 1 else pd.Timedelta(hours=12)
fig.update_xaxes(gridcolor="rgba(255,255,255,0.04)", showgrid=True)
fig.update_xaxes(range=list((tmin - span_t * 0.18, tmax + span_t * 0.22)), row=1, col=1)
fig.update_yaxes(side="right", gridcolor="rgba(255,255,255,0.05)", zeroline=False)
fig.update_yaxes(range=list((y_min, y_max)), row=1, col=1)
fig.update_layout(
    height=560,
    paper_bgcolor="#080a0d",
    plot_bgcolor="#080a0d",
    xaxis_rangeslider_visible=False,
    margin=dict(l=12, r=62, t=34, b=12),
    showlegend=False,
)
st.plotly_chart(fig, use_container_width=True)

if not curr_opt.empty and cexp is not None:
    st.markdown("---")
    c_pane_df = curr_opt[curr_opt.get("expiry_date") == cexp].copy()
    n_pane_df = curr_opt[curr_opt.get("expiry_date") == nexp].copy() if nexp is not None else pd.DataFrame()

    lc, rc = st.columns(2)
    for pane, sub_df, lbl in list((
        (lc, c_pane_df, f"Current Expiry: {cexp}"),
        (rc, n_pane_df, f"Next Expiry: {nexp}"),
    )):
        with pane:
            sub_df = valid_gex_rows(sub_df)
            if sub_df.empty:
                st.caption(f"{lbl}: no valid IV/gamma rows")
                continue

            sp_pane = float(sub_df.get("spot").iloc.__getitem__(0))
            ce_full = sub_df[sub_df.get("side") == "CE"]
            pe_full = sub_df[sub_df.get("side") == "PE"]
            max_ce_oi_k = float(ce_full.loc[ce_full["oi"].idxmax(), "strike"]) if not ce_full.empty else None
            max_ce_oi_v = float(ce_full["oi"].max()) if not ce_full.empty else 0.0
            max_pe_oi_k = float(pe_full.loc[pe_full["oi"].idxmax(), "strike"]) if not pe_full.empty else None
            max_pe_oi_v = float(pe_full["oi"].max()) if not pe_full.empty else 0.0
            st.caption(
                f"🟧 **Max Put OI:** {max_pe_oi_k:,.0f} ({max_pe_oi_v:,.0f})  |  "
                f"🟦 **Max Call OI:** {max_ce_oi_k:,.0f} ({max_ce_oi_v:,.0f})"
                if max_ce_oi_k is not None and max_pe_oi_k is not None
                else "Wall summary unavailable"
            )
            sub_df["gross_gex"] = sub_df.get("oi") * sub_df.get("gamma") * sp_pane
            all_strikes = sorted(pd.Series(sub_df.get("strike")).dropna().astype(float).unique())
            if not all_strikes:
                st.caption(f"{lbl}: no strikes available")
                continue

            above = list(k for k in all_strikes if k > sp_pane)[:10]
            below = sorted(list(k for k in all_strikes if k < sp_pane), reverse=True)[:10]
            atm = list((min(all_strikes, key=lambda k: abs(k - sp_pane)),))

            ce_oi_by_k = sub_df[sub_df.get("side") == "CE"].groupby("strike")["oi"].sum()
            pe_oi_by_k = sub_df[sub_df.get("side") == "PE"].groupby("strike")["oi"].sum()
            top_call = ce_oi_by_k.sort_values(ascending=False).head(2).index.tolist() if not ce_oi_by_k.empty else list()
            top_put = pe_oi_by_k.sort_values(ascending=False).head(2).index.tolist() if not pe_oi_by_k.empty else list()

            nearest = sorted(set(above) | set(below) | set(atm) | set(top_call) | set(top_put))
            sub_df = sub_df[sub_df.get("strike").astype(float).isin(nearest)].copy()

            def _sl(k):
                return f"{int(round(float(k))):,}"

            y_labels = list(_sl(k) for k in nearest)
            ce_g = sub_df[sub_df.get("side") == "CE"].sort_values("strike")
            pe_g = sub_df[sub_df.get("side") == "PE"].sort_values("strike")
            ce_y = list(_sl(k) for k in ce_g.get("strike"))
            pe_y = list(_sl(k) for k in pe_g.get("strike"))

            all_k = list(nearest)
            pos_y = float(np.interp(sp_pane, all_k, range(len(all_k)))) if len(all_k) > 1 else 0.0

            fg = go.Figure()
            fg.add_trace(go.Bar(
                y=ce_y, x=ce_g.get("gross_gex"), name="Call Resistance (Gamma)",
                orientation="h", marker_color="#42a5f5",
            ))
            fg.add_trace(go.Bar(
                y=pe_y, x=-pe_g.get("gross_gex"), name="Put Support (Gamma)",
                orientation="h", marker_color="#ffa726",
            ))
            fg.add_shape(
                type="line", xref="paper", yref="y", x0=0, x1=1,
                y0=pos_y, y1=pos_y,
                line=dict(color="#ffd54f", width=1.5, dash="dot"),
            )
            fg.add_annotation(
                xref="paper", yref="y", x=0.99, y=pos_y,
                text=f"Spot {sp_pane:,.1f}", showarrow=False,
                xanchor="right", yanchor="bottom", yshift=8,
                font=dict(size=10, color="#ffd54f"), bgcolor="rgba(15,18,24,0.85)",
            )
            chart_height = max(480, 26 * len(y_labels) + 60)
            fg.update_layout(
                title=lbl, barmode="relative", height=chart_height, template="plotly_dark",
                margin=dict(l=10, r=10, t=38, b=10),
                xaxis_title="← Put Support | Strike | Call Resistance →",
                yaxis=dict(
                    type="category",
                    categoryorder="array",
                    categoryarray=y_labels,
                    showticklabels=True,
                    tickfont=dict(size=11, color="#cbd5e1"),
                ),
                legend=dict(orientation="h", y=1.02, x=1, xanchor="right"),
            )
            st.plotly_chart(fg, use_container_width=True)

    st.caption(
        "Note: Gamma proxy = OI × Gamma × Spot (Call − Put sign convention); "
        "reflects open-interest concentration, not verified dealer inventory."
    )

    prev_bar_amt = (
        calc_amt(
            cdf.iloc[:-1].reset_index(drop=True),
            tk,
            ib_bars,
            pamt,
            history_df=amt_history,
            crypto_session=asset in ("BTCUSD", "XAUTUSD"),
        )
        if len(cdf) >= 5 else None
    )

    render_options_shift_tracker(
        curr_opt,
        prev_opt,
        cexp,
        asset,
        as_of_cutoff_utc=as_of_cutoff_utc,
        curr_amt=amt,
        prev_bar_amt=prev_bar_amt,
    )
    st.markdown(f"#### Active Strikes Breakdown — What Option Traders Are Doing ({cexp})")
    p5 = curr_opt[curr_opt.get("expiry_date") == cexp].copy()
    if p5.empty:
        st.caption("No rows for selected expiry.")
    else:
        cut = options_cut_ist(asset)
        base_ok = (not base_opt.empty) and (
            pd.to_datetime(base_opt.get("snapshot_ts").iloc.__getitem__(0), utc=True) >= cut.tz_convert("UTC")
        )
        if base_ok:
            base_ist = pd.to_datetime(base_opt.get("snapshot_ts").iloc.__getitem__(0), utc=True).tz_convert("Asia/Kolkata")
            cyc_lbl = f"OI Δ since {base_ist:%H:%M} IST"
        else:
            cyc_lbl = "Cycle OI Δ (Cycle baseline unavailable)"

        if base_ok and cexp in base_opt.get("expiry_date").values:
            bsub = base_opt[base_opt.get("expiry_date") == cexp].loc[:, ("strike", "side", "oi")].rename(columns={"oi": "b_oi"})
            p5 = p5.merge(bsub, on=list(("strike", "side")), how="left")
            p5["b_oi"] = p5.get("b_oi").fillna(0.0)
            p5["cycle_oi_chg"] = p5.get("oi") - p5.get("b_oi")
        else:
            p5["cycle_oi_chg"] = np.nan

        if not prev_opt.empty and cexp in prev_opt.get("expiry_date").values:
            prev_exp_active = prev_opt[prev_opt.get("expiry_date") == cexp].copy()
            curr_exp_active = curr_opt[curr_opt.get("expiry_date") == cexp].copy()
            curr_ts_active = pd.to_datetime(curr_exp_active.get("snapshot_ts").iloc[0], utc=True)
            prev_ts_active = pd.to_datetime(prev_exp_active.get("snapshot_ts").iloc[0], utc=True)
            active_elapsed_min = (curr_ts_active - prev_ts_active).total_seconds() / 60.0
            paired_active = compute_paired_option_metrics(
                curr_exp_active, prev_exp_active, active_elapsed_min
            )
            if not paired_active.empty:
                metric_cols = [
                    "strike", "side", "p_oi", "oi_change", "residual_dV",
                    "theoretical_dV", "c_ltp", "p_ltp",
                ]
                p5 = p5.merge(
                    paired_active[metric_cols], on=["strike", "side"],
                    how="inner", validate="one_to_one",
                )
                p5["actual_dV"] = p5["c_ltp"] - p5["p_ltp"]
                p5["theo_dV"] = p5["theoretical_dV"]
                p5["oi_chg"] = p5["oi_change"]
                p5 = p5.drop(columns=["c_ltp", "p_ltp", "theoretical_dV", "oi_change"])
            else:
                p5 = p5.iloc[0:0].copy()
                p5["theo_dV"] = np.nan
                p5["actual_dV"] = np.nan
                p5["residual_dV"] = np.nan
                p5["oi_chg"] = np.nan
        else:
            p5 = p5.iloc[0:0].copy()
            p5["theo_dV"], p5["actual_dV"], p5["residual_dV"], p5["oi_chg"] = np.nan, np.nan, np.nan, np.nan

        def easy_action(r):
            actual_dv = pd.to_numeric(pd.Series([r.get("actual_dV")]), errors="coerce").iloc[0]
            oi_change = pd.to_numeric(pd.Series([r.get("oi_chg")]), errors="coerce").iloc[0]
            if pd.isna(actual_dv) or pd.isna(oi_change):
                return "Neutral / No Clear Change"
            if actual_dv > 0 and oi_change > 0:
                return "Premium Up + OI Up"
            if actual_dv > 0 and oi_change < 0:
                return "Premium Up + OI Down"
            if actual_dv < 0 and oi_change > 0:
                return "Premium Down + OI Up"
            if actual_dv < 0 and oi_change < 0:
                return "Premium Down + OI Down"
            return "Neutral / No Clear Change"

        if p5.empty:
            st.caption("No matched strike/side rows with complete adjacent-snapshot metrics.")
        else:
            p5["action"] = p5.apply(easy_action, axis=1)
            show_cols = [
                "strike", "side", "oi", "oi_chg", "cycle_oi_chg", "iv", "ltp",
                "delta", "gamma", "vega", "theta", "actual_dV", "theo_dV",
                "residual_dV", "action",
            ]
            show_cols = [c for c in show_cols if c in p5.columns]
            out_df = p5[show_cols].copy()
            if "iv" in out_df.columns:
                out_df["iv"] = (out_df["iv"] * 100.0).round(2)
            for c in ["oi", "oi_chg", "cycle_oi_chg"]:
                if c in out_df.columns:
                    out_df[c] = out_df[c].round(0)
            for c in ["ltp", "delta", "gamma", "vega", "theta", "actual_dV", "theo_dV", "residual_dV"]:
                if c in out_df.columns:
                    out_df[c] = out_df[c].round(4)
            out_df = out_df.sort_values("oi", ascending=False).head(12).sort_values(["side", "strike"]).reset_index(drop=True)

            def _color_action(v):
                if v in ("Premium Up + OI Up", "Premium Up + OI Down"):
                    return "color: #00e676; font-weight: 600;"
                if v in ("Premium Down + OI Up", "Premium Down + OI Down"):
                    return "color: #ef5350; font-weight: 600;"
                return "color: #ffb300;"

            snap_ist = pd.to_datetime(p5.get("ist_snap").iloc.__getitem__(0))
            st.caption(f"Latest Snapshot: {snap_ist:%d %b %H:%M} IST  |  {cyc_lbl}")
            st.dataframe(
                out_df.style.map(_color_action, subset=["action"]),
                use_container_width=True,
                hide_index=True,
            )

st.divider()
with st.expander("📜 Today's Session State Log (Bar-by-Bar Transitions)", expanded=True):
    log_rows = []
    previous_state = None
    log_has_oi = "futures_oi" in full_today_cdf.columns
    bar_minutes = 30 if asset in ("BTCUSD", "XAUTUSD") else 15
    effective_as_of_ts = (
        pd.to_datetime(as_of_cutoff_utc, utc=True)
        if as_of_cutoff_utc is not None else pd.Timestamp.now(tz="UTC")
    )
    session_start_utc = pd.to_datetime(
        full_today_cdf["candle_time"].iloc[0], utc=True
    ) if not full_today_cdf.empty else effective_as_of_ts
    log_cdf = full_today_cdf.copy()
    log_cdf["_bar_close_ts"] = (
        pd.to_datetime(log_cdf["candle_time"], utc=True)
        + pd.Timedelta(minutes=bar_minutes)
    )
    # Historical replay must not render bars later than its selected as-of cutoff.
    log_cdf = log_cdf[log_cdf["_bar_close_ts"] <= effective_as_of_ts].drop(
        columns=["_bar_close_ts"]
    ).reset_index(drop=True)

    options_history = (
        load_session_options_history(
            asset, cexp, session_start_utc, effective_as_of_ts
        )
        if cexp is not None else pd.DataFrame()
    )
    if not options_history.empty:
        options_history = options_history.sort_values("snapshot_ts").reset_index(drop=True)

    for i in range(4, len(log_cdf) + 1):
        sub_cdf = log_cdf.iloc[:i].copy().reset_index(drop=True)
        bar_amt = calc_amt(
            sub_cdf,
            tk,
            ib_bars,
            pamt,
            history_df=amt_history,
            crypto_session=asset in ("BTCUSD", "XAUTUSD"),
        )
        if bar_amt is None:
            continue

        bar_time = pd.to_datetime(sub_cdf["candle_time"].iloc[-1], utc=True)
        bar_close_ts = bar_time + pd.Timedelta(minutes=bar_minutes)
        bar_time_ist = bar_close_ts.tz_convert("Asia/Kolkata")
        bar_close = float(sub_cdf["close"].iloc[-1])
        state_display = str(bar_amt.get("main_st_display", bar_amt.get("main_st", "N/A")))
        shift_label = "🔄 State Shift" if previous_state is not None and state_display != previous_state else "—"
        previous_state = state_display

        if log_has_oi:
            oi_endpoints = pd.to_numeric(
                sub_cdf["futures_oi"].iloc[[-1, -3]]
                if len(sub_cdf) >= 3 else sub_cdf["futures_oi"].iloc[[-1]],
                errors="coerce",
            )
            lpx = float(sub_cdf["px_change"].iloc[-1])
            valid_oi_changes = pd.to_numeric(
                sub_cdf.get("oi_change"), errors="coerce"
            ).dropna()
            loi = float(valid_oi_changes.iloc[-1]) if not valid_oi_changes.empty else np.nan
            if len(sub_cdf) >= 3 and oi_endpoints.notna().all():
                oi_chg_2 = float(oi_endpoints.iloc[-1] - oi_endpoints.iloc[0])
                px_chg_2 = float(sub_cdf["close"].iloc[-1] - sub_cdf["close"].iloc[-3])
            elif asset == "NIFTY 50":
                oi_chg_2 = 0.0
                px_chg_2 = lpx
            else:
                oi_chg_2 = loi
                px_chg_2 = lpx

            if asset == "NIFTY 50" and (len(sub_cdf) < 3 or oi_endpoints.isna().any()):
                bar_dir = "Building OI Baseline"
            elif px_chg_2 > 0 and oi_chg_2 > 0:
                bar_dir = "Buying"
            elif px_chg_2 < 0 and oi_chg_2 > 0:
                bar_dir = "Selling"
            elif px_chg_2 > 0 and oi_chg_2 < 0:
                bar_dir = "Short Cover"
            elif px_chg_2 < 0 and oi_chg_2 < 0:
                bar_dir = "Unwinding"
            else:
                bar_dir = "Mixed / Flat"
            flow_value = (
                f"{oi_chg_2:+,.0f} ({bar_dir})"
                if pd.notna(oi_chg_2) else "—"
            )
        else:
            flow_value = f"{float(sub_cdf['volume'].iloc[-1]):,.0f}"

        z_series = (
            pd.to_numeric(sub_cdf["z_vnoi"], errors="coerce").dropna()
            if "z_vnoi" in sub_cdf.columns else pd.Series(dtype=float)
        )
        z_value = z_series.iloc[-1] if not z_series.empty else np.nan
        if asset == "NIFTY 50" and int(sub_cdf.get("oi_change", pd.Series(dtype=float)).notna().sum()) < 4:
            z_display = "Building OI Baseline (Waiting for 4 snapshots)"
        else:
            z_display = f"{float(z_value):+.2f}" if pd.notna(z_value) else "—"

        card4_display = "—"
        card5_display = "—"
        if not options_history.empty and cexp is not None:
            eligible = options_history[
                (options_history["snapshot_ts"] <= min(
                    bar_close_ts + pd.Timedelta(minutes=10), effective_as_of_ts
                ))
                & (options_history["snapshot_ts"] >= bar_close_ts - pd.Timedelta(minutes=45))
            ]
            if not eligible.empty:
                matched_ts = eligible["snapshot_ts"].max()
                matched_rows = eligible[eligible["snapshot_ts"] == matched_ts]
                bar_price_history = df[
                    pd.to_datetime(df["candle_time"], utc=True) <= bar_time
                ].copy()
                metrics = _session_options_metrics(
                    matched_rows, bar_close_ts, bar_price_history, asset
                )
                if metrics is not None:
                    pw, cw, ratio = (
                        metrics["put_wall"], metrics["call_wall"], metrics["cp_gamma"]
                    )
                    if pw is not None and cw is not None and ratio is not None:
                        g_sign = "+Gamma" if ratio >= 1.0 else "-Gamma"
                        card4_display = f"{pw:,.0f}–{cw:,.0f} ({ratio:.2f}x {g_sign})"
                    elif pw is not None and cw is not None:
                        card4_display = f"{pw:,.0f}–{cw:,.0f} (—)"
                    atm_iv = metrics["atm_iv"]
                    iv_diff = metrics["iv_diff_pct"]
                    skew = metrics["skew_25d"]
                    if (
                        atm_iv is not None and np.isfinite(atm_iv)
                        and iv_diff is not None and skew is not None
                    ):
                        card5_display = f"IV {atm_iv:.0f}% ({iv_diff:+.0f}%) | Skew {skew:+.1f}%"

        log_rows.append({
            "_sort_ts": bar_time,
            "Bar (IST)": f"{bar_time_ist:%H:%M}",
            "Close": bar_close,
            "Card 1: Market Structure (AMT)": state_display,
            "OVR / OTF": f"{bar_amt.get('med_ovr_4', 0.0):.0%} / {bar_amt.get('otf_label', '—')}",
            "Card 2: Futures Flow (2-Bar OI)" if log_has_oi else "Card 2: Volume": flow_value,
            "Card 3: Z-Score": z_display,
            "Card 4: Walls & C/P Gamma": card4_display,
            "Card 5: IV & 25Δ Skew": card5_display,
            "Shift": shift_label,
        })

    if not log_rows:
        st.caption("Today's session has fewer than four closed bars; the state log will populate when the minimum is met.")
    else:
        log_df = pd.DataFrame(log_rows).sort_values("_sort_ts", ascending=False).drop(columns=["_sort_ts"]).reset_index(drop=True)
        z_col = "Card 3: Z-Score"
        flow_col = "Card 2: Futures Flow (2-Bar OI)" if log_has_oi else "Card 2: Volume"
        visible_cols = [
            "Bar (IST)", "Close", "Card 1: Market Structure (AMT)",
            "OVR / OTF", flow_col, z_col,
            "Card 4: Walls & C/P Gamma", "Card 5: IV & 25Δ Skew", "Shift",
        ]

        def _state_log_color(value):
            text_value = str(value).upper()
            if "PULLBACK (UP)" in text_value:
                return "color: #69f0ae; font-weight: 600;"
            if "PULLBACK (DOWN)" in text_value:
                return "color: #ff8a80; font-weight: 600;"
            if "— UP" in text_value or "BULLISH REVERSAL" in text_value:
                return "color: #00e676; font-weight: 600;"
            if "— DOWN" in text_value or "BEARISH REVERSAL" in text_value:
                return "color: #ef5350; font-weight: 600;"
            if "BALANCE" in text_value or "RANGE" in text_value or "2-WAY" in text_value:
                return "color: #ffb300; font-weight: 600;"
            return "color: #cbd5e1;"

        def _z_log_color(value):
            try:
                numeric = float(str(value).replace("+", ""))
            except (TypeError, ValueError):
                return ""
            return "background-color: rgba(255,179,0,0.18); color: #ffb300; font-weight: 700;" if abs(numeric) >= 1.0 else ""

        def _gamma_log_color(value):
            if "+GAMMA" in str(value).upper():
                return "color: #00e676; font-weight: 600;"
            if "-GAMMA" in str(value).upper():
                return "color: #ef5350; font-weight: 600;"
            return ""

        styled_log = log_df[visible_cols].style.map(
            _state_log_color, subset=["Card 1: Market Structure (AMT)"]
        ).map(_z_log_color, subset=[z_col]).map(
            _gamma_log_color, subset=["Card 4: Walls & C/P Gamma"]
        )
        st.dataframe(styled_log, use_container_width=True, hide_index=True)

