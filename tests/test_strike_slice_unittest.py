import unittest
from datetime import datetime, timezone

from options_oi_tracker import select_chain_rows
from scripts.collect_xaut_options import select_rows as select_xaut_rows


def btc_ticker(symbol, product_id, kind):
    return {
        "symbol": symbol,
        "product_id": product_id,
        "contract_type": kind,
        "oi": "20",
        "quotes": {"mark_iv": "1.25"},
        "greeks": {"delta": "0.25" if kind == "call_options" else "-0.25"},
    }


def xaut_ticker(symbol, product_id, kind):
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


class StrikeSliceImageTests(unittest.TestCase):
    def test_btc_atm_plus_minus_eighteen_three_expiries(self):
        rows = []
        product_id = 1
        for expiry in ("061226", "071226", "081226"):
            for strike in range(50000, 75000, 500):
                for prefix, kind in (("C", "call_options"), ("P", "put_options")):
                    rows.append(btc_ticker(f"{prefix}-BTC-{strike}-{expiry}", product_id, kind))
                    product_id += 1
        selected = select_chain_rows(
            rows, 60000, datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        )
        self.assertEqual(len(selected), 222)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-06"}), 37)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-07"}), 37)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-08"}), 37)
        self.assertEqual({r["expiry_date"].isoformat() for r in selected}, {"2026-12-06", "2026-12-07", "2026-12-08"})

    def test_xaut_atm_plus_minus_eighteen_three_expiries(self):
        rows = []
        product_id = 1
        for expiry in ("061226", "071226", "081226"):
            for strike in range(50000, 75000, 500):
                for prefix, kind in (("C", "call_options"), ("P", "put_options")):
                    rows.append(xaut_ticker(f"{prefix}-XAUT-{strike}-{expiry}", product_id, kind))
                    product_id += 1
        selected = select_xaut_rows(
            rows, 60000, datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        )
        self.assertEqual(len(selected), 222)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-06"}), 37)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-07"}), 37)
        self.assertEqual(len({r["strike_price"] for r in selected if r["expiry_date"].isoformat() == "2026-12-08"}), 37)
        self.assertEqual({r["expiry_date"].isoformat() for r in selected}, {"2026-12-06", "2026-12-07", "2026-12-08"})


if __name__ == "__main__":
    unittest.main()
