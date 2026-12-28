"""Read-only screening visibility; observation rows never grant eligibility."""
MARKET_GATE_REASON = "沪深 300 基准趋势条件不满足"


def observation_pool(scan):
    """All individual stock gates passed, but the market gate is still closed."""
    return sorted((row for row in scan.get("results", [])
                   if row.get("setup", {}).get("eligible") is False
                   and row["setup"].get("reasons") == [MARKET_GATE_REASON]),
                  key=lambda row: row["symbol"])


def monitored_symbols(scan, positions):
    return sorted({"sh000300", *positions,
                   *(row["symbol"] for row in scan.get("candidates", [])),
                   *(row["symbol"] for row in observation_pool(scan))})


def screening_summary(scan):
    if not scan:
        return "尚无筛选结果，点击“重新筛选”。"
    return (f"筛选日期 {scan.get('as_of', '未知')}｜主板 {scan.get('universe_count', 0)} 只 → "
            f"初筛 {scan.get('preliminary_count', 0)} 只 → 已分析 {scan.get('analyzed_count', 0)} 只｜"
            f"量价候选 {len(scan.get('candidates', []))} 只｜"
            f"仅被大盘条件拦截 {len(observation_pool(scan))} 只｜"
            f"数据失败 {len(scan.get('data_errors', []))} 只")


def market_summary(scan):
    for row in scan.get("results", []):
        metrics = row.get("setup", {}).get("metrics", {})
        values = [metrics.get(key) for key in ("benchmark_close", "benchmark_ma20", "benchmark_ma60")]
        if all(isinstance(v, (float, int)) for v in values):
            close, ma20, ma60 = values
            state = "通过" if close > ma20 > ma60 else "未通过，暂停新增买入"
            return (f"大盘条件：{state}。日线截至 {scan.get('index_last_date', '未知')}；"
                    f"沪深300 {close:.2f}，20日均线 {ma20:.2f}，60日均线 {ma60:.2f}。"
                    "要求：收盘价 > 20日均线 > 60日均线。")
    return "大盘条件：尚无完整日线，不能判断。"
