"""Offline tests of financial units, timestamps, and fail-closed source handling."""

from datetime import datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from market_data import (CST, MarketDataError, Provider, _parse_klines,
                         _parse_universe_row, _parse_sina_universe_row, _parse_sina_klines,
                         is_mainboard_symbol, is_quote_fresh,
                         normalize_symbol, parse_tencent_quote, quote_age_seconds)


def quote_fields(code="600000"):
    row = [""] * 88
    for index, value in {
        0: "1", 1: "测试样本", 2: code, 3: "10.40", 4: "10.21", 5: "10.19",
        6: "761573", 9: "10.39", 10: "2250", 19: "10.40", 20: "523",
        30: "20261113161444", 33: "10.44", 34: "10.12",
        35: "10.40/761573/786507841", 37: "78651", 38: "0.23", 39: "6.69",
        44: "3463.81", 45: "3463.81", 47: "11.23", 48: "9.19", 57: "78650.7841",
    }.items():
        row[index] = value
    return row


def universe_row(code="600000", market=1):
    return {"f12": code, "f13": market, "f14": "股票", "f2": 10.4,
            "f18": 10.21, "f21": 346381000000, "f20": 346381000000,
            "f5": 761573, "f6": 786507841, "f8": .23, "f9": 6.69,
            "f124": 1794557513}


