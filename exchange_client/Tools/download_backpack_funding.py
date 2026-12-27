"""Download Backpack perp funding-rate history (public API) into the LOCAL research DB.

    python Tools/download_backpack_funding.py --symbols SOL BTC ETH
    python Tools/download_backpack_funding.py            # all default symbols

Backpack settles funding hourly; each row is one interval's rate (fraction of
notional, + = longs pay shorts). Stored in `backpack_funding`, a research-only
table created here on demand (not part of the alembic schema).
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

DDL = """
CREATE TABLE IF NOT EXISTS backpack_funding (
    symbol        text        NOT NULL,
    funding_time  timestamptz NOT NULL,
    rate          double precision NOT NULL,
    PRIMARY KEY (symbol, funding_time)
)
"""
UPSERT = """
INSERT INTO backpack_funding (symbol, funding_time, rate) VALUES (:s, :t, :r)
ON CONFLICT (symbol, funding_time) DO UPDATE SET rate = EXCLUDED.rate
"""
DEFAULT = ["AAVE", "BNB", "BTC", "DOGE", "ETH", "JTO", "LDO", "LINK", "PYTH", "SEI", "SOL",
           "STRK", "SUI", "TRX", "UNI", "WLD", "W", "XRP", "ZEC", "kBONK", "kPEPE", "kSHIB"]
URL = "https://api.backpack.exchange/api/v1/fundingRates"
PAGE = 1000


def fetch_all(perp: str) -> list:
    rows, offset = [], 0
    while True:
        qs = urllib.parse.urlencode({"symbol": perp, "limit": PAGE, "offset": offset})
        req = urllib.request.Request(f"{URL}?{qs}", headers={"User-Agent": "research-client"})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    page = json.loads(r.read())
                break
            except Exception as e:                      # transient network / rate limit
                if attempt == 4:
                    raise
                time.sleep(2 * (attempt + 1))
        if not page:
            return rows
        rows += page
        if len(page) < PAGE:
            return rows
        offset += PAGE
        time.sleep(0.2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=DEFAULT, help="base assets, e.g. SOL kPEPE")
    a = ap.parse_args()
    load_dotenv()
    url = os.environ["DATABASE_URL_LOCAL"]
    assert "localhost" in url, "DATABASE_URL_LOCAL must point at the local DB"
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text(DDL))
    for base in a.symbols:
        perp = f"{base}_USDC_PERP"
        rows = fetch_all(perp)
        recs = [{"s": base, "r": float(x["fundingRate"]),
                 "t": datetime.fromisoformat(x["intervalEndTimestamp"]).replace(tzinfo=timezone.utc)}
                for x in rows]
        with eng.begin() as c:
            if recs:
                c.execute(text(UPSERT), recs)
        span = f"{min(r['t'] for r in recs):%Y-%m-%d} -> {max(r['t'] for r in recs):%Y-%m-%d}" if recs else "-"
        print(f"{perp}: {len(recs)} intervals  {span}", flush=True)
    eng.dispose()


if __name__ == "__main__":
    main()
