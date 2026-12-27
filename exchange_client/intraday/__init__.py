"""5m intraday setup engine (see docs/trading_assistant_spec.md).

Pure modules: closed candles in, setups / trade plans out. No DB, exchange or
network calls, so the live SignalGenerator path and the backtest replay import
exactly the same code.
"""
