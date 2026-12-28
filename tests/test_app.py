"""Integration checks: notification is separate from paper execution."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import scan
from paper import Ledger


class MonitorIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.now = datetime(2026, 11, 18, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        self.patches = [patch.object(app, "DATA", self.path), patch.object(scan, "DATA", self.path),
                        patch.object(app, "now_cst", return_value=self.now)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.gui = app.App.__new__(app.App)
        self.gui.status = Mock()
        self.gui.log = Mock()
        self.gui.notify_once = Mock()
        self.gui.ledger = Ledger(self.path / "paper.json")
        self.quote = {"symbol": "sh600888", "name": "测试样本", "timestamp": self.now.isoformat(),
                      "price": 10.1, "prev_close": 10., "ask": 10.11, "bid": 10.09,
                      "ask_volume": 100000, "bid_volume": 100000, "limit_up": 11., "limit_down": 9.,
                      "volume": 1000000}
        index = dict(self.quote, symbol="sh000300")
        self.gui.quotes = {"sh600888": self.quote, "sh000300": index}
        self.gui.scan = {"as_of": "2026-11-18", "index_last_date": "2026-11-17",
                         "candidates": [{"symbol": "sh600888", "name": "测试样本", "setup": {
                             "symbol": "sh600888", "as_of_date": "2026-11-18", "eligible": True,
                             "entry_price": 10.1, "stop_price": 9.7, "metrics": {"close": 10.}}}]}

    def approve(self):
        checks = {key: True for key in ("financials", "audit", "regulatory", "pledge", "unlock", "shareholder_sales")}
        scan.write_json(self.path / "risk_reviews.json", {"reviews": {"sh600888": {
            "as_of": "2026-11-18", "status": "approved", "sources": ["test fixture only"], "checks": checks}}})

    def test_signal_never_creates_trade_without_confirmation(self):
        self.approve()
        self.gui.evaluate()
        self.assertEqual(self.gui.notify_once.call_count, 1)
        self.assertEqual(self.gui.ledger.state["trades"], [])
        self.assertEqual(self.gui.ledger.state["cash"], 100000)

    def test_unreviewed_or_stale_data_never_produces_buy(self):
        self.gui.evaluate()
        self.gui.notify_once.assert_not_called()
        self.approve()
        self.quote["timestamp"] = (self.now - timedelta(minutes=2)).isoformat()
        self.gui.evaluate()
        self.gui.notify_once.assert_not_called()

    def test_malformed_review_fails_closed_without_crashing_monitor(self):
        (self.path / "risk_reviews.json").write_text('{broken', encoding="utf-8")
        self.gui.evaluate()
        self.gui.notify_once.assert_not_called()
        self.assertEqual(self.gui.ledger.state["trades"], [])

    def test_verified_session_date_is_attached_to_all_quotes(self):
        scan.write_json(self.path / "scan.json", self.gui.scan)
        decorated = self.gui.decorate_quotes(self.gui.quotes, self.now)
        self.assertTrue(all(q["previous_trade_date"] == "2026-11-17" for q in decorated.values()))

    def test_frozen_stale_equity_does_not_crash_remaining_risk_checks(self):
        self.gui.ledger.summary = Mock(return_value={"valuation_stale": True, "risk_action": "FROZEN",
            "needs_reduction": True, "drawdown": None, "reduction_value": None,
            "corporate_action_pending": [], "equity": 100000})
        self.gui.ledger.mark = Mock()
        self.gui.evaluate()
        self.assertEqual(self.gui.notify_once.call_count, 1)


if __name__ == "__main__":
    unittest.main()
