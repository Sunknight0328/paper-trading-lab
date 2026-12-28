"""Public, read-only A-share market data; Python standard library only.

Sources checked on 2026-11-16 (before the A-share open):
* Eastmoney clist: current Shanghai/Shenzhen main-board universe (all pages).
* Sina Market_Center: complete current A-share universe, then main-board filter,
  used when Eastmoney is unavailable. Its caps are CNY 10,000; volume is shares.
* Tencent qt: timestamped quotes. Volumes in the feed are lots of 100 shares;
  market capitalisation is in CNY 100 million; amount field 57 is CNY 10,000.
* Eastmoney kline: daily OHLC, lots of 100 shares, and amount in CNY.
* Sina CN_MarketData: unadjusted daily OHLCV fallback (volume in shares).
  Sina does not provide traded amount. For main-board stocks only, low * volume
  and high * volume bound that amount; amount itself stays None. Indices do not
  have this price-times-volume relationship and receive no such bounds.

All returned volumes are SHARES and amounts/capitalisations are CNY. Missing
numeric fields remain None. These are public website endpoints, not an exchange
SLA: they can change, stop responding, or deliver delayed data. A successful HTTP
request does NOT establish a fresh quote. Source quote timestamps are preserved.
Do not use universe() snapshot prices as a substitute for timestamped quotes().

history() is UNADJUSTED. history_adjusted() uses current forward-adjusted prices
and is for live technical indicators, not historical point-in-time backtesting.
Both can include a partially formed current-day candle: the caller must exclude
that candle when its rules require a completed daily bar.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import re
import threading
import time
from typing import Any, Iterable
import urllib.error
import urllib.parse
import urllib.request


CST = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (compatible; ASharePaperModel/1.0)"
QUOTE_URL = "https://qt.gtimg.cn/q="
UNIVERSE_URL = "https://push2.eastmoney.com/api/qt/clist/get"
HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
SINA_COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
SINA_UNIVERSE_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
SINA_HISTORY_URL = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"


class MarketDataError(RuntimeError):
    """An unavailable, incomplete, malformed, or inconsistent source response."""


def _number(value: Any, multiplier: float = 1.0) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value) * multiplier
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _positive(value: Any, multiplier: float = 1.0) -> float | None:
    result = _number(value, multiplier)
    return result if result is not None and result > 0 else None


def _nonnegative(value: Any, multiplier: float = 1.0) -> float | None:
    result = _number(value, multiplier)
    return result if result is not None and result >= 0 else None


def normalize_symbol(value: str) -> str:
    """Accept sh600000, 600000.SH, or an unambiguous six-digit A-share code.

    Explicitly prefixed Shanghai/Shenzhen indices are also allowed for benchmark
    data. Universe filtering is separate, so indices never enter the stock pool.
    """
    if not isinstance(value, str):
        raise ValueError("Stock symbol must be a string")
    symbol = value.strip().lower()
    suffix = re.fullmatch(r"(\d{6})\.(sh|sz)", symbol)
    if suffix:
        symbol = suffix.group(2) + suffix.group(1)
    elif re.fullmatch(r"\d{6}", symbol):
        if symbol.startswith("6"):
            symbol = "sh" + symbol
        elif symbol.startswith(("0", "3")):
            symbol = "sz" + symbol
        else:
            raise ValueError(f"Cannot infer Shanghai/Shenzhen market: {value!r}")
    if not re.fullmatch(r"(?:sh|sz)\d{6}", symbol):
        raise ValueError(f"Invalid Shanghai/Shenzhen symbol: {value!r}")
    return symbol


def is_mainboard_symbol(value: str) -> bool:
    try:
        symbol = normalize_symbol(value)
    except ValueError:
        return False
    return bool(re.fullmatch(r"(?:sh60\d{4}|sz00\d{4})", symbol))


def quote_age_seconds(quote: dict[str, Any], now: datetime | None = None) -> float | None:
    """Age of the SOURCE timestamp; None for missing/naive/invalid timestamps.

    A negative result means the source time is in the future and should not be
    treated as fresh. This function does not infer exchange open/holiday status.
    """
    try:
        stamp = datetime.fromisoformat(quote["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        return None
    current = now or datetime.now(CST)
    if current.tzinfo is None:
        raise ValueError("now must include a timezone")
    return (current - stamp).total_seconds()


def is_quote_fresh(quote: dict[str, Any], max_age_seconds: float = 90,
                   now: datetime | None = None) -> bool:
    if not math.isfinite(max_age_seconds) or max_age_seconds < 0:
        raise ValueError("max_age_seconds must be finite and nonnegative")
    age = quote_age_seconds(quote, now)
    return age is not None and 0 <= age <= max_age_seconds


def parse_tencent_quote(symbol: str, fields: str | list[str]) -> dict[str, Any]:
    """Parse one Tencent record without replacing source time with local time."""
    symbol = normalize_symbol(symbol)
    parts = fields.split("~") if isinstance(fields, str) else fields
    if len(parts) < 49 or parts[2] != symbol[2:]:
        raise MarketDataError(f"Tencent quote layout/code mismatch for {symbol}")

    def field(index: int) -> str | None:
        return parts[index] if index < len(parts) else None

    timestamp = None
    raw_timestamp = field(30)
    if raw_timestamp and re.fullmatch(r"\d{14}", raw_timestamp):
        try:
            timestamp = datetime.strptime(raw_timestamp, "%Y%m%d%H%M%S").replace(
                tzinfo=CST).isoformat()
        except ValueError:
            pass
    # Field 57 retains decimals; field 37 is rounded to integer CNY 10,000.
    amount = _nonnegative(field(57), 10_000)
    if amount is None:
        detail = (field(35) or "").split("/")
        if len(detail) == 3:
            amount = _nonnegative(detail[2])
    if amount is None:
        amount = _nonnegative(field(37), 10_000)
    return {
        "symbol": symbol,
        "name": parts[1].strip(),
        "price": _positive(field(3)),
        "prev_close": _positive(field(4)),
        "open": _positive(field(5)),
        "high": _positive(field(33)),
        "low": _positive(field(34)),
        "volume": _nonnegative(field(6), 100),
        "amount": amount,
        "bid": _positive(field(9)),
        "ask": _positive(field(19)),
        "bid_volume": _nonnegative(field(10), 100),
        "ask_volume": _nonnegative(field(20), 100),
        "timestamp": timestamp,
        "turnover_pct": _nonnegative(field(38)),
        "float_cap": _positive(field(44), 100_000_000),
        "total_cap": _positive(field(45), 100_000_000),
        "pe": _number(field(39)),
        "limit_up": _positive(field(47)),
        "limit_down": _positive(field(48)),
        "source": "tencent_qt",
    }


def _parse_universe_row(row: dict[str, Any]) -> dict[str, Any]:
    code, market = str(row.get("f12", "")), row.get("f13")
    if not re.fullmatch(r"\d{6}", code) or market not in (0, 1):
        raise MarketDataError("Eastmoney universe has an invalid code/market")
    stamp = _number(row.get("f124"))
    timestamp = None
    if stamp is not None and stamp > 0:
        try:
            timestamp = datetime.fromtimestamp(stamp, CST).isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    return {
        "symbol": ("sh" if market == 1 else "sz") + code,
        "name": str(row.get("f14") or "").strip(),
        "price": _positive(row.get("f2")),
        "prev_close": _positive(row.get("f18")),
        "open": _positive(row.get("f17")),
        "high": _positive(row.get("f15")),
        "low": _positive(row.get("f16")),
        "volume": _nonnegative(row.get("f5"), 100),
        "amount": _nonnegative(row.get("f6")),
        "turnover_pct": _nonnegative(row.get("f8")),
        "pe": _number(row.get("f9")),
        "total_cap": _positive(row.get("f20")),
        "float_cap": _positive(row.get("f21")),
        "timestamp": timestamp,
        "source": "eastmoney_clist",
    }


def _parse_klines(klines: list[str], adjustment: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in klines:
        if not isinstance(line, str):
            raise MarketDataError("Eastmoney kline row must be text")
        parts = line.split(",")
        if len(parts) < 7:
            raise MarketDataError("Eastmoney kline row has fewer than 7 fields")
        try:
            parsed_date = datetime.strptime(parts[0], "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise MarketDataError("Eastmoney kline contains an invalid date") from exc
        if parsed_date in seen:
            raise MarketDataError(f"Duplicate history date: {parsed_date}")
        seen.add(parsed_date)
        row = {
            "date": parsed_date,
            "open": _positive(parts[1]),
            "close": _positive(parts[2]),
            "high": _positive(parts[3]),
            "low": _positive(parts[4]),
            "volume": _nonnegative(parts[5], 100),
            "amount": _nonnegative(parts[6]),
            "amount_kind": "actual" if _nonnegative(parts[6]) is not None else "unavailable",
            "turnover_pct": _nonnegative(parts[10]) if len(parts) > 10 else None,
            "adjustment": adjustment,
            "source": "eastmoney_kline",
        }
        # Missing values are retained; inconsistent non-missing prices fail shut.
        prices = [row[key] for key in ("open", "close", "high", "low")]
        if all(value is not None for value in prices):
            if (row["low"] > min(row["open"], row["close"]) or
                    row["high"] < max(row["open"], row["close"])):
                raise MarketDataError(f"Inconsistent OHLC prices on {parsed_date}")
        rows.append(row)
    return sorted(rows, key=lambda row: row["date"])


def _parse_sina_universe_row(row: dict[str, Any]) -> dict[str, Any]:
    """Sina universe volume/amount are shares/CNY; market caps are CNY 10,000.

    Sina supplies a time-of-day, without its calendar date. Preserve that string
    separately and leave timestamp None; never attach the local retrieval date.
    """
    symbol = str(row.get("symbol", "")).lower()
    if not re.fullmatch(r"(?:sh|sz|bj)\d{6}", symbol):
        raise MarketDataError("Sina universe has an invalid symbol")
    if str(row.get("code", "")) != symbol[2:]:
        raise MarketDataError("Sina universe symbol/code mismatch")
    return {
        "symbol": symbol, "name": str(row.get("name") or "").strip(),
        "price": _positive(row.get("trade")),
        "prev_close": _positive(row.get("settlement")),
        "open": _positive(row.get("open")),
        "high": _positive(row.get("high")),
        "low": _positive(row.get("low")),
        "volume": _nonnegative(row.get("volume")),
        "amount": _nonnegative(row.get("amount")),
        "turnover_pct": _nonnegative(row.get("turnoverratio")),
        "pe": _number(row.get("per")),
        "total_cap": _positive(row.get("mktcap"), 10_000),
        "float_cap": _positive(row.get("nmc"), 10_000),
        "timestamp": None, "source_time": row.get("ticktime"),
        "source": "sina_market_center",
    }


def _parse_sina_klines(raw_rows: list[dict[str, Any]], symbol: str) -> list[dict[str, Any]]:
    """Parse raw daily bars, retaining absent amount and bounding stocks only."""
    rows = []
    seen = set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise MarketDataError("Sina kline contains an invalid row")
        try:
            day = datetime.strptime(str(raw.get("day", ""))[:10], "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise MarketDataError("Sina kline contains an invalid date") from exc
        if day in seen:
            raise MarketDataError(f"Duplicate Sina history date: {day}")
        seen.add(day)
        row = {"date": day,
               **{key: _positive(raw.get(key)) for key in ("open", "high", "low", "close")},
               "volume": _nonnegative(raw.get("volume")), "amount": None,
               "amount_kind": "unavailable", "adjustment": "none", "source": "sina_kline"}
        if all(row[key] is not None for key in ("open", "high", "low", "close")):
            if (row["low"] > min(row["open"], row["close"]) or
                    row["high"] < max(row["open"], row["close"])):
                raise MarketDataError(f"Inconsistent Sina OHLC on {day}")
        if (is_mainboard_symbol(symbol) and row["volume"] is not None and
                row["low"] is not None and row["high"] is not None):
            lower = _nonnegative(row["low"] * row["volume"])
            upper = _nonnegative(row["high"] * row["volume"])
            if lower is not None and upper is not None:
                row.update(amount_lower_bound=lower, amount_upper_bound=upper,
                           amount_kind="conservative_lower_bound")
        rows.append(row)
    return sorted(rows, key=lambda row: row["date"])


class Provider:
    """Rate-limited public website data adapter; no brokerage credentials needed.

    Requests have a bounded timeout, at most two attempts by default, and a
    minimum gap. No method falls back to a handpicked or example stock universe.
    A partial quote batch or incomplete universe raises MarketDataError.
    """

    def __init__(self, timeout: float = 12.0, min_interval: float = 0.3,
                 attempts: int = 2):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        if not math.isfinite(min_interval) or min_interval < 0:
            raise ValueError("min_interval must be finite and nonnegative")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 3:
            raise ValueError("attempts must be an integer between 1 and 3")
        self.timeout = timeout
        self.min_interval = min_interval
        self.attempts = attempts
        self._lock = threading.Lock()
        self._last_request = float("-inf")
        self.last_universe_meta: dict[str, Any] | None = None
        self._history_primary_error = None
        self.last_history_meta: dict[str, Any] = {}

    def _request(self, url: str, encoding: str = "utf-8") -> str:
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            with self._lock:
                gap = self.min_interval - (time.monotonic() - self._last_request)
                if gap > 0:
                    time.sleep(gap)
                self._last_request = time.monotonic()
            request = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Referer": ("https://gu.qq.com/" if "gtimg.cn" in url else
                            "https://finance.sina.com.cn/" if "sina.com.cn" in url else
                            "https://quote.eastmoney.com/"),
                "Accept": "application/json,text/plain,*/*",
            })
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = response.read(10_000_001)
                if len(payload) > 10_000_000:
                    raise MarketDataError("Source response exceeds 10 MB limit")
                return payload.decode(encoding)
            except (urllib.error.URLError, TimeoutError, OSError, UnicodeError) as exc:
                last_error = exc
                if attempt + 1 < self.attempts:
                    time.sleep(0.5 * (attempt + 1))
        host = urllib.parse.urlsplit(url).netloc
        raise MarketDataError(
            f"Cannot read {host} after {self.attempts} attempt(s): {last_error}") from last_error

    def _get_json(self, base: str, params: dict[str, Any]) -> dict[str, Any]:
        url = base + "?" + urllib.parse.urlencode(params)
        text = self._request(url)
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise MarketDataError(f"Invalid JSON from {urllib.parse.urlsplit(base).netloc}") from exc
        if not isinstance(payload, dict) or payload.get("rc") != 0:
            raise MarketDataError(f"Source returned an error for {base}")
        return payload

    def universe(self) -> list[dict[str, Any]]:
        """Return the COMPLETE currently listed Shanghai/Shenzhen main-board pool.

        This current universe is not a historical point-in-time stock universe.
        ST stocks are deliberately left identifiable for the caller's risk filter.
        The source's main-board selector is checked again against stock prefixes.
        If Eastmoney fails, a complete independently verified Sina list is tried.
        The selected source and the first failure are exposed in source metadata.
        """
        self.last_universe_meta = None
        try:
            return self._universe_eastmoney()
        except MarketDataError as eastmoney_error:
            try:
                result = self._universe_sina()
            except MarketDataError as sina_error:
                raise MarketDataError(
                    f"No complete stock universe. Eastmoney: {eastmoney_error}; "
                    f"Sina: {sina_error}") from sina_error
            self.last_universe_meta["fallback_reason"] = str(eastmoney_error)
            return result

    def _universe_eastmoney(self) -> list[dict[str, Any]]:
        page_size = 100  # The website caps requests to 100, even when pz is larger.
        expected_total: int | None = None
        all_rows: dict[str, dict[str, Any]] = {}
        self.last_universe_meta = None
        for page in range(1, 101):
            payload = self._get_json(UNIVERSE_URL, {
                "pn": page, "pz": page_size, "po": 1, "np": 1, "fltt": 2,
                "invt": 2, "fid": "f12", "fs": "m:0+t:6,m:1+t:2",
                "fields": "f12,f13,f14,f2,f18,f15,f16,f17,f5,f6,f8,f9,f20,f21,f124",
            })
            data = payload.get("data")
            if not isinstance(data, dict):
                raise MarketDataError(f"Missing universe data on page {page}")
            total = data.get("total")
            if isinstance(total, bool) or not isinstance(total, int) or not 0 < total <= 10_000:
                raise MarketDataError("Invalid universe total count")
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise MarketDataError("Universe count changed during pagination; retry later")
            raw_rows = data.get("diff")
            if isinstance(raw_rows, dict):
                raw_rows = list(raw_rows.values())
            if not isinstance(raw_rows, list) or not raw_rows:
                raise MarketDataError(f"Empty/invalid universe page {page}")
            expected_page_rows = min(page_size, expected_total - len(all_rows))
            if len(raw_rows) != expected_page_rows:
                raise MarketDataError(
                    f"Incomplete universe page {page}: got {len(raw_rows)}, "
                    f"expected {expected_page_rows}")
            for raw in raw_rows:
                if not isinstance(raw, dict):
                    raise MarketDataError("Invalid universe row")
                row = _parse_universe_row(raw)
                if row["symbol"] in all_rows:
                    raise MarketDataError(f"Repeated universe symbol: {row['symbol']}")
                all_rows[row["symbol"]] = row
            if len(all_rows) == expected_total:
                result = sorted((row for row in all_rows.values()
                                 if is_mainboard_symbol(row["symbol"])),
                                key=lambda row: row["symbol"])
                if not result:
                    raise MarketDataError("No Shanghai/Shenzhen main-board stocks returned")
                self.last_universe_meta = {
                    "source": "eastmoney_clist", "reported_total": expected_total,
                    "received_total": len(all_rows), "mainboard_total": len(result),
                    "pages": page, "fetched_at": datetime.now(CST).isoformat(),
                    "note": "Current universe; snapshot prices may be delayed",
                }
                return result
        raise MarketDataError("Universe exceeded the 100-page safety limit")

    def _get_sina_json(self, base: str, params: dict[str, Any]) -> Any:
        raw = self._request(base + "?" + urllib.parse.urlencode(params))
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise MarketDataError("Sina returned invalid JSON") from exc

    def _sina_universe_count(self) -> int:
        payload = self._get_sina_json(SINA_COUNT_URL, {"node": "hs_a"})
        if isinstance(payload, bool) or not re.fullmatch(r"\d+", str(payload)):
            raise MarketDataError("Sina returned an invalid universe count")
        total = int(payload)
        if not 0 < total <= 20_000:
            raise MarketDataError("Sina universe total outside safety limit")
        return total

    def _universe_sina(self) -> list[dict[str, Any]]:
        page_size = 80
        expected_total = self._sina_universe_count()
        all_rows: dict[str, dict[str, Any]] = {}
        pages = (expected_total + page_size - 1) // page_size
        for page in range(1, pages + 1):
            raw_rows = self._get_sina_json(SINA_UNIVERSE_URL, {
                "page": page, "num": page_size, "sort": "symbol", "asc": 1,
                "node": "hs_a", "symbol": "", "_s_r_a": "page",
            })
            expected_rows = min(page_size, expected_total - len(all_rows))
            if not isinstance(raw_rows, list) or len(raw_rows) != expected_rows:
                actual = len(raw_rows) if isinstance(raw_rows, list) else "non-list"
                raise MarketDataError(
                    f"Incomplete Sina universe page {page}: got {actual}, expected {expected_rows}")
            for raw in raw_rows:
                if not isinstance(raw, dict):
                    raise MarketDataError("Sina returned an invalid universe row")
                row = _parse_sina_universe_row(raw)
                if row["symbol"] in all_rows:
                    raise MarketDataError(f"Repeated Sina universe symbol: {row['symbol']}")
                all_rows[row["symbol"]] = row
        if self._sina_universe_count() != expected_total:
            raise MarketDataError("Sina universe count changed during pagination; retry later")
        if len(all_rows) != expected_total:
            raise MarketDataError("Sina complete-universe count mismatch")
        result = sorted((row for row in all_rows.values()
                         if is_mainboard_symbol(row["symbol"])), key=lambda row: row["symbol"])
        if not result:
            raise MarketDataError("Sina universe contains no main-board stocks")
        self.last_universe_meta = {
            "source": "sina_market_center", "reported_total": expected_total,
            "received_total": len(all_rows), "mainboard_total": len(result),
            "pages": pages, "fetched_at": datetime.now(CST).isoformat(),
            "note": "Current all-A-share source filtered to Shanghai/Shenzhen main boards; "
                    "snapshot has no source date and must not generate live signals",
        }
        return result

    def quotes(self, symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
        if isinstance(symbols, str):
            raise ValueError("quotes expects a list of symbols, not one string")
        requested = list(dict.fromkeys(normalize_symbol(symbol) for symbol in symbols))
        result: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(requested), 80):
            batch = requested[offset:offset + 80]
            text = self._request(QUOTE_URL + ",".join(batch), encoding="gb18030")
            for match in re.finditer(r'v_((?:sh|sz)\d{6})="([^"\r\n]*)"', text):
                symbol, record = match.groups()
                if symbol not in batch:
                    continue
                if symbol in result:
                    raise MarketDataError(f"Duplicate Tencent quote for {symbol}")
                result[symbol] = parse_tencent_quote(symbol, record)
            missing = set(batch) - result.keys()
            if missing:
                raise MarketDataError("Missing Tencent quotes: " + ", ".join(sorted(missing)))
        return result

    def history(self, symbol: str, count: int = 300) -> list[dict[str, Any]]:
        """Unadjusted daily OHLCV; traded amount only when the source supplies it.

        If Eastmoney fails, Sina raw OHLCV is used. Sina's amount stays None;
        main-board stock rows carry explicit conservative amount bounds instead.
        """
        symbol = normalize_symbol(symbol)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
            raise ValueError("count must be an integer between 1 and 1000")
        try:
            if self._history_primary_error is not None:
                raise MarketDataError(self._history_primary_error)
            rows = self._history(symbol, count, adjusted=False)
        except MarketDataError as eastmoney_error:
            # Probe once per provider/scan. Repeatedly retrying a failed host for
            # thousands of symbols only delays the working, labelled fallback.
            self._history_primary_error = str(eastmoney_error)
            try:
                raw = self._get_sina_json(SINA_HISTORY_URL, {
                    "symbol": symbol, "scale": 240, "ma": "no", "datalen": count,
                })
                if not isinstance(raw, list) or not raw:
                    raise MarketDataError(f"No Sina daily history for {symbol}")
                rows = _parse_sina_klines(raw, symbol)[-count:]
            except MarketDataError as sina_error:
                raise MarketDataError(
                    f"No raw daily history for {symbol}. Eastmoney: {eastmoney_error}; "
                    f"Sina: {sina_error}") from sina_error
            self.last_history_meta[symbol] = {
                "source": "sina_kline", "rows": len(rows), "adjustment": "none",
                "amount_available": False, "fallback_reason": str(eastmoney_error),
            }
            return rows
        self.last_history_meta[symbol] = {
            "source": "eastmoney_kline", "rows": len(rows), "adjustment": "none",
            "amount_available": True,
        }
        return rows

    def history_adjusted(self, symbol: str, count: int = 300) -> list[dict[str, Any]]:
        """Current forward-adjusted OHLC for live indicators, not execution prices.

        Volume/amount still represent actual historical trades. Forward adjustment
        can change after distributions; this is not a point-in-time backtest feed.
        """
        return self._history(symbol, count, adjusted=True)

    def _history(self, symbol: str, count: int, adjusted: bool) -> list[dict[str, Any]]:
        symbol = normalize_symbol(symbol)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
            raise ValueError("count must be an integer between 1 and 1000")
        secid = ("1." if symbol.startswith("sh") else "0.") + symbol[2:]
        payload = self._get_json(HISTORY_URL, {
            "secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": 101, "fqt": 1 if adjusted else 0,
            "end": datetime.now(CST).strftime("%Y%m%d"), "lmt": count,
        })
        data = payload.get("data")
        if not isinstance(data, dict) or str(data.get("code")) != symbol[2:]:
            raise MarketDataError(f"Missing history/code mismatch for {symbol}")
        klines = data.get("klines")
        if not isinstance(klines, list) or not klines:
            raise MarketDataError(f"No daily history returned for {symbol}")
        # A recent listing may legitimately have fewer than count rows.
        return _parse_klines(klines, "qfq" if adjusted else "none")[-count:]
