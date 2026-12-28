"""Observation visibility must never bypass the market/eligibility gate."""
import copy
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

import app
import diagnostics
import scan
from paper import Ledger


class ObservationIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        for replacement in (patch.object(app, "DATA", self.path),
                            patch.object(scan, "DATA", self.path),
                            patch.object(app, "now_cst", return_value=self.now)):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.observation = {
            "symbol": "sh600177", "name": "观察样本",
            "setup": {"symbol": "sh600177", "as_of_date": "2026-11-19",
                      "eligible": False, "reasons": [diagnostics.MARKET_GATE_REASON],
                      "entry_price": 10.1, "stop_price": 9.7, "metrics": {"close": 10.0}},
        }
        self.snapshot = {"as_of": "2026-11-19", "index_last_date": "2026-11-18",
                         "candidates": [], "results": [self.observation]}
        self.quote = {"symbol": "sh600177", "name": "观察样本", "timestamp": self.now.isoformat(),
                      "price": 10.1, "prev_close": 10.0, "ask": 10.11, "bid": 10.09,
                      "ask_volume": 100000, "bid_volume": 100000,
                      "limit_up": 11.0, "limit_down": 9.0, "volume": 1000000}
        self.quotes = {"sh600177": self.quote, "sh000300": dict(self.quote, symbol="sh000300")}
        self.gui = app.App.__new__(app.App)
        self.gui.status = Mock()
        self.gui.log = Mock()
        self.gui.notify_once = Mock()
        self.gui.ledger = Ledger(self.path / "paper.json")
        self.gui.scan = copy.deepcopy(self.snapshot)
        self.gui.quotes = copy.deepcopy(self.quotes)

    def approve_observation(self):
        checks = {key: True for key in ("financials", "audit", "regulatory", "pledge",
                                        "unlock", "shareholder_sales")}
        scan.write_json(self.path / "risk_reviews.json", {"reviews": {"sh600177": {
            "as_of": "2026-11-19", "status": "approved",
            "sources": ["TEST FIXTURE ONLY — not a real financial review"], "checks": checks}}})

    def test_monitored_symbols_includes_observations_without_promoting_them(self):
        snapshot = copy.deepcopy(self.snapshot)
        snapshot["candidates"] = [{"symbol": "sz000001"}]
        snapshot["results"].extend([
            {"symbol": "sh600004", "setup": {"eligible": False,
             "reasons": [diagnostics.MARKET_GATE_REASON, "流动性不足"]}},
            {"symbol": "sh600005", "setup": {"eligible": True,
             "reasons": [diagnostics.MARKET_GATE_REASON]}},
        ])
        before = copy.deepcopy(snapshot)
        symbols = diagnostics.monitored_symbols(snapshot, {"sh601000": {}, "sh600177": {}})
        self.assertEqual(symbols, ["sh000300", "sh600177", "sh601000", "sz000001"])
        self.assertEqual(snapshot, before)
        self.assertIs(snapshot["results"][0]["setup"]["eligible"], False)

    def test_approved_observation_breakout_never_emits_buy_or_records_trade(self):
        self.approve_observation()
        self.assertTrue(scan.review_valid("sh600177", "2026-11-19")[0])
        # Positive control: these fresh quotes meet the entry conditions if, and
        # only if, the eligibility gate were independently satisfied.
        allowed_setup = dict(self.observation["setup"], eligible=True)
        self.assertTrue(app.entry_signal(allowed_setup, self.quote, self.now)["triggered"])
        with patch.object(app, "entry_signal", wraps=app.entry_signal) as entry:
            self.gui.evaluate()
        entry.assert_not_called()  # Observation rows are outside the entry loop.
        self.gui.notify_once.assert_not_called()
        self.assertEqual(self.gui.ledger.state["trades"], [])
        self.assertEqual(self.gui.ledger.state["positions"], {})
        self.assertEqual(self.gui.ledger.state["cash"], 100000)

    def test_ineligible_observation_accidentally_in_candidates_still_cannot_buy(self):
        self.approve_observation()
        self.gui.scan["candidates"] = [copy.deepcopy(self.observation)]
        self.gui.evaluate()
        self.gui.notify_once.assert_not_called()
        self.assertEqual(self.gui.ledger.state["trades"], [])
        self.assertEqual(self.gui.ledger.state["cash"], 100000)

    def test_display_quotes_updates_ui_without_evaluation_or_ledger_writes(self):
        self.gui.events = queue.Queue()
        self.gui.events.put(("display_quotes", (self.snapshot, self.quotes)))
        self.gui.polling = True
        self.gui.closed = threading.Event()
        self.gui.closed.set()  # Avoid scheduling another Tk callback in this unit test.
        self.gui.root = Mock()
        self.gui.screening_status = Mock()
        self.gui.market_status = Mock()
        self.gui.stats = Mock()
        for name in ("candidate_tree", "observation_tree", "position_tree"):
            widget = Mock()
            widget.get_children.return_value = []
            setattr(self.gui, name, widget)
        self.gui.refresh_rows = Mock(wraps=self.gui.refresh_rows)
        self.gui.evaluate = Mock()
        self.gui.ledger.mark = Mock()
        self.gui.ledger.record_close = Mock()
        before_file = (self.path / "paper.json").read_bytes()

        self.gui.process_events()

        self.assertIs(self.gui.scan, self.snapshot)
        self.assertIs(self.gui.quotes, self.quotes)
        self.assertFalse(self.gui.polling)
        self.gui.refresh_rows.assert_called_once_with()
        self.assertEqual(self.gui.observation_tree.insert.call_args.kwargs["iid"], "sh600177")
        self.gui.evaluate.assert_not_called()
        self.gui.ledger.mark.assert_not_called()
        self.gui.ledger.record_close.assert_not_called()
        self.gui.notify_once.assert_not_called()
        self.gui.log.assert_not_called()
        self.assertIn("仅更新显示", self.gui.status.set.call_args.args[0])
        self.assertEqual((self.path / "paper.json").read_bytes(), before_file)

    def test_manual_refresh_fetches_observation_quotes_and_queues_display_event(self):
        scan.write_json(self.path / "scan.json", self.snapshot)
        self.gui.polling = False
        self.gui.events = queue.Queue()
        provider = Mock()
        provider.quotes.return_value = copy.deepcopy(self.quotes)
        with patch.object(app, "Provider", return_value=provider), \
                patch.object(app, "history_cached") as history, \
                patch.object(app.threading, "Thread") as worker:
            worker.return_value.start.side_effect = lambda: worker.call_args.kwargs["target"]()
            self.gui.refresh_quotes()
        provider.quotes.assert_called_once_with(["sh000300", "sh600177"])
        history.assert_not_called()
        kind, (snapshot, quotes) = self.gui.events.get_nowait()
        self.assertEqual(kind, "display_quotes")
        self.assertEqual(snapshot, self.snapshot)
        self.assertEqual(set(quotes), {"sh000300", "sh600177"})
        self.assertTrue(self.gui.events.empty())
        self.assertEqual(self.gui.ledger.state["trades"], [])


if __name__ == "__main__":
    unittest.main()
