"""Download raw Binance spot klines into the LOCAL research DB.

Stores plain OHLCV (no indicators) in `binance_klines`, which is a research-only
table created here on demand — it is NOT part of the alembic schema and is never
written to prod.

    python Tools/download_binance_klines.py --symbol SOLUSDT --interval 5 --days 365
"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

from services.candle_fetcher import fetch_klines

DDL = """
CREATE TABLE IF NOT EXISTS binance_klines (
    symbol     text        NOT NULL,
    interval   text        NOT NULL,
    open_time  timestamptz NOT NULL,
    open       double precision NOT NULL,
    high       double precision NOT NULL,
    low        double precision NOT NULL,
    close      double precision NOT NULL,
    volume     double precision NOT NULL,
    PRIMARY KEY (symbol, interval, open_time)
)
"""

UPSERT = """
INSERT INTO binance_klines (symbol, interval, open_time, open, high, low, close, volume)
VALUES (:symbol, :interval, :open_time, :open, :high, :low, :close, :volume)
ON CONFLICT (symbol, interval, open_time) DO UPDATE SET
    open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
    close = EXCLUDED.close, volume = EXCLUDED.volume
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SOLUSDT", help="Binance symbol, e.g. SOLUSDT")
    ap.add_argument("--interval", default="5", help="minutes: 1,5,15,30,60,240 or 1D")
    ap.add_argument("--days", type=int, default=365)
    args = ap.parse_args()

    load_dotenv()
    url = os.environ.get("DATABASE_URL_LOCAL")
    if not url or "localhost" not in url:
        sys.exit("DATABASE_URL_LOCAL must point at the local DB")

    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=args.days)
    print(f"fetching {args.symbol} {args.interval}m {start:%Y-%m-%d} -> {end:%Y-%m-%d %H:%M}")
    candles, report = fetch_klines(args.symbol, args.interval, start, end,
                                   source_symbol=args.symbol)
    # Drop the still-forming bar.
    step = timedelta(minutes=int(args.interval)) if args.interval != "1D" else timedelta(days=1)
    candles = [c for c in candles if c.open_time + step <= end]
    print(report.describe())

    eng = create_engine(url)
    rows = [dict(symbol=args.symbol, interval=args.interval, open_time=c.open_time,
                 open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume)
            for c in candles]
    with eng.begin() as conn:
        conn.execute(text(DDL))
        for i in range(0, len(rows), 5000):
            conn.execute(text(UPSERT), rows[i:i + 5000])
    print(f"stored {len(rows)} rows in binance_klines")


if __name__ == "__main__":
    main()
