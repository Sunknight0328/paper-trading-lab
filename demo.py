"""Replay a synthetic two-session example in an isolated temporary ledger."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from paper import CST, Ledger, LedgerError


def quote(at, price):
    return {
        "symbol": "sh600000", "name": "Synthetic fixture", "timestamp": at.isoformat(),
        "price": price, "prev_close": 10.0, "ask": round(price + 0.01, 2),
        "bid": round(price - 0.01, 2), "ask_volume": 10000, "bid_volume": 10000,
        "limit_down": 9.0, "limit_up": 11.0,
    }


def replay(path):
    ledger = Ledger(path, initial_cash=50000)
    morning = datetime(2025, 4, 8, 10, tzinfo=CST)
    asset = "sh600000"
    order = ledger.buy(asset, "Synthetic fixture", 500, 10.0, 9.5, quote(morning, 10.0), morning)
    print(f"Day 1 | buy 500 @ {order['price']:.2f} | fees {order['total_fees']:.2f}")
    later = morning + timedelta(minutes=1)
    try:
        ledger.sell(asset, quote(later, 10.1), later)
    except LedgerError as exc:
        if "T+1" not in str(exc):
            raise
        print("Day 1 | same-day sale rejected by the T+1 rule")
    else:
        raise RuntimeError("Unexpected same-day fill")

    close = morning.replace(hour=15)
    ledger.record_close({asset: quote(close, 10.0)}, close + timedelta(minutes=5))
    reopened = Ledger(path)
    tomorrow = morning + timedelta(days=1)
    sale = reopened.sell(asset, quote(tomorrow, 9.9), tomorrow)
    print(f"Day 2 | sell 500 @ {sale['price']:.2f} | fees {sale['total_fees']:.2f}")
    cash = reopened.state["cash"]
    print(f"Day 2 | realized P&L {sale['realized_pnl']:.2f} | closing cash {cash:.2f}")
    if round(cash - 50000, 2) != sale["realized_pnl"]:
        raise RuntimeError("Cash and realized P&L disagree")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        replay(Path(folder) / "example.json")
