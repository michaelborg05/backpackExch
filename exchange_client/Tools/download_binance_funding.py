"""Download Binance USDT-M perp funding-rate history into the LOCAL research DB.

    python Tools/download_binance_funding.py --symbols SOLUSDT BTCUSDT --days 1900
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

DDL = """
CREATE TABLE IF NOT EXISTS binance_funding (
    symbol        text        NOT NULL,
    funding_time  timestamptz NOT NULL,
    rate          double precision NOT NULL,
    PRIMARY KEY (symbol, funding_time)
)
"""


def fetch(symbol, start_ms, end_ms):
    out, cur = [], start_ms
    while cur < end_ms:
        qs = urllib.parse.urlencode({"symbol": symbol, "startTime": cur,
                                     "endTime": end_ms, "limit": 1000})
        req = urllib.request.Request(f"https://fapi.binance.com/fapi/v1/fundingRate?{qs}",
                                     headers={"User-Agent": "research-client/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.loads(r.read().decode())
        if not batch:
            break
        out += batch
        nxt = batch[-1]["fundingTime"] + 1
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(0.3)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["SOLUSDT", "BTCUSDT"])
    ap.add_argument("--days", type=int, default=1900)
    args = ap.parse_args()
    load_dotenv()
    url = os.environ["DATABASE_URL_LOCAL"]
    assert "localhost" in url
    eng = create_engine(url)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    with eng.begin() as conn:
        conn.execute(text(DDL))
    for s in args.symbols:
        rows = fetch(s, int(start.timestamp() * 1000), int(end.timestamp() * 1000))
        recs = [dict(symbol=s, t=datetime.fromtimestamp(r["fundingTime"] / 1000, tz=timezone.utc),
                     rate=float(r["fundingRate"])) for r in rows]
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO binance_funding VALUES (:symbol, :t, :rate) "
                              "ON CONFLICT DO NOTHING"), recs)
        print(f"{s}: {len(recs)} funding prints")


if __name__ == "__main__":
    main()
