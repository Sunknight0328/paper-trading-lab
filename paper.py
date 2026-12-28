"""Conservative, manually confirmed paper ledger; never places broker orders.

Fees are editable research assumptions, not a broker fee schedule. Paper fills
use the visible best quote plus adverse slippage and require visible depth.
They still cannot establish that an actual exchange order would have filled.
All trading dates/times are interpreted in Asia/Shanghai (UTC+08:00).
"""

from __future__ import annotations

import copy
import json
import math
import os
import threading
from datetime import date, datetime, time, timezone, timedelta
from pathlib import Path


CST = timezone(timedelta(hours=8))
DEFAULTS = {
    "commission_rate": 0.0003,
    "minimum_commission": 5.0,
    "transfer_rate": 0.00001,
    "sell_stamp_rate": 0.0005,
    "slippage": 0.001,
    "max_position_fraction": 0.25,
    "planned_risk_fraction": 0.006,
    "max_positions": 4,
    "max_weekly_buys": None,  # No fixed trade-count cap; daily setups govern frequency.
    "max_quote_age_seconds": 60,
}


class LedgerError(ValueError):
    """The requested paper operation cannot be safely recorded."""


def _number(value, label, positive=False):
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise LedgerError(f"{label} 缺失或不是数字") from None
    if not math.isfinite(result) or (positive and result <= 0):
        raise LedgerError(f"{label} 不合法")
    return result


def _now(value=None):
    value = value or datetime.now(CST)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise LedgerError("时间格式错误") from None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LedgerError("时间必须包含时区")
    return value.astimezone(CST)


def _risk_action(drawdown, frozen=False):
    if frozen or drawdown >= 0.20:
        return "FROZEN"
    if drawdown >= 0.16:
        return "EXIT_ALL"
    if drawdown >= 0.12:
        return "HALT_BUYS"
    if drawdown >= 0.08:
        return "REDUCE"
    return "NORMAL"


def _market_hours(now):
    clock = now.time().replace(tzinfo=None)
    return now.weekday() < 5 and (
        time(9, 30) <= clock <= time(11, 30)
        or time(13) <= clock < time(14, 57)
    )


def _mainboard(symbol, name):
    return (
        isinstance(symbol, str)
        and len(symbol) == 8
        and symbol[2:].isdigit()
        and (symbol.startswith(("sh600", "sh601", "sh603", "sh605"))
             or symbol.startswith(("sz000", "sz001", "sz002", "sz003")))
        and "ST" not in str(name).upper()
        and "退" not in str(name)
    )


