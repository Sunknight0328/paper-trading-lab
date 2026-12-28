"""Strict, unvalidated A-share research rules; no return or capital guarantee.

All daily bars must be ascending, unadjusted, and strictly before as_of_date.
Stock metadata must be the snapshot available at decision time. This module does
not make today's valuation/capitalisation valid for historical backtests.
Volume/price features are proxies, never evidence of an account's identity.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import math
import re
from statistics import mean, median


CHINA_TZ = timezone(timedelta(hours=8))
MODEL_VERSION = "research-v1-unvalidated"
CONFIG = {
    "minimum_bars": 250,
    "maximum_daily_bar_age_calendar_days": 10,
    "float_cap_min": 8_000_000_000,
    "float_cap_max": 150_000_000_000,
    "pe_max": 60,
    "amount_median_20_min": 200_000_000,
    "return_20_min": 0.0,
    "return_20_max": 0.20,
    "return_60_max": 0.50,
    "large_up_day": 0.095,
    "large_up_days_20_max": 1,
    "up_down_volume_ratio_min": 1.2,
    "recent_volume_ratio_min": 1.1,
    "recent_volume_ratio_max": 2.5,
    "amplitude_20_max": 0.25,
    "suspect_raw_price_gap": 0.115,
    "entry_buffer": 0.002,
    "atr_stop_multiple": 2.0,
    "stop_distance_min": 0.03,
    "stop_distance_max": 0.07,
    "quote_max_age_seconds": 60,
    "entry_chase_max": 0.015,
    "entry_day_gain_max": 0.06,
    "trailing_activation_gain": 0.08,
    "trailing_distance": 0.07,
    "distribution_volume_multiple": 1.2,
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _day(value):
    if isinstance(value, datetime):
        return _moment(value).date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _moment(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if result.tzinfo is None:
        # Public call convention: naive datetimes mean China local time.
        result = result.replace(tzinfo=CHINA_TZ)
    return result.astimezone(CHINA_TZ)


def _code(symbol):
    value = str(symbol or "").strip().upper()
    match = re.fullmatch(r"(?:(SH|SZ))?(\d{6})(?:\.(SH|SZ))?", value)
    if not match:
        return ""
    prefix, code, suffix = match.groups()
    exchange = prefix or suffix
    if prefix and suffix and prefix != suffix:
        return ""
    if exchange == "SH" and not code.startswith("6"):
        return ""
    if exchange == "SZ" and not code.startswith("0"):
        return ""
    return code


def _main_board(code):
    return code.startswith(("600", "601", "603", "605", "000", "001", "002", "003"))


def _ceil_tick(value):
    return math.ceil(value * 100 - 1e-9) / 100


def _validated_bars(bars, as_of, minimum, label, require_amount_basis=True):
    if not isinstance(bars, (list, tuple)) or len(bars) < minimum:
        return None, f"{label}日线不足 {minimum} 根"
    result = []
    previous_day = None
    for raw in bars:
        if not isinstance(raw, dict):
            return None, f"{label}日线记录格式无效"
        try:
            bar_day = _day(raw["date"])
        except (KeyError, ValueError, TypeError, OverflowError):
            return None, f"{label}日线日期无效"
        if bar_day >= as_of:
            return None, f"{label}包含决策日或未来日线，拒绝时间泄漏"
        if previous_day is not None and bar_day <= previous_day:
            return None, f"{label}日线必须按日期严格升序且不能重复"
        values = {key: _number(raw.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if any(value is None for value in values.values()):
            return None, f"{label}日线字段缺失或非有限数值"
        if any(values[key] <= 0 for key in ("open", "high", "low", "close")):
            return None, f"{label}日线价格必须大于零"
        if values["volume"] < 0:
            return None, f"{label}日线成交量不能为负"
        if values["high"] < max(values["open"], values["close"]) or values["low"] > min(values["open"], values["close"]) or values["high"] < values["low"]:
            return None, f"{label}日线高低价关系无效"
        if raw.get("adjustment", "none") != "none":
            return None, f"{label}必须使用原始不复权日线"
        reported_amount = _number(raw.get("amount"))
        if raw.get("amount") is not None and (reported_amount is None or reported_amount < 0):
            return None, f"{label}日线成交额无效"
        amount_lower_bound = None
        liquidity_amount = reported_amount
        amount_kind = "reported" if reported_amount is not None else "missing"
        if require_amount_basis and reported_amount is None:
            # An explicit raw-price contract is required for the stock-only bound.
            # No inferred amount is ever written to the reported amount field.
            amount_lower_bound = _number(raw.get("amount_lower_bound"))
            mathematical_bound = values["low"] * values["volume"]
            if (raw.get("adjustment") != "none" or amount_lower_bound is None
                    or amount_lower_bound < 0 or not math.isfinite(mathematical_bound)
                    or amount_lower_bound > mathematical_bound + max(0.01, mathematical_bound * 1e-10)):
                return None, f"{label}缺少真实成交额或有效的原始价格成交额下界"
            liquidity_amount = amount_lower_bound
            amount_kind = "conservative_lower_bound"
        result.append({"date": bar_day.isoformat(), **values,
                       "amount": reported_amount, "amount_lower_bound": amount_lower_bound,
                       "liquidity_amount": liquidity_amount, "amount_kind": amount_kind,
                       "source": str(raw.get("source", "unspecified"))})
        previous_day = bar_day
    return result, None


def analyze_setup(stock, bars, index_bars, as_of_date):
    """Return an auditable setup using completed sessions only.

    score is an arbitrary research ranking, not a probability or expected return.
    No turnover history is invented from a current turnover_pct snapshot.
    """
    stock = stock if isinstance(stock, dict) else {}
    result = {"eligible": False, "reasons": [], "score": 0.0,
              "entry_price": None, "stop_price": None, "metrics": {},
              "model_version": MODEL_VERSION, "symbol": stock.get("symbol", "")}
    reasons = result["reasons"]
    try:
        as_of = _day(as_of_date)
        result["as_of_date"] = as_of.isoformat()
    except (ValueError, TypeError, OverflowError):
        reasons.append("决策日期无效")
        return result
    code = _code(stock.get("symbol"))
    name = str(stock.get("name", "")).strip()
    if not code or not _main_board(code):
        reasons.append("仅允许沪深主板普通 A 股")
    if not name or "ST" in name.upper() or "退" in name:
        reasons.append("名称缺失或属于风险警示/退市股票")
    cap, pe = _number(stock.get("float_cap")), _number(stock.get("pe"))
    if cap is None or not CONFIG["float_cap_min"] <= cap <= CONFIG["float_cap_max"]:
        reasons.append("流通市值不在 80 亿至 1500 亿元范围或数据缺失")
    if pe is None or not 0 < pe <= CONFIG["pe_max"]:
        reasons.append("市盈率必须大于 0 且不超过 60，不能缺失")
    clean, error = _validated_bars(bars, as_of, CONFIG["minimum_bars"], "个股")
    if error:
        reasons.append(error)
    benchmark, error = _validated_bars(index_bars, as_of, CONFIG["minimum_bars"], "沪深 300 基准", require_amount_basis=False)
    if error:
        reasons.append(error)
    if clean is None or benchmark is None:
        return result
    if clean[-1]["date"] != benchmark[-1]["date"]:
        reasons.append("个股和基准最新日线日期不一致")
    benchmark_age = (as_of - _day(benchmark[-1]["date"])).days
    if benchmark_age > CONFIG["maximum_daily_bar_age_calendar_days"]:
        reasons.append("基准最新日线距决策日超过 10 个自然日，停止生成候选")
    if any(bar["volume"] <= 0 or bar["liquidity_amount"] <= 0 for bar in clean[-60:]):
        reasons.append("最近 60 个记录中存在无成交日，流动性或数据完整性不合格")

    closes = [bar["close"] for bar in clean]
    last_close = closes[-1]
    recent = clean[-20:]
    daily_returns = [closes[i] / closes[i - 1] - 1 for i in range(len(clean) - 20, len(clean))]
    # This is a rejection heuristic, not a complete corporate-action detector.
    suspect_gap = any(
        abs(clean[i]["open"] / closes[i - 1] - 1) > CONFIG["suspect_raw_price_gap"]
        or abs(closes[i] / closes[i - 1] - 1) > CONFIG["suspect_raw_price_gap"]
        for i in range(len(clean) - 60, len(clean))
    )
    if suspect_gap:
        reasons.append("最近 60 日原始价格出现显著缺口，疑似除权或异常，需人工核对")
    ma20, ma60 = mean(closes[-20:]), mean(closes[-60:])
    prior_ma20 = mean(closes[-21:-1])
    ret20, ret60 = last_close / closes[-21] - 1, last_close / closes[-61] - 1
    amount20 = median(bar["liquidity_amount"] for bar in recent)
    lower_bound_days = sum(bar["amount_kind"] == "conservative_lower_bound" for bar in recent)
    amount_basis = "conservative_lower_bound" if lower_bound_days else "reported"
    up_volume = sum(bar["volume"] for bar, change in zip(recent, daily_returns) if change > 0)
    down_volume = sum(bar["volume"] for bar, change in zip(recent, daily_returns) if change < 0)
    up_down_ratio = up_volume / down_volume if down_volume > 0 else None
    prior_volume = mean(bar["volume"] for bar in clean[-25:-5])
    recent_volume_ratio = mean(bar["volume"] for bar in clean[-5:]) / prior_volume if prior_volume > 0 else None
    amplitude = max(bar["high"] for bar in recent) / min(bar["low"] for bar in recent) - 1
    large_up_days = sum(change >= CONFIG["large_up_day"] for change in daily_returns)
    true_ranges = [max(clean[i]["high"] - clean[i]["low"],
                       abs(clean[i]["high"] - closes[i - 1]),
                       abs(clean[i]["low"] - closes[i - 1]))
                   for i in range(len(clean) - 14, len(clean))]
    atr14 = mean(true_ranges)
    entry = _ceil_tick(max(bar["high"] for bar in recent) * (1 + CONFIG["entry_buffer"]))
    risk_distance = max(CONFIG["atr_stop_multiple"] * atr14, CONFIG["stop_distance_min"] * entry)
    stop = _ceil_tick(entry - risk_distance)
    benchmark_closes = [bar["close"] for bar in benchmark]
    benchmark_ma20, benchmark_ma60 = mean(benchmark_closes[-20:]), mean(benchmark_closes[-60:])
    metrics = {
        "last_bar_date": clean[-1]["date"], "close": last_close,
        "benchmark_bar_age_calendar_days": benchmark_age,
        "ma20": ma20, "ma60": ma60, "prior_ma20": prior_ma20,
        "return_20": ret20, "return_60": ret60,
        "median_amount_20": None if lower_bound_days else amount20,
        "liquidity_amount_median_20": amount20,
        "liquidity_amount_basis": amount_basis,
        "liquidity_lower_bound_days_20": lower_bound_days,
        "liquidity_sources": sorted({bar["source"] for bar in recent}),
        "large_up_days_20": large_up_days,
        "up_down_volume_ratio_20": up_down_ratio,
        "recent5_prior20_volume_ratio": recent_volume_ratio,
        "amplitude_20": amplitude, "atr14": atr14,
        "stop_distance_pct": risk_distance / entry,
        "benchmark_close": benchmark_closes[-1],
        "benchmark_ma20": benchmark_ma20, "benchmark_ma60": benchmark_ma60,
        "turnover_history_available": False,
        "price_volume_is_proxy_only": True,
        "suspected_raw_price_gap": suspect_gap,
    }
    result["metrics"] = metrics
    result["entry_price"], result["stop_price"] = entry, stop
    checks = [
        (amount20 >= CONFIG["amount_median_20_min"], "20 日成交额（或其保守下界）中位数低于 2 亿元"),
        (CONFIG["return_20_min"] <= ret20 <= CONFIG["return_20_max"], "20 日涨幅不在 0% 至 20% 范围"),
        (ret60 < CONFIG["return_60_max"], "60 日涨幅达到或超过 50%"),
        (large_up_days <= CONFIG["large_up_days_20_max"], "20 日内至少两次单日上涨达到 9.5%，排除过热候选"),
        (last_close > ma20 > ma60 and ma20 > prior_ma20, "个股趋势条件不满足"),
        (up_down_ratio is not None and up_down_ratio >= CONFIG["up_down_volume_ratio_min"], "20 日上涨/下跌成交量比不足或缺少下跌样本"),
        (recent_volume_ratio is not None and CONFIG["recent_volume_ratio_min"] <= recent_volume_ratio <= CONFIG["recent_volume_ratio_max"], "近 5 日量能相对前 20 日不在 1.1 至 2.5 倍范围"),
        (amplitude <= CONFIG["amplitude_20_max"], "20 日振幅超过 25%"),
        (benchmark_closes[-1] > benchmark_ma20 > benchmark_ma60, "沪深 300 基准趋势条件不满足"),
        (risk_distance / entry <= CONFIG["stop_distance_max"], "所需初始止损距离超过 7%"),
    ]
    reasons.extend(reason for passed, reason in checks if not passed)
    if not reasons:
        result["eligible"] = True
        # Fixed, intentionally unoptimised ranking; eligibility is independent.
        components = {
            "volume_balance": 25 * min(up_down_ratio / 2.0, 1.0),
            "liquidity": 20 * min(amount20 / 1_000_000_000, 1.0),
            "trend": 20 * min(max(ma20 / ma60 - 1, 0) / 0.10, 1.0),
            "range_stability": 15 * (1 - min(amplitude / CONFIG["amplitude_20_max"], 1.0)),
            "risk_distance": 20 * (1 - min(risk_distance / entry / CONFIG["stop_distance_max"], 1.0)),
        }
        metrics["score_components"] = components
        result["score"] = round(sum(components.values()), 2)
    return result


def _quote_error(quote, now):
    if not isinstance(quote, dict):
        return "行情记录格式无效"
    try:
        raw_timestamp = quote.get("timestamp")
        timestamp = raw_timestamp if isinstance(raw_timestamp, datetime) else datetime.fromisoformat(str(raw_timestamp))
        if timestamp.tzinfo is None:
            return "行情时间戳必须明确时区"
        timestamp = _moment(timestamp)
    except (ValueError, TypeError, OverflowError):
        return "行情时间戳缺失或无效"
    age = (now - timestamp).total_seconds()
    if timestamp.date() != now.date():
        return "行情不是今天的数据"
    if age < 0:
        return "行情时间戳在未来，拒绝使用"
    if age > CONFIG["quote_max_age_seconds"]:
        return "行情超过 60 秒有效期"
    if (_number(quote.get("price")) or 0) <= 0 or (_number(quote.get("prev_close")) or 0) <= 0:
        return "行情价格或昨收无效"
    return None


def entry_signal(setup, quote, now):
    """A fresh observable entry alert, not an order or guaranteed fill."""
    def no(reason):
        return {"triggered": False, "reason": reason}
    try:
        now = _moment(now)
    except (ValueError, TypeError, OverflowError):
        return no("当前时间无效")
    if not isinstance(setup, dict) or not isinstance(quote, dict):
        return no("候选或行情记录格式无效")
    if not setup.get("eligible"):
        return no("候选未通过严格筛选")
    if setup.get("as_of_date") != now.date().isoformat():
        return no("候选方案不是当前交易日生成")
    if not _code(setup.get("symbol")) or _code(setup.get("symbol")) != _code(quote.get("symbol")):
        return no("行情代码与候选不一致")
    error = _quote_error(quote, now)
    if error:
        return no(error)
    current_time = now.time().replace(tzinfo=None)
    if now.weekday() >= 5 or not (time(9, 45) <= current_time <= time(11, 30) or time(13) <= current_time <= time(14, 45)):
        return no("当前不在新建仓观察时段")
    entry, price = _number(setup.get("entry_price")), _number(quote.get("price"))
    if entry is None or entry <= 0:
        return no("候选买入触发价无效")
    setup_metrics = setup.get("metrics")
    setup_close = _number(setup_metrics.get("close")) if isinstance(setup_metrics, dict) else None
    if setup_close is None or setup_close <= 0:
        return no("候选缺少原始日线收盘基准")
    if abs(float(quote["prev_close"]) - setup_close) > 0.015:
        return no("行情前收与候选日线基准不一致，疑似除权或日线过期，停止新建仓")
    if not entry <= price <= entry * (1 + CONFIG["entry_chase_max"]):
        return no("未突破触发价或已超过允许追价区间")
    if price / float(quote["prev_close"]) - 1 >= CONFIG["entry_day_gain_max"]:
        return no("当日涨幅达到 6%，不追高")
    limit_up = _number(quote.get("limit_up"))
    if limit_up is None or limit_up <= 0:
        return no("缺少有效涨停价，不能确认可成交性")
    if price >= limit_up - 0.005:
        return no("当前已到涨停价，不能假设买入成交")
    ask, ask_volume = _number(quote.get("ask")), _number(quote.get("ask_volume"))
    if ask is None or ask <= 0 or ask_volume is None or ask_volume <= 0:
        return no("缺少有效卖盘，不能假设买入成交")
    if ask > entry * (1 + CONFIG["entry_chase_max"]):
        return no("可见卖价超过允许追价区间")
    return {"triggered": True, "reason": "候选突破且行情新鲜；需按可见报价手动确认成交"}


def exit_signal(position, quote, bars, now):
    """Return a sell condition and execution blocks separately.

    triggered=True, blocked=True means a risk event exists but cannot currently
    be executed. Persist returned stop_price and high_water_price on every valid
    call; their state must survive restarts. Stops cannot ensure a fill price.
    """
    result = {"triggered": False, "reason": "尚未触发退出条件", "blocked": False}
    if not isinstance(position, dict) or not isinstance(quote, dict):
        return {**result, "blocked": True, "reason": "持仓或行情记录格式无效"}
    try:
        now = _moment(now)
        entry_date = _day(position["entry_date"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return {**result, "blocked": True, "reason": "持仓日期或当前时间无效"}
    entry_price, old_stop = _number(position.get("entry_price")), _number(position.get("stop_price"))
    if entry_price is None or entry_price <= 0 or old_stop is None or old_stop <= 0:
        return {**result, "blocked": True, "reason": "持仓成本或已有止损价无效"}
    result["stop_price"] = old_stop
    if not _code(position.get("symbol")) or _code(position.get("symbol")) != _code(quote.get("symbol")):
        return {**result, "blocked": True, "reason": "行情代码与持仓不一致"}
    error = _quote_error(quote, now)
    if error:
        return {**result, "blocked": True, "reason": error}
    if entry_date > now.date():
        return {**result, "blocked": True, "reason": "持仓买入日期在未来"}
    price = float(quote["price"])
    high_water = max(_number(position.get("high_water_price")) or entry_price, entry_price, price)
    stop = old_stop
    if high_water >= entry_price * (1 + CONFIG["trailing_activation_gain"]):
        stop = max(stop, _ceil_tick(high_water * (1 - CONFIG["trailing_distance"])))
    result["stop_price"], result["high_water_price"] = stop, high_water
    causes = []
    if price <= stop:
        causes.append("价格触及只上移的保护止损")
    clean, error = _validated_bars(bars, now.date(), 20, "持仓", require_amount_basis=False)
    if clean is not None and (now.date() - _day(clean[-1]["date"])).days > CONFIG["maximum_daily_bar_age_calendar_days"]:
        error = "持仓最新日线超过 10 个自然日，停用均线退出条件；现价保护止损仍有效"
    if error:
        result["technical_data_reason"] = error
    else:
        ma20 = mean(bar["close"] for bar in clean[-20:])
        avg_volume = mean(bar["volume"] for bar in clean[-20:])
        live_volume = _number(quote.get("volume"))
        if (price < ma20 and price < float(quote["prev_close"])
                and avg_volume > 0 and live_volume is not None
                and live_volume >= CONFIG["distribution_volume_multiple"] * avg_volume):
            causes.append("跌破前 20 日均线，且下跌时累计成交量已高于日均量")
    result["triggered"] = bool(causes)
    blocks = []
    if entry_date == now.date():
        blocks.append("T+1：当天新买入股份不能当天卖出")
    bid, bid_volume = _number(quote.get("bid")), _number(quote.get("bid_volume"))
    limit_down = _number(quote.get("limit_down"))
    no_bid = bid is None or bid <= 0 or bid_volume is None or bid_volume <= 0
    if no_bid:
        blocks.append("跌停且没有有效买盘" if limit_down is not None and price <= limit_down + 0.005 else "没有有效买盘，无法确认卖出成交")
    current_time = now.time().replace(tzinfo=None)
    if now.weekday() >= 5 or not (time(9, 30) <= current_time <= time(11, 30) or time(13) <= current_time <= time(15)):
        blocks.append("当前不在连续交易/收盘竞价时段")
    result["blocked"] = bool(blocks)
    if causes or blocks:
        result["reason"] = "；".join(causes + blocks)
    return result