class MarketDataTests(unittest.TestCase):
    def test_normalizes_symbols_but_filters_other_boards(self):
        self.assertEqual(normalize_symbol("600000.SH"), "sh600000")
        self.assertEqual(normalize_symbol("000001"), "sz000001")
        for symbol in ["sh600000", "sh601398", "sh603001", "sh605001", "sz002001", "sz001001"]:
            self.assertTrue(is_mainboard_symbol(symbol))
        for symbol in ["sh688001", "sz300001", "bj920001", "sh000001", "sh900901"]:
            self.assertFalse(is_mainboard_symbol(symbol))
        with self.assertRaises(ValueError):
            normalize_symbol("sh600000&inject=true")

    def test_quote_units_and_precision(self):
        quote = parse_tencent_quote("sh600000", quote_fields())
        self.assertEqual(quote["volume"], 76157300)
        self.assertAlmostEqual(quote["amount"], 786507841)
        self.assertEqual(quote["bid_volume"], 225000)
        self.assertEqual(quote["ask_volume"], 52300)
        self.assertEqual(quote["float_cap"], 346381000000)
        self.assertEqual(quote["timestamp"], "2026-11-13T16:14:44+08:00")
        self.assertEqual(quote["limit_down"], 9.19)

    def test_missing_fields_never_become_prices_or_live_timestamps(self):
        row = quote_fields()
        for field in (3, 9, 19, 30, 35, 37, 44, 57):
            row[field] = "--"
        row[39] = "-5.4"
        quote = parse_tencent_quote("sh600000", row)
        for field in ("price", "bid", "ask", "timestamp", "amount", "float_cap"):
            self.assertIsNone(quote[field])
        self.assertEqual(quote["pe"], -5.4)
        self.assertFalse(is_quote_fresh(quote))

    def test_quote_identity_mismatch_is_rejected(self):
        with self.assertRaises(MarketDataError):
            parse_tencent_quote("sz000001", quote_fields())

    def test_stale_and_future_quotes_are_not_fresh(self):
        quote = {"timestamp": "2026-11-16T09:30:00+08:00"}
        self.assertTrue(is_quote_fresh(quote, 90, datetime(2026, 11, 16, 9, 31, tzinfo=CST)))
        self.assertFalse(is_quote_fresh(quote, 90, datetime(2026, 11, 16, 9, 32, tzinfo=CST)))
        self.assertFalse(is_quote_fresh(quote, 90, datetime(2026, 11, 16, 9, 29, tzinfo=CST)))
        self.assertIsNone(quote_age_seconds({"timestamp": "2026-11-16T09:30:00"}))

    def test_universe_and_history_financial_units_agree(self):
        stock = _parse_universe_row(universe_row())
        bars = _parse_klines([
            "2026-11-13,10.19,10.40,10.44,10.12,761573,786507841.00,3.13,1.86,0.19,0.23",
            "2026-11-12,10.14,10.21,10.24,10.03,500817,508447361.00,2.06,0.39,0.04,0.15",
        ], "none")
        self.assertEqual(bars[0]["date"], "2026-11-12")
        self.assertEqual(bars[-1]["volume"], stock["volume"])
        self.assertEqual(bars[-1]["amount"], stock["amount"])
        self.assertEqual(bars[-1]["close"], stock["price"])
        self.assertEqual(bars[-1]["adjustment"], "none")

    def test_bad_or_duplicate_history_fails_closed(self):
        row = "2026-11-13,10.19,10.40,10.44,10.12,761573,786507841"
        with self.assertRaises(MarketDataError):
            _parse_klines([row, row], "none")
        with self.assertRaises(MarketDataError):
            _parse_klines(["2026-11-13,10.19,10.40,10.00,10.12,5,100"], "none")

    def test_universe_pagination_is_complete_and_not_handpicked(self):
        first = [universe_row(f"600{i:03d}") for i in range(100)]
        second = [universe_row("000001", 0), universe_row("688001")]
        provider = Provider(min_interval=0)
        with patch.object(provider, "_get_json", side_effect=[
            {"rc": 0, "data": {"total": 102, "diff": first}},
            {"rc": 0, "data": {"total": 102, "diff": second}},
        ]) as fetch:
            result = provider.universe()
        self.assertEqual(len(result), 101)
        self.assertNotIn("sh688001", [row["symbol"] for row in result])
        self.assertEqual(provider.last_universe_meta["received_total"], 102)
        self.assertEqual(fetch.call_args_list[1].args[1]["pn"], 2)

    def test_partial_universe_fails_and_does_not_return_candidates(self):
        provider = Provider(min_interval=0)
        with patch.object(provider, "_get_json", return_value={
            "rc": 0, "data": {"total": 200, "diff": [universe_row()]},
        }):
            with self.assertRaises(MarketDataError):
                provider._universe_eastmoney()
        self.assertIsNone(provider.last_universe_meta)

    def test_missing_quote_in_batch_is_an_error(self):
        provider = Provider(min_interval=0)
        text = 'v_sh600000="' + "~".join(quote_fields()) + '";'
        with patch.object(provider, "_request", return_value=text):
            with self.assertRaises(MarketDataError):
                provider.quotes(["sh600000", "sz000001"])

    def test_history_requests_raw_prices_by_default(self):
        provider = Provider(min_interval=0)
        payload = {"rc": 0, "data": {"code": "600000", "klines": [
            "2026-11-13,10.19,10.40,10.44,10.12,761573,786507841"]}}
        with patch.object(provider, "_get_json", return_value=payload) as fetch:
            provider.history("sh600000", 300)
            self.assertEqual(fetch.call_args.args[1]["fqt"], 0)
            adjusted = provider.history_adjusted("sh600000", 300)
            self.assertEqual(fetch.call_args.args[1]["fqt"], 1)
            self.assertEqual(adjusted[0]["adjustment"], "qfq")

    def test_source_json_error_does_not_pass(self):
        provider = Provider(min_interval=0)
        with patch.object(provider, "_request", return_value=json.dumps({"rc": -1})):
            with self.assertRaises(MarketDataError):
                provider._universe_eastmoney()

    def test_sina_units_and_no_fabricated_date(self):
        row = _parse_sina_universe_row({"symbol": "sh600000", "code": "600000",
            "name": "测试样本", "trade": "10.4", "settlement": "10.21",
            "volume": 76157300, "amount": 786507841, "mktcap": 34638100,
            "nmc": 34638100, "ticktime": "15:30:02", "per": "6.69"})
        self.assertEqual(row["volume"], 76157300)
        self.assertEqual(row["amount"], 786507841)
        self.assertEqual(row["float_cap"], 346381000000)
        self.assertIsNone(row["timestamp"])
        self.assertFalse(is_quote_fresh(row))

    def test_complete_sina_fallback_is_explicit(self):
        rows = [{"symbol": "sh600000", "code": "600000", "name": "股票"},
                {"symbol": "bj920000", "code": "920000", "name": "北交所"},
                {"symbol": "sz300001", "code": "300001", "name": "创业板"}]
        provider = Provider(min_interval=0)
        with patch.object(provider, "_universe_eastmoney", side_effect=MarketDataError("HTTP 502")):
            with patch.object(provider, "_get_sina_json", side_effect=["3", rows, "3"]):
                stocks = provider.universe()
        self.assertEqual([s["symbol"] for s in stocks], ["sh600000"])
        self.assertEqual(provider.last_universe_meta["received_total"], 3)
        self.assertEqual(provider.last_universe_meta["source"], "sina_market_center")
        self.assertIn("502", provider.last_universe_meta["fallback_reason"])

    def test_sina_changed_count_or_duplicate_fails_closed(self):
        row = {"symbol": "sh600000", "code": "600000", "name": "股票"}
        provider = Provider(min_interval=0)
        with patch.object(provider, "_get_sina_json", side_effect=["1", [row], "2"]):
            with self.assertRaises(MarketDataError):
                provider._universe_sina()
        with patch.object(provider, "_get_sina_json", side_effect=["2", [row, row]]):
            with self.assertRaises(MarketDataError):
                provider._universe_sina()

    def test_sina_history_has_no_actual_amount_and_volume_is_shares(self):
        raw = [{"day": "2026-11-13", "open": "10.19", "high": "10.44",
                "low": "10.12", "close": "10.4", "volume": "76157300"}]
        bar = _parse_sina_klines(raw, "sh600000")[0]
        self.assertIsNone(bar["amount"])
        self.assertEqual(bar["volume"], 76157300)
        self.assertAlmostEqual(bar["amount_lower_bound"], 10.12 * 76157300)
        self.assertAlmostEqual(bar["amount_upper_bound"], 10.44 * 76157300)
        self.assertEqual(bar["adjustment"], "none")
        self.assertEqual(bar["amount_kind"], "conservative_lower_bound")
        self.assertLessEqual(bar["amount_lower_bound"], 786507841)
        self.assertGreaterEqual(bar["amount_upper_bound"], 786507841)

    def test_sina_index_history_has_no_price_volume_amount_bound(self):
        bar = _parse_sina_klines([{"day": "2026-11-13 00:00:00", "open": 3000,
            "high": 3100, "low": 2900, "close": 3050, "volume": 1234567}], "sh000300")[0]
        self.assertIsNone(bar["amount"])
        self.assertNotIn("amount_lower_bound", bar)
        self.assertEqual(bar["amount_kind"], "unavailable")

    def test_only_unadjusted_history_uses_sina_fallback(self):
        provider = Provider(min_interval=0)
        raw = [{"day": "2026-11-13", "open": "10.19", "high": "10.44",
                "low": "10.12", "close": "10.4", "volume": "76157300"}]
        with patch.object(provider, "_history", side_effect=MarketDataError("unavailable")):
            with patch.object(provider, "_get_sina_json", return_value=raw) as fetch:
                self.assertIsNone(provider.history("sh600000")[0]["amount"])
                self.assertEqual(fetch.call_args.args[1]["scale"], 240)
                with self.assertRaises(MarketDataError):
                    provider.history_adjusted("sh600000")
                self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
