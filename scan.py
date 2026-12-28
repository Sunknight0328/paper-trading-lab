"""Daily universe research scan. No orders and no synthetic market observations."""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import os
import uuid

from market_data import Provider
from strategy import analyze_setup

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
CST = timezone(timedelta(hours=8))


def now_cst():
    return datetime.now(CST)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def history_cached(provider, symbol, as_of, count=300):
    folder = DATA / "history" / as_of
    path = folder / (symbol + ".json")
    existing = read_json(path)
    if existing is not None:
        return existing
    bars = provider.history(symbol, count=count)
    # The current day's partial candle cannot enter a pre-session setup.
    bars = [bar for bar in bars if bar["date"] < as_of]
    if not bars:
        raise ValueError(f"{symbol}: no completed historical bars")
    write_json(path, bars)
    return bars


def preliminary(stock):
    """Cheap necessary conditions; this is not the final screen."""
    symbol = stock.get("symbol", "")
    name = stock.get("name", "").upper()
    try:
        return (symbol.startswith(("sh600", "sh601", "sh603", "sh605", "sz000", "sz001", "sz002", "sz003"))
                and not any(s in name for s in ("ST", "退"))
                and 8e9 <= float(stock.get("float_cap") or 0) <= 150e9
                and 0 < float(stock.get("pe") or 0) <= 60)
    except (ValueError, TypeError):
        return False


def run_scan(progress=None):
    DATA.mkdir(parents=True, exist_ok=True)
    lock = DATA / "scan.lock"
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if time.time() - lock.stat().st_mtime > 7200:
            lock.unlink()
            return run_scan(progress)
        raise RuntimeError("已有日线扫描正在运行，请等待当前扫描完成。") from None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"pid": os.getpid(), "started_at": now_cst().isoformat()}, out)
        return _run_scan(progress)
    finally:
        lock.unlink(missing_ok=True)


def _run_scan(progress=None):
    DATA.mkdir(parents=True, exist_ok=True)
    started = now_cst()
    as_of = started.date().isoformat()
    provider = Provider()
    report = progress or (lambda msg: print(msg, flush=True))
    report("读取沪深主板股票池…")
    saved_universe = read_json(DATA / "universe.json", {})
    if str(saved_universe.get("fetched_at", "")).startswith(as_of) and saved_universe.get("stocks"):
        universe = saved_universe["stocks"]
    else:
        universe = provider.universe()
        write_json(DATA / "universe.json", {"fetched_at": started.isoformat(), "stocks": universe,
                   "source_meta": getattr(provider, "last_universe_meta", {})})
    if not universe:
        raise ValueError("Empty source universe; scan is invalid")
    index = history_cached(provider, "sh000300", as_of)
    pre = sorted((s for s in universe if preliminary(s)), key=lambda s: s["symbol"])
    report(f"股票池 {len(universe)} 只；初筛 {len(pre)} 只，读取日线…")
    candidates, results, errors = [], [], []
    reasons = Counter()
    def inspect(stock):
        symbol = stock["symbol"]
        try:
            bars = history_cached(provider, symbol, as_of)
            setup = analyze_setup(stock, bars, index, as_of)
            item = {"symbol": symbol, "name": stock.get("name", symbol), "setup": setup,
                    "last_bar_date": bars[-1]["date"] if bars else None}
            return item, None
        except Exception as exc:
            return None, {"symbol": symbol, "error": str(exc)}

    # Shared Provider enforces one minimum request gap across all workers.
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [pool.submit(inspect, stock) for stock in pre]
        for number, job in enumerate(as_completed(pending), 1):
            item, error = job.result()
            if error:
                errors.append(error)
            else:
                results.append(item)
                setup = item["setup"]
                for reason in setup.get("reasons", []):
                    reasons[reason] += 1
                if setup.get("eligible"):
                    candidates.append(item)
            if number % 20 == 0 or number == len(pre):
                report(f"已检查 {number}/{len(pre)}；量价候选 {len(candidates)}；数据失败 {len(errors)}")
    results.sort(key=lambda item: item["symbol"])
    candidates.sort(key=lambda x: x["setup"].get("score", 0), reverse=True)
    result = {"version": "research-v1", "as_of": as_of, "started_at": started.isoformat(),
              "finished_at": now_cst().isoformat(), "universe_count": len(universe),
              "preliminary_count": len(pre), "analyzed_count": len(results),
              "data_errors": errors, "complete": not errors,
              "rejection_counts": dict(reasons), "index_last_date": index[-1]["date"],
              "candidates": candidates, "results": results,
              "note": "量价候选必须完成当日公告/财务风险复核；不等于买入建议。未验证收益。"}
    write_json(DATA / "scan.json", result)
    write_json(DATA / "scans" / (as_of + ".json"), result)
    report(f"扫描完成：{len(candidates)} 个待复核候选。")
    return result


def review_valid(symbol, as_of):
    try:
        reviews = read_json(DATA / "risk_reviews.json", {"reviews": {}})
        review = reviews.get("reviews", {}).get(symbol, {})
        if not isinstance(review, dict):
            raise ValueError("review must be an object")
    except (OSError, json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        return False, {"status": "pending", "error": "复核文件无效：" + str(exc)}
    required = ("financials", "audit", "regulatory", "pledge", "unlock", "shareholder_sales")
    checks = review.get("checks", {})
    if not isinstance(checks, dict):
        return False, {"status": "pending", "error": "复核字段格式无效"}
    good = (review.get("as_of") == as_of and review.get("status") == "approved"
            and bool(review.get("sources")) and all(checks.get(k) is True for k in required))
    return bool(good), review


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="沪深主板日线研究筛选（无交易）")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    if args.summary:
        saved = read_json(DATA / "scan.json", {})
        print(json.dumps({k: v for k, v in saved.items() if k != "results"}, ensure_ascii=True, indent=2))
    else:
        run_scan()