class Ledger:
    def __init__(self, path, initial_cash=100000, config=None):
        self.path = Path(path)
        self.config = dict(DEFAULTS)
        if config:
            unknown = set(config) - set(DEFAULTS)
            if unknown:
                raise LedgerError(f"未知账本参数: {sorted(unknown)}")
            self.config.update(config)
        self._lock = threading.RLock()
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise LedgerError(f"账本无法读取，未重置资金: {exc}") from exc
            if self.state.get("version") != 1:
                raise LedgerError("不支持的账本版本，未重置资金")
            for key in ("cash", "initial_cash", "positions", "trades", "equity_history", "peak_equity"):
                if key not in self.state:
                    raise LedgerError(f"账本缺少字段 {key}，未重置资金")
            _number(self.state["cash"], "现金")
            if self.state.get("fees_assumptions"):
                self.config.update(self.state["fees_assumptions"])
            if config:
                self.config.update(config)
            migrated = self.state.get("policy_revision", 1) < 2
            if migrated:
                if not config or "max_weekly_buys" not in config:
                    self.config["max_weekly_buys"] = None
                self.state["policy_revision"] = 2
                self.state.setdefault("policy_changes", []).append({
                    "timestamp": _now().isoformat(),
                    "reason": "按新版策略移除旧版的交易次数限制",
                })
            if migrated or self.state.get("fees_assumptions") != self.config:
                self.state["fees_assumptions"] = dict(self.config)
                self._save(self.state)
        else:
            initial_cash = _number(initial_cash, "初始资金", positive=True)
            self.state = {
                "version": 1,
                "policy_revision": 2,
                "mode": "MANUAL_PAPER_ONLY",
                "initial_cash": initial_cash,
                "cash": initial_cash,
                "positions": {},
                "trades": [],
                "equity_history": [],
                "reconciliations": [],
                "peak_equity": initial_cash,
                "max_recorded_drawdown": 0.0,
                "started_at": _now().isoformat(),
                "frozen": False,
                "last_verified": None,
                "fees_assumptions": dict(self.config),
            }
            self._save(self.state)

    def _save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as out:
                json.dump(state, out, ensure_ascii=False, indent=2, allow_nan=False)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _commit(self, state):
        self._save(state)
        self.state = state

    def _fresh_quote(self, quote, now, symbol=None):
        if not isinstance(quote, dict):
            raise LedgerError("缺少行情")
        if symbol and quote.get("symbol") != symbol:
            raise LedgerError("行情代码与交易代码不一致")
        stamp = _now(quote.get("timestamp")) if quote.get("timestamp") else None
        if stamp is None:
            raise LedgerError("行情没有源时间戳")
        age = (now - stamp).total_seconds()
        if stamp.date() != now.date() or age < -5 or age > self.config["max_quote_age_seconds"]:
            raise LedgerError("行情过期、跨日或时间异常，禁止模拟成交")
        _number(quote.get("price"), "最新价", positive=True)
        return quote

    def _closing_quote(self, quote, now, symbol=None):
        """A same-day closing snapshot can value holdings, never authorize fills."""
        if not isinstance(quote, dict) or not quote.get("timestamp"):
            raise LedgerError("收盘行情缺少源时间戳")
        if symbol and quote.get("symbol") != symbol:
            raise LedgerError("收盘行情代码不一致")
        stamp = _now(quote["timestamp"])
        if (now.weekday() >= 5 or now.time().replace(tzinfo=None) < time(15)
                or stamp.date() != now.date()
                or stamp.time().replace(tzinfo=None) < time(15)
                or (now - stamp).total_seconds() < -5):
            raise LedgerError("只接受当日收盘后的同日收盘报价")
        _number(quote.get("price"), "收盘价", positive=True)
        return quote

    def _valuation_quote(self, quote, now, symbol=None):
        if now.time().replace(tzinfo=None) >= time(15):
            return self._closing_quote(quote, now, symbol), "CLOSE"
        return self._fresh_quote(quote, now, symbol), "LIVE"

    def _fees(self, gross, side):
        return {
            "commission": round(max(self.config["minimum_commission"], gross * self.config["commission_rate"]), 2),
            "transfer": round(gross * self.config["transfer_rate"], 2),
            "stamp": round(gross * self.config["sell_stamp_rate"], 2) if side == "SELL" else 0.0,
        }

    def summary(self, quotes=None, now=None):
        with self._lock:
            current = _now(now)
            quotes = quotes or {}
            market_value = 0.0
            stale_symbols = []
            corporate_actions = []
            accounting_issues = {}
            kinds = set()
            for symbol, pos in self.state["positions"].items():
                try:
                    quote, kind = self._valuation_quote(quotes.get(symbol), current, symbol)
                    reason = self._corporate_action_reason(pos, quote, current)
                    if reason:
                        corporate_actions.append(symbol)
                        accounting_issues[symbol] = reason
                        raise LedgerError(reason)
                    value = float(quote["price"])
                    kinds.add(kind)
                except LedgerError:
                    stale_symbols.append(symbol)
                    if pos.get("corporate_action_pending") and symbol not in corporate_actions:
                        corporate_actions.append(symbol)
                        accounting_issues[symbol] = pos.get("accounting_issue", "公司行动待核对")
                    value = pos.get("last_mark_price", pos["entry_price"])
                market_value += pos["shares"] * value
            equity = round(self.state["cash"] + market_value, 2)
            stale = bool(stale_symbols)
            peak = max(self.state["peak_equity"], equity) if not stale else self.state["peak_equity"]
            drawdown = max(0.0, 1 - equity / peak) if not stale and peak > 0 else None
            last = self.state.get("last_verified") or {}
            action = "FROZEN" if self.state["frozen"] else (
                "DATA_STALE" if stale else _risk_action(drawdown or 0)
            )
            target_exposure = (0.0 if action in ("FROZEN", "EXIT_ALL") else
                               0.5 if drawdown is not None and drawdown >= 0.08 else 1.0)
            reduction = None if stale else max(0, round(market_value - equity * target_exposure, 2))
            return {
                "cash": round(self.state["cash"], 2), "market_value": round(market_value, 2),
                "equity": equity, "pnl_pct": 100 * (equity / self.state["initial_cash"] - 1),
                "drawdown": drawdown, "drawdown_pct": None if drawdown is None else drawdown * 100,
                "positions_count": len(self.state["positions"]), "valuation_stale": stale,
                "stale_symbols": stale_symbols, "risk_action": action,
                "corporate_action_pending": corporate_actions,
                "accounting_issues": accounting_issues,
                "last_verified_drawdown": last.get("drawdown"),
                "last_verified_risk_action": _risk_action(last.get("drawdown", 0), self.state["frozen"]),
                "valuation_kind": "STALE" if stale else ("CASH" if not kinds else next(iter(kinds))),
                "max_exposure_fraction": target_exposure,
                "reduction_value": reduction,
                "needs_reduction": bool((reduction is not None and reduction > 0.01) or (self.state["frozen"] and self.state["positions"])),
                "exit_all": bool(action in ("FROZEN", "EXIT_ALL") and self.state["positions"]),
                "buy_allowed": not stale and _market_hours(current) and "CLOSE" not in kinds and action in ("NORMAL", "REDUCE"),
                "frozen": self.state["frozen"],
            }

    def mark(self, quotes, now=None):
        with self._lock:
            current = _now(now)
            summary = self.summary(quotes, current)
            if summary["valuation_stale"]:
                if summary["corporate_action_pending"]:
                    pending = copy.deepcopy(self.state)
                    for symbol in summary["corporate_action_pending"]:
                        pending["positions"][symbol]["corporate_action_pending"] = True
                        pending["positions"][symbol]["accounting_issue"] = summary["accounting_issues"].get(symbol, "公司行动待核对")
                    pending["last_verified"] = None
                    self._commit(pending)
                return summary
            state = copy.deepcopy(self.state)
            for symbol, pos in state["positions"].items():
                self._verify_reconciliation(state, symbol, quotes[symbol], current)
                value = float(quotes[symbol]["price"])
                pos["last_mark_price"] = value
                pos["last_mark_at"] = current.isoformat()
                pos["high_water_price"] = max(pos["high_water_price"], value)
                source_time = _now(quotes[symbol]["timestamp"])
                if source_time.time().replace(tzinfo=None) >= time(15):
                    pos["recorded_close"] = value
                    pos["recorded_close_date"] = source_time.date().isoformat()
            state["peak_equity"] = max(state["peak_equity"], summary["equity"])
            if summary["drawdown"] >= 0.20:
                state["frozen"] = True
            historical_max = max((x.get("drawdown", 0) for x in state["equity_history"]), default=0)
            state["max_recorded_drawdown"] = max(state.get("max_recorded_drawdown", historical_max), summary["drawdown"])
            state["last_verified"] = {
                "timestamp": current.isoformat(), "equity": summary["equity"],
                "market_value": summary["market_value"], "drawdown": summary["drawdown"],
                "kind": summary["valuation_kind"],
                "valuation_asof": min((_now(quotes[s]["timestamp"]) for s in state["positions"]), default=current).isoformat(),
            }
            history = state["equity_history"]
            if not history or (current - _now(history[-1]["timestamp"])).total_seconds() >= 60:
                history.append(dict(state["last_verified"]))
            self._commit(state)
            return self.summary(quotes, current)

    @staticmethod
    def _corporate_action_reason(position, quote, now):
        acknowledgement = position.get("reconciliation_ack")
        if acknowledgement and acknowledgement.get("approved_date") == now.date().isoformat():
            if not Ledger._acknowledgement_matches(acknowledgement, quote, now):
                return "行情前收盘价或上一交易日与人工核对记录不符，不能解除会计阻断"
            return None
        if position.get("corporate_action_pending"):
            return position.get("accounting_issue", "公司行动待核对股数和现金")
        if position["entry_date"] == now.date().isoformat():
            return None
        close = position.get("recorded_close")
        day = position.get("recorded_close_date")
        prev_close = quote.get("prev_close")
        if close is None or day is None:
            return "持仓跨日但缺少已核验收盘价，须补齐收盘与公司行动记录"
        if day > now.date().isoformat():
            return "收盘记录日期异常，须人工复核"
        if day == now.date().isoformat():
            return None
        previous_day = now.date() - timedelta(days=1)
        while previous_day.weekday() >= 5:
            previous_day -= timedelta(days=1)
        # The caller may supply the previous actual market session from its
        # verified index daily bars/calendar. Without it, weekdays are a
        # conservative fallback: holidays may require explicit reconciliation.
        expected_day = quote.get("previous_trade_date", previous_day.isoformat())
        if day != expected_day:
            return "缺少上一交易日的收盘记录，须补齐记录或核验节假日交易日历"
        if prev_close is None:
            return "缺少前收盘基准，无法核验除权除息"
        # Only a stored official closing snapshot is comparable to prev_close.
        # A missing session also requires reconciliation; do not invent a return.
        if abs(_number(prev_close, "前收盘价", True) - close) > 0.005:
            return "前收盘基准与已记录收盘不同，须核对除权除息、股数和现金"
        return None

    @classmethod
    def _corporate_action_suspected(cls, position, quote, now):
        return bool(cls._corporate_action_reason(position, quote, now))

    def record_close(self, quotes, now=None):
        """Store a same-day close, e.g. at 15:05 using the 15:00 snapshot.

        Closing valuations cannot satisfy buy()'s requirement for a recent LIVE
        mark. Missing prior closes/company-action issues remain blocked.
        """
        with self._lock:
            current = _now(now)
            if current.weekday() >= 5 or current.time().replace(tzinfo=None) < time(15):
                raise LedgerError("收盘采样必须在交易日 15:00 之后")
            for symbol in self.state["positions"]:
                self._closing_quote(quotes.get(symbol), current, symbol)
            return self.mark(quotes, current)

    @staticmethod
    def _acknowledgement_matches(acknowledgement, quote, now):
        if acknowledgement.get("approved_date") != now.date().isoformat():
            return False
        # An explicit previous-session date is required for manual recovery;
        # weekday guesses must not silently validate a company-action override.
        if quote.get("previous_trade_date") != acknowledgement.get("previous_trade_date"):
            return False
        try:
            return abs(_number(quote.get("prev_close"), "前收盘价", True)
                       - acknowledgement["reference_prev_close"]) <= 1e-8
        except LedgerError:
            return False

    @staticmethod
    def _verify_reconciliation(state, symbol, quote, now):
        position = state["positions"][symbol]
        acknowledgement = position.get("reconciliation_ack")
        if not acknowledgement or not Ledger._acknowledgement_matches(acknowledgement, quote, now):
            return
        position["corporate_action_pending"] = False
        position.pop("accounting_issue", None)
        position["recorded_close"] = acknowledgement["reference_prev_close"]
        position["recorded_close_date"] = acknowledgement["previous_trade_date"]
        if not acknowledgement.get("verified_at"):
            acknowledgement["verified_at"] = now.isoformat()
            acknowledgement["quote_timestamp"] = quote["timestamp"]
            for record in state.get("reconciliations", []):
                if record["id"] == acknowledgement["record_id"]:
                    record["verified_at"] = now.isoformat()
                    record["quote_timestamp"] = quote["timestamp"]
                    break

    def reconcile(self, symbol, shares, cash_adjustment, stop_price,
                  reference_prev_close, previous_trade_date, evidence, now=None,
                  *, reference_before=None):
        """Record an evidenced manual correction to this local paper account.

        This does not fetch or certify the evidence. Cash adjustments must be
        actual corporate distributions/payments, never a new capital deposit.
        A same-day fresh quote must subsequently match both acknowledged fields
        before mark()/sell() can clear the accounting block. No LIVE valuation,
        performance history or drawdown reset is created here.

        A zero-share cancellation requires separate settlement accounting and
        is deliberately rejected by this continuing-position recovery method.
        If the pre-action close is missing, reference_before must explicitly
        supply a source-checked old reference; no intraday price is substituted.
        """
        with self._lock:
            current = _now(now)
            if symbol not in self.state["positions"]:
                raise LedgerError("没有该持仓，不能执行公司行动核对")
            if isinstance(shares, bool) or not isinstance(shares, int) or shares <= 0:
                raise LedgerError("恢复后的股数须为正整数；零股注销需另行核对结清，不能抹除成本")
            if not isinstance(evidence, str) or not evidence.strip():
                raise LedgerError("必须提供已核对的公告/持仓/分红等证据说明")
            evidence = evidence.strip()
            try:
                previous_day = date.fromisoformat(previous_trade_date)
            except (ValueError, TypeError):
                raise LedgerError("上一交易日必须使用 YYYY-MM-DD 格式") from None
            if previous_trade_date != previous_day.isoformat() or previous_day >= current.date():
                raise LedgerError("上一交易日必须是今天之前的规范日期")
            adjustment = _number(cash_adjustment, "现金调整")
            if abs(adjustment - round(adjustment, 2)) > 1e-8:
                raise LedgerError("现金调整须精确到分")
            adjustment = round(adjustment, 2)
            cash_after = round(self.state["cash"] + adjustment, 2)
            if cash_after < 0:
                raise LedgerError("核对后现金不得为负数")
            new_reference = _number(reference_prev_close, "认可的前收盘价", True)
            new_stop = _number(stop_price, "核对后的止损价", True)
            before = self.state["positions"][symbol]
            changes_entitlement = shares != before["shares"] or adjustment != 0
            old_reference = (before.get("recorded_close") if reference_before is None
                             else _number(reference_before, "人工核实的除权前参考价", True))
            if changes_entitlement and old_reference is None:
                raise LedgerError("缺少除权前参考收盘价，不能猜测公司行动；请以 reference_before 提供有来源的旧参考价")
            ratio = new_reference / _number(old_reference, "除权前参考价", True) if changes_entitlement else 1.0
            if new_stop < before["stop_price"] * ratio - 0.005:
                raise LedgerError("核对后的止损价不得低于按公司行动比例换算的原止损价")
            duplicate = any(
                x["symbol"] == symbol and x["approved_date"] == current.date().isoformat()
                and x["shares_after"] == shares and x["cash_adjustment"] == adjustment
                and x["reference_prev_close"] == new_reference
                and x["previous_trade_date"] == previous_trade_date and x["evidence"] == evidence
                for x in self.state.get("reconciliations", [])
            )
            if duplicate:
                raise LedgerError("相同核对已记录，禁止重复记入现金调整")
            state = copy.deepcopy(self.state)
            record_id = len(state.setdefault("reconciliations", [])) + 1
            position = state["positions"][symbol]
            old_total_cost = before["entry_price"] * before["shares"]
            position["shares"] = shares
            position["entry_price"] = old_total_cost / shares
            position["corporate_cash_adjustments"] = round(before.get("corporate_cash_adjustments", 0) + adjustment, 2)
            position["stop_price"] = new_stop
            position["high_water_price"] = before["high_water_price"] * ratio
            position["last_mark_price"] = before.get("last_mark_price", before["entry_price"]) * ratio
            position["corporate_action_pending"] = True
            position["accounting_issue"] = "人工核对已记账，等待当日行情前收盘价及上一交易日一致确认"
            position["reconciliation_ack"] = {
                "record_id": record_id, "approved_date": current.date().isoformat(),
                "reference_prev_close": new_reference,
                "previous_trade_date": previous_trade_date, "verified_at": None,
            }
            state["cash"] = cash_after
            state["last_verified"] = None
            record = {
                "id": record_id, "mode": "MANUAL_PAPER_ONLY", "symbol": symbol,
                "timestamp": current.isoformat(), "approved_date": current.date().isoformat(),
                "evidence": evidence, "evidence_status": "USER_SUPPLIED_REQUIRES_SOURCE_CHECK",
                "position_before": copy.deepcopy(before), "shares_after": shares,
                "entry_price_after": position["entry_price"], "original_total_cost_preserved": old_total_cost,
                "entry_fees_preserved": position["entry_fees"],
                "cash_before": self.state["cash"], "cash_adjustment": adjustment, "cash_after": cash_after,
                "stop_price_after": new_stop, "reference_before": old_reference,
                "reference_before_source": "USER_SUPPLIED" if reference_before is not None else "RECORDED_CLOSE",
                "reference_prev_close": new_reference, "previous_trade_date": previous_trade_date,
                "high_water_ratio": ratio, "verified_at": None,
            }
            state["reconciliations"].append(record)
            self._commit(state)
            return copy.deepcopy(record)

    def update_stop(self, symbol, new_stop):
        """Persist a tighter stop. Stops never loosen; execution is not guaranteed."""
        with self._lock:
            if symbol not in self.state["positions"]:
                raise LedgerError("没有该持仓")
            new_stop = _number(new_stop, "新止损价", True)
            old_stop = self.state["positions"][symbol]["stop_price"]
            if new_stop < old_stop - 1e-8:
                raise LedgerError("止损价只许上调，不许下调")
            state = copy.deepcopy(self.state)
            state["positions"][symbol]["stop_price"] = new_stop
            self._commit(state)
            return new_stop

    def suggest_size(self, price, stop, equity, now=None):
        """Return lots affordable under cash, 25% position and 0.6% planned risk.

        This is an estimate; buy() rechecks the actual visible ask and all limits.
        A stop is a plan, not a guaranteed maximum loss.
        """
        with self._lock:
            price = _number(price, "参考价", True)
            stop = _number(stop, "止损价", True)
            equity = _number(equity, "权益", True)
            current = _now(now)
            if stop >= price or self.state["frozen"] or len(self.state["positions"]) >= self.config["max_positions"]:
                return 0
            if any(p.get("corporate_action_pending") for p in self.state["positions"].values()):
                return 0
            week = current.isocalendar()[:2]
            weekly_limit = self.config["max_weekly_buys"]
            if weekly_limit is not None and sum(t["side"] == "BUY" and _now(t["timestamp"]).isocalendar()[:2] == week for t in self.state["trades"]) >= weekly_limit:
                return 0
            try:
                verified_equity, drawdown, _ = self._equity_for_trade(current)
            except LedgerError:
                return 0
            # Never size from a caller-supplied equity above the verified ledger.
            equity = min(equity, verified_equity)
            if drawdown >= 0.12:
                return 0
            exposure_limit = (0.5 if drawdown >= 0.08 else 1.0) * equity
            current_exposure = max(0.0, equity - self.state["cash"])
            estimate = math.ceil(price * (1 + self.config["slippage"]) * 100 - 1e-8) / 100
            budget = min(self.state["cash"], equity * self.config["max_position_fraction"], max(0, exposure_limit - current_exposure))
            shares = int(budget / estimate / 100) * 100
            while shares > 0:
                gross = shares * estimate
                fees = sum(self._fees(gross, "BUY").values())
                risk = shares * (estimate - stop) + fees + sum(self._fees(shares * stop, "SELL").values())
                if gross + fees <= self.state["cash"] + 1e-8 and risk <= equity * self.config["planned_risk_fraction"] + 1e-8:
                    return shares
                shares -= 100
            return 0

    def _equity_for_trade(self, now):
        if not self.state["positions"]:
            equity = self.state["cash"]
            drawdown = max(0, 1 - equity / max(self.state["peak_equity"], equity))
            return equity, drawdown, 0.0
        last = self.state.get("last_verified")
        if not last or not (-5 <= (now - _now(last["timestamp"])).total_seconds() <= self.config["max_quote_age_seconds"]):
            raise LedgerError("新增持仓前必须用全部持仓的最新行情完成账户估值")
        if _now(last["timestamp"]).date() != now.date():
            raise LedgerError("账户估值跨日，禁止新增持仓")
        if last.get("kind", "LIVE") != "LIVE":
            raise LedgerError("收盘估值不可作为可成交的实时账户估值")
        return last["equity"], last["drawdown"], last["market_value"]

    def buy(self, symbol, name, shares, price, stop, quote, now=None):
        """Record one explicitly confirmed paper buy, never a real order."""
        with self._lock:
            current = _now(now)
            if not _market_hours(current):
                raise LedgerError("不在连续竞价交易时段")
            if self.state["frozen"]:
                raise LedgerError("账户已冻结，需要人工复核，不自动恢复")
            if any(p.get("corporate_action_pending") for p in self.state["positions"].values()):
                raise LedgerError("持仓存在公司行动待核对，禁止新增持仓")
            if not _mainboard(symbol, name):
                raise LedgerError("仅允许沪深主板非 ST、非退市股票")
            self._fresh_quote(quote, current, symbol)
            if not _mainboard(symbol, quote.get("name", name)):
                raise LedgerError("最新行情名称触发股票范围排除")
            if isinstance(shares, bool) or not isinstance(shares, int) or shares <= 0 or shares % 100:
                raise LedgerError("买入数量必须是正的 100 股整数倍")
            if symbol in self.state["positions"]:
                raise LedgerError("本模型不加仓已有持仓")
            if len(self.state["positions"]) >= self.config["max_positions"]:
                raise LedgerError("最多四只持仓")
            week = current.isocalendar()[:2]
            weekly_buys = sum(t["side"] == "BUY" and _now(t["timestamp"]).isocalendar()[:2] == week for t in self.state["trades"])
            weekly_limit = self.config["max_weekly_buys"]
            if weekly_limit is not None and weekly_buys >= weekly_limit:
                raise LedgerError(f"达到显式配置的每周 {weekly_limit} 次新建仓上限")
            reference = _number(price, "参考价", True)
            latest = float(quote["price"])
            if abs(reference / latest - 1) > 0.01:
                raise LedgerError("提示参考价与最新价偏离超过 1%，请刷新后复核")
            ask = _number(quote.get("ask"), "卖一价", True)
            depth = _number(quote.get("ask_volume"), "卖一数量", True)
            upper = _number(quote.get("limit_up"), "涨停价", True)
            if depth < shares:
                raise LedgerError("卖一可见数量不足，不能假定全部成交")
            fill = math.ceil(ask * (1 + self.config["slippage"]) * 100 - 1e-8) / 100
            if ask >= upper or fill >= upper:
                raise LedgerError("接近或处于涨停，拒绝假定可以买入")
            stop = _number(stop, "止损价", True)
            if stop >= fill:
                raise LedgerError("止损价必须低于拟成交价")
            equity, drawdown, exposure = self._equity_for_trade(current)
            if drawdown >= 0.12:
                raise LedgerError("账户回撤达到 12%，停止新增持仓")
            gross = round(fill * shares, 2)
            fees = self._fees(gross, "BUY")
            cost = round(gross + sum(fees.values()), 2)
            if cost > self.state["cash"] + 1e-8:
                raise LedgerError("现金不足以支付买入金额和费用")
            if gross > equity * self.config["max_position_fraction"] + 1e-8:
                raise LedgerError("单只持仓超过账户权益的 25%")
            planned_risk = (fill - stop) * shares + sum(fees.values()) + sum(self._fees(stop * shares, "SELL").values())
            if planned_risk > equity * self.config["planned_risk_fraction"] + 1e-8:
                raise LedgerError("计划止损风险含双边费用超过账户权益的 0.6%")
            max_exposure = (0.5 if drawdown >= 0.08 else 1.0) * equity
            if exposure + gross > max_exposure + 1e-8:
                raise LedgerError("超过当前回撤等级允许的总仓位")
            state = copy.deepcopy(self.state)
            trade = {"id": len(state["trades"]) + 1, "side": "BUY", "symbol": symbol,
                     "name": name, "shares": shares, "price": fill, "reference_price": reference,
                     "gross": gross, "fees": fees, "total_fees": sum(fees.values()),
                     "timestamp": current.isoformat(), "quote_timestamp": quote["timestamp"],
                     "mode": "MANUAL_PAPER_ONLY", "fill_assumption": "visible_ask_plus_adverse_slippage"}
            state["cash"] = round(state["cash"] - cost, 2)
            state["positions"][symbol] = {
                "symbol": symbol, "name": name, "shares": shares, "entry_price": fill,
                "entry_date": current.date().isoformat(), "entry_at": current.isoformat(),
                "entry_fees": sum(fees.values()), "stop_price": stop,
                "high_water_price": max(fill, latest), "last_mark_price": latest,
                "last_mark_at": current.isoformat(),
            }
            state["trades"].append(trade)
            state["last_verified"] = None  # Re-mark all positions before another buy.
            self._commit(state)
            return copy.deepcopy(trade)

    def sell(self, symbol, quote, now=None):
        """Record a full-position paper sale, allowing exits even when frozen."""
        with self._lock:
            current = _now(now)
            if not _market_hours(current):
                raise LedgerError("不在连续竞价交易时段")
            if symbol not in self.state["positions"]:
                raise LedgerError("没有该持仓")
            position = self.state["positions"][symbol]
            if position["entry_date"] >= current.date().isoformat():
                raise LedgerError("T+1 限制：当日买入不能当日卖出")
            self._fresh_quote(quote, current, symbol)
            if self._corporate_action_suspected(position, quote, current):
                raise LedgerError("公司行动待核对股数和现金，不能记录可能失真的模拟卖出")
            bid = _number(quote.get("bid"), "买一价", True)
            depth = _number(quote.get("bid_volume"), "买一数量", True)
            lower = _number(quote.get("limit_down"), "跌停价", True)
            shares = position["shares"]
            if bid < lower - 0.005 or depth < shares:
                raise LedgerError("买盘不足或报价异常，不能假定止损已成交")
            fill = max(lower, math.floor(bid * (1 - self.config["slippage"]) * 100 + 1e-8) / 100)
            gross = round(shares * fill, 2)
            fees = self._fees(gross, "SELL")
            net = round(gross - sum(fees.values()), 2)
            if net < 0:
                raise LedgerError("卖出净回款为负，需人工复核费用")
            pnl = round(net - shares * position["entry_price"] - position["entry_fees"]
                        + position.get("corporate_cash_adjustments", 0), 2)
            state = copy.deepcopy(self.state)
            self._verify_reconciliation(state, symbol, quote, current)
            trade = {"id": len(state["trades"]) + 1, "side": "SELL", "symbol": symbol,
                     "name": position["name"], "shares": shares, "price": fill, "gross": gross,
                     "fees": fees, "total_fees": sum(fees.values()), "realized_pnl": pnl,
                     "corporate_cash_adjustments": position.get("corporate_cash_adjustments", 0),
                     "timestamp": current.isoformat(), "quote_timestamp": quote["timestamp"],
                     "mode": "MANUAL_PAPER_ONLY", "fill_assumption": "visible_bid_minus_adverse_slippage"}
            state["cash"] = round(state["cash"] + net, 2)
            del state["positions"][symbol]
            state["trades"].append(trade)
            state["last_verified"] = None
            self._commit(state)
            return copy.deepcopy(trade)

    def report(self, now=None):
        """Research report. No short-sample annualization or automatic acceptance."""
        with self._lock:
            current = _now(now)
            elapsed_days = max(0, (current - _now(self.state["started_at"])).total_seconds() / 86400)
            last = self.state.get("last_verified")
            trusted_last = last or (self.state["equity_history"][-1] if self.state["equity_history"] else None)
            valuation_current = not self.state["positions"]
            if self.state["positions"] and last:
                stamp = _now(last.get("valuation_asof", last["timestamp"]))
                age = (current - stamp).total_seconds()
                if last.get("kind", "LIVE") == "CLOSE":
                    valuation_current = stamp.date() == current.date() and time(15) <= stamp.time().replace(tzinfo=None) and age >= -5
                else:
                    valuation_current = stamp.date() == current.date() and -5 <= age <= self.config["max_quote_age_seconds"]
                valuation_current = valuation_current and not any(p.get("corporate_action_pending") for p in self.state["positions"].values())
            if not valuation_current:
                equity = None
            else:
                equity = last["equity"] if self.state["positions"] else self.state["cash"]
            cumulative = None if equity is None else equity / self.state["initial_cash"] - 1
            cagr = None
            valuation_asof = _now(last.get("valuation_asof", last["timestamp"])) if self.state["positions"] and last else current
            measured_days = max(0, (valuation_asof - _now(self.state["started_at"])).total_seconds() / 86400)
            if measured_days >= 365 and cumulative is not None and 1 + cumulative > 0:
                cagr = (1 + cumulative) ** (365.25 / measured_days) - 1
            max_drawdown = max((item.get("drawdown", 0) for item in self.state["equity_history"]), default=0)
            max_drawdown = max(max_drawdown, self.state.get("max_recorded_drawdown", 0))
            if last:
                max_drawdown = max(max_drawdown, last["drawdown"])
            return {
                "mode": "MANUAL_PAPER_ONLY", "elapsed_calendar_days": elapsed_days,
                "initial_cash": self.state["initial_cash"], "equity": equity,
                "valuation_stale": not valuation_current,
                "valuation_asof": valuation_asof.isoformat() if valuation_current else None,
                "measured_calendar_days": measured_days if valuation_current else None,
                "last_verified_equity": trusted_last.get("equity") if trusted_last else None,
                "last_verified_at": trusted_last.get("valuation_asof", trusted_last["timestamp"]) if trusted_last else None,
                "cumulative_return": cumulative, "cagr": cagr,
                "max_recorded_drawdown": max_drawdown,
                "trade_records": len(self.state["trades"]),
                "closed_trades": sum(t["side"] == "SELL" for t in self.state["trades"]),
                "equity_observations": len(self.state["equity_history"]),
                "manual_reconciliation_records": len(self.state.get("reconciliations", [])),
                "corporate_cash_adjustments_total": round(sum(r["cash_adjustment"] for r in self.state.get("reconciliations", [])), 2),
                "acceptance": "NOT_VALIDATED",
                "limitations": ["模拟成交不代表真实成交", "记录间断可能漏掉最大回撤", "缺失收盘或公司行动须先核对，不自动假定零分红", "旧净值不作为当前净值年化", "未满 365 日不展示年化", "达标需核查样本覆盖、冻结规则及完整交易成本"],
            }
