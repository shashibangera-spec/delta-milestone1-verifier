from datetime import datetime, timezone

from scripts.collect_xaut_options import select_rows


def ticker(symbol, product_id, kind, strike):
    return {
        "symbol": symbol,
        "product_id": product_id,
        "contract_type": kind,
        "oi": "20",
        "oi_value_usd": "100000",
        "quotes": {"mark_iv": "1.25"},
        "greeks": {"delta": "0.25" if kind == "call_options" else "-0.25"},
        "volume": 1,
    }


def test_xaut_selects_atm_plus_minus_eighteen_for_three_nearest_expiries():
    rows = []
    product_id = 1
    for expiry in ("291126", "301126", "011226"):
        for strike in range(50000, 75000, 500):
            for prefix, kind in (("C", "call_options"), ("P", "put_options")):
                rows.append(ticker(f"{prefix}-XAUT-{strike}-{expiry}", product_id, kind, strike))
                product_id += 1

    selected = select_rows(
        rows,
        59418,
        datetime(2026, 11, 28, 18, tzinfo=timezone.utc),
    )

    assert len(selected) == 222
    assert {row["expiry_date"].isoformat() for row in selected} == {
        "2026-11-29", "2026-11-30", "2026-12-01"
    }
    for expiry in ("2026-11-29", "2026-11-30", "2026-12-01"):
        expiry_rows = [row for row in selected if row["expiry_date"].isoformat() == expiry]
        assert len({row["strike_price"] for row in expiry_rows}) == 37
        assert len(expiry_rows) == 74
    assert {row["expiry_date"].isoformat() for row in selected} == {"2026-11-29", "2026-11-30", "2026-12-01"}


def test_xaut_slice_keeps_all_listed_strikes_when_chain_is_narrower_than_window():
    rows = [
        ticker("C-XAUT-59000-291126", 1, "call_options", 59000),
        ticker("P-XAUT-59000-291126", 2, "put_options", 59000),
        ticker("C-XAUT-60000-291126", 3, "call_options", 60000),
        ticker("P-XAUT-60000-291126", 4, "put_options", 60000),
    ]
    selected = select_rows(rows, 59500, datetime(2026, 11, 28, 18, tzinfo=timezone.utc))
    assert len(selected) == 4
