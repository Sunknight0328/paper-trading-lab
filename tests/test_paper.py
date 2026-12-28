import json
import copy
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paper import CST, Ledger, LedgerError


T0 = datetime(2026, 11, 16, 10, 0, tzinfo=CST)


def quote(symbol="sh600000", price=10.0, now=T0, **overrides):
    result = {"symbol": symbol, "name": "示例股份", "price": price,
              "prev_close": 10.0,
              "timestamp": now.isoformat(), "bid": round(price - 0.01, 2),
              "ask": round(price + 0.01, 2), "bid_volume": 100000,
              "ask_volume": 100000, "limit_up": 11.0, "limit_down": 9.0}
    result.update(overrides)
    return result


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "ledger.json"
        self.ledger = Ledger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def buy(self, **kwargs):
        args = dict(symbol="sh600000", name="示例股份", shares=1000,
                    price=10, stop=9.5, quote=quote(), now=T0)
        args.update(kwargs)
        return self.ledger.buy(**args)

    def record_close(self, ledger=None):
        ledger = ledger or self.ledger
        closing = T0.replace(hour=15)
        return ledger.record_close({s: quote(symbol=s, now=closing) for s in ledger.state["positions"]}, closing + timedelta(minutes=5))

    def test_round_trip_costs_t1_and_persistence(self):
        bought = self.buy()
        self.assertEqual(bought["price"], 10.03)
        self.assertAlmostEqual(self.ledger.state["cash"], 89964.90)
        with self.assertRaisesRegex(LedgerError, "T\\+1"):
            self.ledger.sell("sh600000", quote(), T0 + timedelta(minutes=1))
        self.record_close()
        tomorrow = T0 + timedelta(days=1)
        sold = self.ledger.sell("sh600000", quote(price=10.5, now=tomorrow), tomorrow)
        self.assertEqual(sold["price"], 10.47)
        self.assertGreater(sold["fees"]["stamp"], 0)
        self.assertAlmostEqual(self.ledger.state["cash"], 100000 + sold["realized_pnl"])
        reloaded = Ledger(self.path, initial_cash=999)
        self.assertEqual(reloaded.state, self.ledger.state)
        self.assertEqual(len(reloaded.state["trades"]), 2)

    def test_stale_wrong_symbol_and_missing_timestamps_cannot_fill(self):
        for bad in (quote(now=T0 - timedelta(seconds=61)), quote(symbol="sz000001"),
                    quote(timestamp=None), quote(now=T0 + timedelta(minutes=1))):
            with self.assertRaises(LedgerError):
                self.buy(quote=bad)
        self.assertEqual(self.ledger.state["cash"], 100000)
        self.assertEqual(self.ledger.state["trades"], [])

    def test_limit_and_visible_depth_constraints(self):
        with self.assertRaises(LedgerError):
            self.buy(quote=quote(ask=11))
        with self.assertRaises(LedgerError):
            self.buy(quote=quote(ask_volume=500))
        self.buy()
        tomorrow = T0 + timedelta(days=1)
        with self.assertRaises(LedgerError):
            self.ledger.sell("sh600000", quote(price=9, bid=0, bid_volume=0, now=tomorrow), tomorrow)
        self.assertIn("sh600000", self.ledger.state["positions"])
        self.assertEqual(len(self.ledger.state["trades"]), 1)

    def test_lot_size_position_risk_and_cash_limits(self):
        for shares in (0, 55, True, 3000):
            with self.assertRaises(LedgerError):
                self.buy(shares=shares)
        with self.assertRaisesRegex(LedgerError, "0.6%"):
            self.buy(shares=2000)
        size = self.ledger.suggest_size(10, 9.5, 100000)
        self.assertEqual(size % 100, 0)
        self.assertGreater(size, 0)
        self.buy(shares=size)
        self.assertGreaterEqual(self.ledger.state["cash"], 0)
        tiny = Ledger(Path(self.temp.name) / "tiny.json", initial_cash=100)
        self.assertEqual(tiny.suggest_size(10, 9.5, 100), 0)

    def test_stale_valuation_cannot_enable_new_position(self):
        self.ledger = Ledger(self.path, config={"max_weekly_buys": 2})
        self.buy()
        result = self.ledger.mark({}, T0)
        self.assertTrue(result["valuation_stale"])
        self.assertIsNone(result["drawdown"])
        self.assertEqual(result["risk_action"], "DATA_STALE")
        with self.assertRaisesRegex(LedgerError, "全部持仓"):
            self.buy(symbol="sz000001", quote=quote(symbol="sz000001"))
        self.ledger.mark({"sh600000": quote()}, T0)
        self.buy(symbol="sz000001", quote=quote(symbol="sz000001"))
        self.ledger.mark({s: quote(symbol=s) for s in self.ledger.state["positions"]}, T0)
        with self.assertRaisesRegex(LedgerError, "每周"):
            self.buy(symbol="sh601000", quote=quote(symbol="sh601000"))
        self.assertEqual(self.ledger.suggest_size(10, 9.5, 100000, T0), 0)

    def test_default_has_no_weekly_transaction_count_limit(self):
        self.assertIsNone(self.ledger.config["max_weekly_buys"])
        for symbol in ("sh600000", "sz000001", "sh601000"):
            self.ledger.mark({s: quote(symbol=s) for s in self.ledger.state["positions"]}, T0)
            self.buy(symbol=symbol, quote=quote(symbol=symbol))
        self.assertEqual(len(self.ledger.state["positions"]), 3)

    def test_legacy_default_weekly_limit_is_migrated_without_resetting_money(self):
        legacy = dict(self.ledger.state)
        legacy.pop("policy_revision", None)
        legacy["fees_assumptions"] = dict(legacy["fees_assumptions"], max_weekly_buys=2)
        self.path.write_text(json.dumps(legacy), encoding="utf-8")
        migrated = Ledger(self.path)
        self.assertIsNone(migrated.config["max_weekly_buys"])
        self.assertEqual(migrated.state["cash"], 100000)
        self.assertTrue(migrated.state["policy_changes"])

    def test_stop_only_tightens_and_corporate_actions_block_false_returns(self):
        self.buy()
        self.ledger.update_stop("sh600000", 9.7)
        self.assertEqual(Ledger(self.path).state["positions"]["sh600000"]["stop_price"], 9.7)
        with self.assertRaises(LedgerError):
            self.ledger.update_stop("sh600000", 9.6)
        closing = T0.replace(hour=15)
        self.ledger.mark({"sh600000": quote(now=closing)}, closing)
        tomorrow = T0 + timedelta(days=1)
        ex_dividend = quote(now=tomorrow, price=9.8, prev_close=9.8)
        before = len(self.ledger.state["equity_history"])
        result = self.ledger.mark({"sh600000": ex_dividend}, tomorrow)
        self.assertTrue(result["valuation_stale"])
        self.assertEqual(result["corporate_action_pending"], ["sh600000"])
        self.assertEqual(len(self.ledger.state["equity_history"]), before)
        self.assertTrue(Ledger(self.path).state["positions"]["sh600000"]["corporate_action_pending"])
        self.assertEqual(self.ledger.suggest_size(10, 9.5, 100000, tomorrow), 0)

    def test_drawdown_freezes_permanently_but_exits_remain_possible(self):
        self.buy()
        self.ledger.mark({"sh600000": quote()}, T0)
        # A prior verified account peak makes a subsequent 20% decline observable.
        self.ledger.state["peak_equity"] = 130000
        now = T0 + timedelta(minutes=2)
        summary = self.ledger.mark({"sh600000": quote(now=now)}, now)
        self.assertEqual(summary["risk_action"], "FROZEN")
        reloaded = Ledger(self.path)
        self.assertTrue(reloaded.state["frozen"])
        with self.assertRaisesRegex(LedgerError, "冻结"):
            reloaded.buy("sz000001", "示例股份", 100, 10, 9.5, quote(symbol="sz000001", now=now), now)
        self.record_close(reloaded)
        tomorrow = T0 + timedelta(days=1)
        reloaded.sell("sh600000", quote(now=tomorrow), tomorrow)
        self.assertTrue(reloaded.state["frozen"])
        self.assertEqual(len(reloaded.state["positions"]), 0)

    def test_no_short_term_annualization_or_automatic_acceptance(self):
        self.ledger.state["started_at"] = T0.isoformat()
        report = self.ledger.report(T0 + timedelta(days=90))
        self.assertIsNone(report["cagr"])
        self.assertEqual(report["acceptance"], "NOT_VALIDATED")
        report = self.ledger.report(T0 + timedelta(days=366))
        self.assertEqual(report["cagr"], 0)
        self.assertEqual(report["acceptance"], "NOT_VALIDATED")

    def test_late_close_sampling_is_valuation_only(self):
        self.buy()
        result = self.record_close()
        self.assertFalse(result["valuation_stale"])
        self.assertEqual(result["valuation_kind"], "CLOSE")
        self.assertFalse(result["buy_allowed"])
        self.assertEqual(self.ledger.state["positions"]["sh600000"]["recorded_close_date"], "2026-11-16")
        with self.assertRaisesRegex(LedgerError, "收盘估值"):
            self.ledger._equity_for_trade(T0.replace(hour=15, minute=5))
        with self.assertRaises(LedgerError):
            self.ledger.record_close({"sh600000": quote()}, T0.replace(hour=15, minute=5))
        with self.assertRaises(LedgerError):
            self.ledger.record_close({"sh600000": quote(now=T0.replace(hour=15))}, T0 + timedelta(days=1, hours=6))
        tomorrow = T0 + timedelta(days=1)
        result = self.ledger.mark({"sh600000": quote(now=tomorrow)}, tomorrow)
        self.assertFalse(result["valuation_stale"])

    def test_missing_close_stops_cross_day_accounting(self):
        self.buy()
        tomorrow = T0 + timedelta(days=1)
        result = self.ledger.mark({"sh600000": quote(now=tomorrow)}, tomorrow)
        self.assertTrue(result["valuation_stale"])
        self.assertIn("缺少", result["accounting_issues"]["sh600000"])
        self.assertEqual(self.ledger.state["equity_history"], [])
        with self.assertRaises(LedgerError):
            self.ledger.sell("sh600000", quote(now=tomorrow), tomorrow)

    def test_stale_equity_never_gets_current_annualization(self):
        self.ledger.state["started_at"] = (T0 - timedelta(days=366)).isoformat()
        self.buy()
        self.ledger.mark({"sh600000": quote()}, T0)
        current = self.ledger.report(T0)
        self.assertIsNotNone(current["cagr"])
        stale = self.ledger.report(T0 + timedelta(seconds=61))
        self.assertIsNone(stale["equity"])
        self.assertIsNone(stale["cagr"])
        self.assertIsNotNone(stale["last_verified_equity"])
        self.record_close()
        end_of_day = self.ledger.report(T0.replace(hour=18))
        self.assertFalse(end_of_day["valuation_stale"])
        self.assertEqual(end_of_day["valuation_asof"], T0.replace(hour=15).isoformat())
        overnight = self.ledger.report(T0 + timedelta(days=1))
        self.assertTrue(overnight["valuation_stale"])
        self.assertIsNone(overnight["cagr"])

    def test_risk_outputs_and_intraminute_drawdown_are_retained(self):
        self.buy()
        # A known peak is part of persistent account risk, even with few holdings.
        self.ledger.state["peak_equity"] = 120000
        result = self.ledger.mark({"sh600000": quote()}, T0)
        self.assertEqual(result["risk_action"], "EXIT_ALL")
        self.assertTrue(result["exit_all"])
        self.assertTrue(result["needs_reduction"])
        self.assertEqual(result["max_exposure_fraction"], 0)
        self.assertFalse(result["buy_allowed"])
        self.assertEqual(result["reduction_value"], result["market_value"])
        before = result["drawdown"]
        now = T0 + timedelta(seconds=20)
        self.ledger.mark({"sh600000": quote(now=now, price=9)}, now)
        now += timedelta(seconds=20)
        self.ledger.mark({"sh600000": quote(now=now, price=10)}, now)
        report = self.ledger.report(now)
        self.assertGreater(report["max_recorded_drawdown"], before)
        self.assertEqual(report["equity_observations"], 1)

    def test_one_cent_distribution_is_not_silently_ignored(self):
        self.buy()
        self.record_close()
        tomorrow = T0 + timedelta(days=1)
        result = self.ledger.mark({"sh600000": quote(now=tomorrow, price=9.99, prev_close=9.99)}, tomorrow)
        self.assertTrue(result["corporate_action_pending"])

    def test_missed_session_cannot_be_hidden_by_unchanged_price(self):
        self.buy()
        self.record_close()
        two_days = T0 + timedelta(days=2)
        result = self.ledger.summary({"sh600000": quote(now=two_days)}, two_days)
        self.assertTrue(result["valuation_stale"])
        self.assertIn("上一交易日", result["accounting_issues"]["sh600000"])
        # A verified calendar can establish the prior session across a holiday.
        result = self.ledger.summary({"sh600000": quote(now=two_days, previous_trade_date="2026-11-16")}, two_days)
        self.assertFalse(result["valuation_stale"])

    def test_missing_close_can_be_reconciled_only_against_matching_live_quote(self):
        self.buy()
        tomorrow = T0 + timedelta(days=1)
        self.ledger.mark({"sh600000": quote(now=tomorrow)}, tomorrow)
        self.assertTrue(self.ledger.state["positions"]["sh600000"]["corporate_action_pending"])
        audit = self.ledger.reconcile("sh600000", 1000, 0, 9.5, 10,
                                      "2026-11-16", "已核对交易所当日收盘记录，无公司行动", tomorrow)
        self.assertEqual(audit["high_water_ratio"], 1)
        self.assertIsNone(self.ledger.state["last_verified"])
        self.assertTrue(self.ledger.state["positions"]["sh600000"]["corporate_action_pending"])
        mismatched = quote(now=tomorrow, prev_close=9.99, previous_trade_date="2026-11-16")
        self.assertTrue(self.ledger.mark({"sh600000": mismatched}, tomorrow)["valuation_stale"])
        absent_date = quote(now=tomorrow, prev_close=10)
        self.assertTrue(self.ledger.mark({"sh600000": absent_date}, tomorrow)["valuation_stale"])
        matching = quote(now=tomorrow, prev_close=10, previous_trade_date="2026-11-16")
        self.assertTrue(self.ledger.mark({"sh600000": matching}, tomorrow + timedelta(seconds=61))["valuation_stale"])
        result = self.ledger.mark({"sh600000": matching}, tomorrow)
        self.assertFalse(result["valuation_stale"])
        self.assertFalse(self.ledger.state["positions"]["sh600000"]["corporate_action_pending"])
        self.assertIsNotNone(self.ledger.state["reconciliations"][0]["verified_at"])

    def test_split_reconciliation_preserves_cost_audit_and_freeze(self):
        self.buy()
        self.record_close()
        before = copy.deepcopy(self.ledger.state)
        self.ledger.state["frozen"] = True
        tomorrow = T0 + timedelta(days=1)
        audit = self.ledger.reconcile("sh600000", 2000, 0, 4.75, 5,
                                      "2026-11-16", "已核对送股公告：每股送一股及除权参考价", tomorrow)
        pos = self.ledger.state["positions"]["sh600000"]
        self.assertEqual(pos["entry_date"], before["positions"]["sh600000"]["entry_date"])
        self.assertAlmostEqual(pos["shares"] * pos["entry_price"], 10030)
        self.assertAlmostEqual(pos["high_water_price"], before["positions"]["sh600000"]["high_water_price"] / 2)
        self.assertEqual(self.ledger.state["trades"], before["trades"])
        self.assertEqual(self.ledger.state["equity_history"], before["equity_history"])
        self.assertEqual(self.ledger.state["peak_equity"], before["peak_equity"])
        self.assertTrue(self.ledger.state["frozen"])
        matched = quote(now=tomorrow, price=5, prev_close=5, previous_trade_date="2026-11-16")
        result = self.ledger.mark({"sh600000": matched}, tomorrow)
        self.assertEqual(result["risk_action"], "FROZEN")
        self.assertAlmostEqual(result["equity"], before["last_verified"]["equity"])
        self.assertEqual(audit["position_before"], before["positions"]["sh600000"])

    def test_distribution_is_accounted_once_and_included_in_realized_return(self):
        self.buy()
        self.record_close()
        tomorrow = T0 + timedelta(days=1)
        args = ("sh600000", 1000, 100, 9.405, 9.9, "2026-11-16", "已核对税后分红到账100元及除息价", tomorrow)
        self.ledger.reconcile(*args)
        with self.assertRaisesRegex(LedgerError, "重复"):
            self.ledger.reconcile(*args)
        matched = quote(now=tomorrow, price=9.9, prev_close=9.9, previous_trade_date="2026-11-16")
        self.ledger.mark({"sh600000": matched}, tomorrow)
        sold = self.ledger.sell("sh600000", matched, tomorrow)
        self.assertEqual(sold["corporate_cash_adjustments"], 100)
        self.assertAlmostEqual(self.ledger.state["cash"], 100000 + sold["realized_pnl"])
        report = self.ledger.report(tomorrow)
        self.assertEqual(report["corporate_cash_adjustments_total"], 100)
        self.assertEqual(report["manual_reconciliation_records"], 1)

    def test_invalid_reconciliation_never_changes_money_or_history(self):
        self.buy()
        self.record_close()
        tomorrow = T0 + timedelta(days=1)
        original = copy.deepcopy(self.ledger.state)
        args = dict(symbol="sh600000", shares=1000, cash_adjustment=0, stop_price=9.5,
                    reference_prev_close=10, previous_trade_date="2026-11-16", evidence="公告与持仓已核对", now=tomorrow)
        invalid_cases = ({"shares": -1}, {"shares": 0}, {"cash_adjustment": -1000000},
                         {"evidence": "  "}, {"previous_trade_date": "2026-11-17"},
                         {"cash_adjustment": 0.001}, {"stop_price": 9.4})
        for override in invalid_cases:
            with self.assertRaises(LedgerError):
                self.ledger.reconcile(**dict(args, **override))
            self.assertEqual(self.ledger.state, original)

    def test_missing_old_close_requires_explicit_source_checked_reference(self):
        self.buy()
        tomorrow = T0 + timedelta(days=1)
        args = ("sh600000", 2000, 0, 4.75, 5, "2026-11-16", "已核对公告及除权前历史收盘10元", tomorrow)
        with self.assertRaisesRegex(LedgerError, "reference_before"):
            self.ledger.reconcile(*args)
        record = self.ledger.reconcile(*args, reference_before=10)
        self.assertEqual(record["reference_before_source"], "USER_SUPPLIED")
        matched = quote(now=tomorrow, price=5, prev_close=5, previous_trade_date="2026-11-16")
        self.assertFalse(self.ledger.mark({"sh600000": matched}, tomorrow)["valuation_stale"])

    def test_corrupted_file_never_silently_resets_account(self):
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(LedgerError):
            Ledger(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{broken")

    def test_non_mainboard_and_st_rejected(self):
        for symbol, name in (("sz300001", "示例"), ("sh688001", "示例"),
                             ("bj830001", "示例"), ("sh600000", "*ST示例")):
            with self.assertRaises(LedgerError):
                self.buy(symbol=symbol, name=name, quote=quote(symbol=symbol, name=name))


if __name__ == "__main__":
    unittest.main()
