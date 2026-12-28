"""Safety and execution regressions for the unvalidated research strategy."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest


STRATEGY_PATH = Path(__file__).resolve().parents[1] / "strategy.py"
SPEC = importlib.util.spec_from_file_location("research_strategy", STRATEGY_PATH)
strategy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(strategy)


def completed_bars():
    cursor = date(2026, 11, 13)
    days = []
    while len(days) < 250:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    result = []
    previous = 10.0
    changes = (0.004, 0.003, -0.002, 0.003, -0.001)
    for i, day in enumerate(reversed(days)):
        close = previous * (1 + changes[i % len(changes)])
        volume = 35_000_000 if i >= 245 else 25_000_000
        result.append({"date": day.isoformat(), "open": previous,
                       "high": max(close, previous) * 1.009,
                       "low": min(close, previous) * 0.991,
                       "close": close, "volume": volume,
                       "amount": volume * (previous + close) / 2})
        previous = close
    return result


class TradingSafetyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 16, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        self.stock = {"symbol": "sh600000", "name": "研究样本", "float_cap": 20_000_000_000, "pe": 20}
        self.bars = completed_bars()
        self.setup = strategy.analyze_setup(self.stock, self.bars, self.bars, self.now.date())
        self.assertTrue(self.setup["eligible"], self.setup["reasons"])
        self.price = self.setup["entry_price"]
        previous_close = self.bars[-1]["close"]
        self.quote = {"symbol": "600000.SH", "price": self.price, "prev_close": previous_close,
                      "timestamp": self.now.isoformat(), "bid": self.price - .01,
                      "ask": self.price, "bid_volume": 20000, "ask_volume": 20000,
                      "volume": 10000000, "limit_up": round(previous_close * 1.1, 2),
                      "limit_down": round(previous_close * .9, 2)}

    def test_today_or_future_bar_rejected_instead_of_filtered(self):
        for bad_date in ("2026-11-16", "2026-11-17"):
            bars = deepcopy(self.bars)
            bars[-1]["date"] = bad_date
            with self.subTest(date=bad_date):
                result = strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())
                self.assertFalse(result["eligible"])
                self.assertTrue(any("时间泄漏" in reason for reason in result["reasons"]))

    def test_future_benchmark_and_duplicate_dates_rejected(self):
        benchmark = deepcopy(self.bars)
        benchmark[-1]["date"] = "2026-11-16"
        self.assertFalse(strategy.analyze_setup(self.stock, self.bars, benchmark, self.now.date())["eligible"])
        bars = deepcopy(self.bars)
        bars[-1]["date"] = bars[-2]["date"]
        self.assertFalse(strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())["eligible"])

    def test_old_matching_stock_and_benchmark_cannot_create_fresh_setup(self):
        later = self.now.date() + timedelta(days=14)
        result = strategy.analyze_setup(self.stock, self.bars, self.bars, later)
        self.assertFalse(result["eligible"])
        self.assertTrue(any("10 个自然日" in reason for reason in result["reasons"]))

    def test_bad_dates_and_nonfinite_data_fail_closed(self):
        for bad_date in (None, "not-a-date", float("nan")):
            with self.subTest(bad_date=bad_date):
                self.assertFalse(strategy.analyze_setup(self.stock, self.bars, self.bars, bad_date)["eligible"])
        for value in (float("nan"), float("inf"), 10 ** 1000):
            bars = deepcopy(self.bars)
            bars[-1]["close"] = value
            with self.subTest(value_type=type(value).__name__):
                self.assertFalse(strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())["eligible"])
        bad_bars = deepcopy(self.bars)
        bad_bars[-1] = None
        self.assertFalse(strategy.analyze_setup(self.stock, bad_bars, self.bars, self.now.date())["eligible"])

    def test_possible_split_is_not_interpreted_as_an_entry(self):
        bars = deepcopy(self.bars)
        for bar in bars[-5:]:
            for field in ("open", "high", "low", "close"):
                bar[field] /= 2
        result = strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())
        self.assertFalse(result["eligible"])
        self.assertTrue(result["metrics"]["suspected_raw_price_gap"])

    def test_stock_amount_bound_is_explicit_and_never_a_reported_amount(self):
        bars = deepcopy(self.bars)
        for bar in bars:
            bar.update(amount=None, amount_lower_bound=bar["low"] * bar["volume"],
                       adjustment="none", source="raw_stock_test_feed")
        result = strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())
        self.assertTrue(result["eligible"], result["reasons"])
        self.assertEqual(result["metrics"]["liquidity_amount_basis"], "conservative_lower_bound")
        self.assertIsNone(result["metrics"]["median_amount_20"])
        self.assertGreaterEqual(result["metrics"]["liquidity_amount_median_20"], 200_000_000)
        self.assertIsNone(bars[-1]["amount"])

    def test_missing_unsupported_or_insufficient_stock_amount_cannot_qualify(self):
        for updates in (
                {"amount": None},
                {"amount": None, "adjustment": "qfq", "amount_lower_bound": 500_000_000},
                {"amount": None, "adjustment": "none", "amount_lower_bound": float("nan")},
                {"amount": None, "adjustment": "none", "amount_lower_bound": 1_000_000_000},
                {"amount": None, "adjustment": "none", "amount_lower_bound": 199_000_000}):
            bars = deepcopy(self.bars)
            for bar in bars:
                bar.update(updates)
            with self.subTest(updates=updates):
                self.assertFalse(strategy.analyze_setup(self.stock, bars, self.bars, self.now.date())["eligible"])

    def test_index_trend_never_requires_or_invents_an_amount_bound(self):
        benchmark = deepcopy(self.bars)
        for bar in benchmark:
            bar["amount"] = None
        result = strategy.analyze_setup(self.stock, self.bars, benchmark, self.now.date())
        self.assertTrue(result["eligible"], result["reasons"])
        self.assertNotIn("amount_lower_bound", benchmark[-1])

    def test_risk_warning_or_non_main_board_cannot_enter(self):
        for changes in ({"name": "*ST 样本"}, {"name": "退市样本"}, {"symbol": "sz300001"}, {"symbol": "sh688001"}, {"symbol": "920001"}):
            with self.subTest(changes=changes):
                result = strategy.analyze_setup({**self.stock, **changes}, self.bars, self.bars, self.now.date())
                self.assertFalse(result["eligible"])

    def test_entry_requires_fresh_same_day_quotes_and_current_setup(self):
        self.assertTrue(strategy.entry_signal(self.setup, self.quote, self.now)["triggered"])
        for timestamp in (self.now - timedelta(seconds=61), self.now - timedelta(days=1), self.now + timedelta(seconds=1)):
            quote = {**self.quote, "timestamp": timestamp.isoformat()}
            with self.subTest(timestamp=timestamp):
                self.assertFalse(strategy.entry_signal(self.setup, quote, self.now)["triggered"])
        old_setup = {**self.setup, "as_of_date": "2026-11-13"}
        self.assertFalse(strategy.entry_signal(old_setup, self.quote, self.now)["triggered"])

    def test_limit_up_and_absent_asks_do_not_assume_a_buy_fill(self):
        for updates in ({"limit_up": self.price}, {"ask": 0, "ask_volume": 0}, {"ask_volume": None}):
            with self.subTest(updates=updates):
                self.assertFalse(strategy.entry_signal(self.setup, {**self.quote, **updates}, self.now)["triggered"])

    def test_ex_dividend_reference_change_blocks_old_entry_levels(self):
        quote = {**self.quote, "prev_close": self.quote["prev_close"] - 0.10}
        result = strategy.entry_signal(self.setup, quote, self.now)
        self.assertFalse(result["triggered"])
        self.assertIn("疑似除权", result["reason"])

    def position(self, **updates):
        return {"symbol": "600000", "entry_date": "2026-11-13", "entry_price": self.price,
                "stop_price": self.price * .95, "high_water_price": self.price, **updates}

    def test_t_plus_one_preserves_risk_alert_but_blocks_sale(self):
        position = self.position(entry_date="2026-11-16")
        quote = {**self.quote, "price": self.price * .94}
        result = strategy.exit_signal(position, quote, self.bars, self.now)
        self.assertTrue(result["triggered"])
        self.assertTrue(result["blocked"])
        self.assertIn("T+1", result["reason"])

    def test_limit_down_without_bids_blocks_even_when_stop_triggered(self):
        quote = {**self.quote, "price": self.quote["limit_down"], "bid": 0, "bid_volume": 0}
        result = strategy.exit_signal(self.position(), quote, self.bars, self.now)
        self.assertTrue(result["triggered"])
        self.assertTrue(result["blocked"])
        self.assertIn("跌停", result["reason"])

    def test_trailing_stop_survives_peak_change_without_ever_lowering(self):
        position = self.position(entry_price=10, stop_price=10.7, high_water_price=11.5)
        quote = {**self.quote, "price": 10.6, "prev_close": 11.0, "bid": 10.6}
        result = strategy.exit_signal(position, quote, self.bars, self.now)
        self.assertEqual(result["stop_price"], 10.7)
        self.assertTrue(result["triggered"])
        self.assertFalse(result["blocked"])

    def test_bad_technical_bars_do_not_disable_existing_stop(self):
        future_bars = deepcopy(self.bars)
        future_bars[-1]["date"] = "2026-11-17"
        quote = {**self.quote, "price": self.price * .94}
        result = strategy.exit_signal(self.position(), quote, future_bars, self.now)
        self.assertTrue(result["triggered"])
        self.assertIn("时间泄漏", result["technical_data_reason"])

    def test_stale_exit_quote_is_not_presented_as_executable(self):
        quote = {**self.quote, "price": self.price * .94,
                 "timestamp": (self.now - timedelta(seconds=61)).isoformat()}
        result = strategy.exit_signal(self.position(), quote, self.bars, self.now)
        self.assertFalse(result["triggered"])
        self.assertTrue(result["blocked"])

    def test_ambiguous_or_invalid_quote_timestamps_do_not_trigger(self):
        for timestamp in ("2026-11-16T10:00:00", "not-a-time", None, float("nan")):
            quote = {**self.quote, "timestamp": timestamp}
            with self.subTest(timestamp=timestamp):
                self.assertFalse(strategy.entry_signal(self.setup, quote, self.now)["triggered"])
                self.assertTrue(strategy.exit_signal(self.position(), quote, self.bars, self.now)["blocked"])

    def test_old_technical_history_does_not_disable_price_stop(self):
        now = self.now + timedelta(days=14)
        quote = {**self.quote, "price": self.price * .94, "timestamp": now.isoformat()}
        result = strategy.exit_signal(self.position(), quote, self.bars, now)
        self.assertTrue(result["triggered"])
        self.assertIn("10 个自然日", result["technical_data_reason"])


if __name__ == "__main__":
    unittest.main()
