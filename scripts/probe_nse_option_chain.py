#!/usr/bin/env python3
"""Read-only NSE NIFTY option-chain endpoint probe; performs no persistence."""
from __future__ import annotations

import sys
from datetime import datetime
from typing import Any

import requests

BASE = "https://www.nseindia.com"
CONTRACT_INFO_URL = f"{BASE}/api/option-chain-contract-info"
OPTION_CHAIN_URL = f"{BASE}/api/option-chain-v3"
TIMEOUT_SECONDS = 15
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Referer": f"{BASE}/option-chain",
    "Origin": BASE,
}


def json_response(session: requests.Session, label: str, url: str,
                  params: dict[str, str] | None = None) -> dict[str, Any]:
    response = session.get(url, params=params, timeout=TIMEOUT_SECONDS)
    print(f"{label} HTTP status: {response.status_code}")
    print(f"{label} Content-Type: {response.headers.get('Content-Type', '(missing)')}")
    if response.status_code != 200:
        preview = response.text[:240].replace("\\n", " ")
        print(f"{label} non-200 response preview: {preview!r}")
        response.raise_for_status()
        raise RuntimeError(f"{label} returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        preview = response.text[:240].replace("\\n", " ")
        raise RuntimeError(f"{label} returned HTTP 200 but invalid JSON: {preview!r}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} JSON root is {type(payload).__name__}, expected object")
    print(f"{label} top-level JSON keys: {sorted(payload.keys())}")
    return payload


def expiry_list(payload: dict[str, Any]) -> list[str]:
    records = payload.get("records")
    candidates = payload.get("expiryDates")
    if not isinstance(candidates, list) and isinstance(records, dict):
        candidates = records.get("expiryDates")
    if not isinstance(candidates, list):
        raise RuntimeError(
            "Could not find expiryDates as a list at JSON root or records.expiryDates"
        )
    return [str(value) for value in candidates if value]


def parse_expiry(value: str) -> datetime:
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise ValueError(f"Unsupported NSE expiry date format: {value!r}")


def first_option_row(payload: dict[str, Any]) -> dict[str, Any] | None:
    records = payload.get("records")
    data = records.get("data") if isinstance(records, dict) else None
    if not isinstance(data, list):
        data = payload.get("data")
    if not isinstance(data, list):
        return None
    return next((row for row in data if isinstance(row, dict)), None)


def main() -> int:
    print("NSE NIFTY OPTION CHAIN — READ-ONLY MANUAL PROBE")
    print(f"Timeout per HTTP request: {TIMEOUT_SECONDS}s")
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        print(f"\nCookie warm-up: GET {BASE}/option-chain")
        warmup = session.get(f"{BASE}/option-chain", timeout=TIMEOUT_SECONDS)
        print(f"Homepage HTTP status: {warmup.status_code}")
        print(f"Cookies received: {len(session.cookies)}")
        if warmup.status_code != 200:
            print("Stopping: NSE homepage did not return HTTP 200; cookie handshake unavailable.")
            return 1

        contract = json_response(
            session,
            "Contract-info",
            CONTRACT_INFO_URL,
            params={"symbol": "NIFTY"},
        )
        expiries = expiry_list(contract)
        if not expiries:
            raise RuntimeError("NSE contract-info response contained no expiry dates")
        nearest = min(expiries, key=parse_expiry)
        print(f"Expiry dates returned: {expiries}")
        print(f"Nearest expiry selected: {nearest}")

        chain = json_response(
            session,
            "Option-chain",
            OPTION_CHAIN_URL,
            params={"type": "Indices", "symbol": "NIFTY", "expiry": nearest},
        )
        records = chain.get("records")
        if isinstance(records, dict):
            print(f"Option-chain records keys: {sorted(records.keys())}")
            if "underlyingValue" in records:
                print(f"records.underlyingValue: {records['underlyingValue']}")
        elif "underlyingValue" in chain:
            print(f"underlyingValue: {chain['underlyingValue']}")

        row = first_option_row(chain)
        if row is None:
            print("No first data row found under records.data or data.")
        else:
            print(f"First data row keys: {sorted(row.keys())}")
            for side in ("CE", "PE"):
                side_data = row.get(side)
                if isinstance(side_data, dict):
                    print(f"First row {side} fields: {sorted(side_data.keys())}")
                    wanted = (
                        "openInterest",
                        "changeinOpenInterest",
                        "impliedVolatility",
                        "strikePrice",
                    )
                    print(
                        f"First row {side} requested values: "
                        + repr({key: side_data.get(key) for key in wanted if key in side_data})
                    )
                else:
                    print(f"First row {side}: absent")
        print("\nProbe completed. No database, file, or service writes were performed.")
        return 0
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        print(f"HTTP request failed: status={status}; {exc}")
        return 1
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        print(f"PROBE FAILED: {type(exc).__name__}: {exc}")
        return 1
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
