"""Local paper-research monitor. Never connects to a brokerage or places orders."""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import queue
import threading
import traceback
import sys
import hashlib
import webbrowser
import tkinter as tk
from tkinter import ttk, messagebox

from market_data import Provider
from strategy import entry_signal, exit_signal
from paper import Ledger
from scan import BASE, DATA, history_cached, now_cst, read_json, review_valid, run_scan, write_json
from diagnostics import market_summary, monitored_symbols, observation_pool, screening_summary

POLL_SECONDS = 30


def trading_time(now):
    minute = now.hour * 60 + now.minute
    return now.weekday() < 5 and (570 <= minute < 690 or 780 <= minute < 900)


def fresh(quote, now):
    try:
        stamp = datetime.fromisoformat(quote["timestamp"])
        return stamp.tzinfo is not None and stamp.date() == now.date() and -5 <= (now - stamp).total_seconds() <= 60
    except (KeyError, ValueError, TypeError):
        return False


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("A股低频研究 · 10万元模拟盘")
        self.root.geometry("1130x740")
        self.root.minsize(980, 620)
        self.events = queue.Queue()
        self.ledger = Ledger(DATA / "paper_account.json", initial_cash=100000)
        self.quotes = {}
        self.active = True
        self.polling = False
        self.scanning = False
        self.closed = threading.Event()
        self.alerted = read_json(DATA / "alert_keys.json", [])
        self.scan = read_json(DATA / "scan.json", {})
        self.last_scan_attempt = self.scan.get("as_of")
        self.close_recorded_date = None
        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh_rows()
        self.log("研究版已打开。模拟表现尚未验证，所有交易需点击确认记录。")
        self.root.after(300, self.process_events)
        self.root.after(600, self.tick)

    def build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#f5f7fa")
        style.configure("TLabel", background="#f5f7fa", font=("Microsoft YaHei UI", 10))
        style.configure("Heading.TLabel", font=("Microsoft YaHei UI", 20, "bold"), foreground="#13263d")
        style.configure("Stat.TLabel", font=("Microsoft YaHei UI", 15, "bold"), foreground="#173e66")
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(12, 7))
        style.configure("Treeview", rowheight=30, font=("Microsoft YaHei UI", 10))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))
        body = ttk.Frame(self.root, padding=22)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="A股低频研究", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(body, text="沪深主板 · 模拟资金 · 本地研究工具", foreground="#51687f").pack(anchor="w", pady=(3, 5))
        ttk.Label(body, text="仅供模拟研究｜30秒轮询，实际提醒取决于数据与网络延迟", foreground="#9c5e00").pack(anchor="w")
        stats = ttk.Frame(body)
        stats.pack(fill="x", pady=(16, 12))
        self.stats = tk.StringVar(value="模拟净值 ¥100,000.00    现金 ¥100,000.00    回撤 0.00%")
        ttk.Label(stats, textvariable=self.stats, style="Stat.TLabel").pack(side="left")
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(0, 10))
        self.toggle_button = ttk.Button(actions, text="暂停监控", command=self.toggle)
        self.toggle_button.pack(side="left")
        ttk.Button(actions, text="重新筛选", command=self.start_scan).pack(side="left", padx=6)
        ttk.Button(actions, text="测试弹窗", command=lambda: self.popup("弹窗测试", "这是一条测试通知。\n没有股票信号，也没有模拟成交。", test=True)).pack(side="left")
        ttk.Button(actions, text="导出模拟报告", command=self.export_report).pack(side="left", padx=6)
        ttk.Button(actions, text="使用与规则说明", command=lambda: webbrowser.open((BASE / "README.html").as_uri())).pack(side="right")
        self.status = tk.StringVar(value="准备检查数据…")
        ttk.Label(body, textvariable=self.status, wraplength=1050).pack(anchor="w", pady=(0, 10))
        self.screening_status = tk.StringVar()
        self.market_status = tk.StringVar()
        ttk.Label(body, textvariable=self.screening_status, wraplength=1050).pack(anchor="w", pady=(0, 5))
        ttk.Label(body, textvariable=self.market_status, wraplength=1050, foreground="#9c5e00").pack(anchor="w", pady=(0, 10))
        book = ttk.Notebook(body)
        book.pack(fill="both", expand=True)
        candidate_tab, observation_tab, position_tab, logs_tab = (ttk.Frame(book, padding=10) for _ in range(4))
        book.add(candidate_tab, text="候选与提示")
        book.add(observation_tab, text="观察池 · 尚不可以买入")
        book.add(position_tab, text="模拟持仓")
        book.add(logs_tab, text="运行记录")
        self.candidate_tree = self.tree(candidate_tab, ("symbol", "name", "entry", "stop", "price", "review"), ("代码", "名称", "触发参考价", "初始风控价", "最新价", "复核状态"))
        candidate_actions = ttk.Frame(candidate_tab)
        candidate_actions.pack(fill="x", pady=(8, 0))
        ttk.Button(candidate_actions, text="查看选中股票公告", command=self.open_filings).pack(side="left")
        ttk.Button(candidate_actions, text="记录选中股票模拟买入", command=self.confirm_buy).pack(side="left", padx=6)
        ttk.Label(candidate_tab, text="未完成当日财务/公告复核的量价候选不会产生买入提示。候选为空时保持现金。", foreground="#566b7d").pack(anchor="w", pady=6)
        ttk.Label(observation_tab, text="下列股票通过个股量价条件，仅被大盘条件拦截；还须另行核查当日财务/公告。这里不会产生买入提示。", wraplength=1020, foreground="#9c5e00").pack(anchor="w", pady=(0, 8))
        self.observation_tree = self.tree(observation_tab, ("symbol", "name", "close", "price", "timestamp", "state"), ("代码", "名称", "日线收盘价", "最近报价", "行情源时间", "拦截原因"))
        self.observation_tree.column("timestamp", width=205)
        self.observation_tree.column("state", width=215)
        ttk.Button(observation_tab, text="更新观察行情", command=self.refresh_quotes).pack(anchor="w", pady=8)
        ttk.Label(observation_tab, text="盘中每30秒更新候选、观察池、持仓及沪深300。休市报价会标注；日线收盘价不是实时价。", wraplength=1020).pack(anchor="w")
        if not self.scan.get("candidates"):
            book.select(observation_tab)
        self.position_tree = self.tree(position_tab, ("symbol", "name", "shares", "cost", "stop", "price"), ("代码", "名称", "股数", "模拟买入价", "当前风控价", "最新价"))
        ttk.Button(position_tab, text="按当前盘口记录模拟卖出", command=self.confirm_sell).pack(anchor="w", pady=8)
        ttk.Label(position_tab, text="提示不等于成交；当天买入不可卖出，缺买盘/过期行情不会记录成交。", foreground="#566b7d").pack(anchor="w")
        self.logs = tk.Text(logs_tab, wrap="word", font=("Microsoft YaHei UI", 10), background="#ffffff", relief="flat")
        self.logs.pack(fill="both", expand=True)

    def tree(self, parent, columns, names):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        widget = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=5)
        for col, name in zip(columns, names):
            widget.heading(col, text=name)
            widget.column(col, width=140, anchor="center")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=scrollbar.set)
        widget.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        return widget

    def log(self, text):
        line = f"{now_cst():%m-%d %H:%M:%S}  {text}"
        self.logs.insert("end", line + "\n")
        self.logs.see("end")
        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / "monitor.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def decorate_quotes(self, quotes, now):
        """Attach observed previous session, never infer a holiday as trading."""
        today = now.date().isoformat()
        latest_scan = read_json(DATA / "scan.json", {})
        previous = latest_scan.get("index_last_date") if latest_scan.get("as_of") == today else None
        if previous is None:
            index_bars = read_json(DATA / "history" / today / "sh000300.json", [])
            previous = index_bars[-1]["date"] if index_bars else None
        if previous and previous < today:
            for quote in quotes.values():
                quote["previous_trade_date"] = previous
        return quotes

    def popup(self, title, message, test=False):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.attributes("-topmost", True)
        win.geometry("570x330")
        win.configure(background="#f5f7fa")
        ttk.Label(win, text=title, font=("Microsoft YaHei UI", 16, "bold"), padding=18).pack(anchor="w")
        ttk.Label(win, text=message, wraplength=520, padding=(18, 0), justify="left").pack(anchor="w", fill="x")
        ttk.Button(win, text="知道了", command=win.destroy).pack(side="bottom", pady=18)
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except ImportError:
            self.root.bell()
        if test:
            self.log("本机弹窗测试已触发。")

    def notify_once(self, key, title, message):
        if key in self.alerted:
            return
        self.alerted.append(key)
        self.alerted = self.alerted[-1000:]
        write_json(DATA / "alert_keys.json", self.alerted)
        self.log(title + " | " + message.replace("\n", " | "))
        self.popup(title, message)

    def refresh_rows(self):
        self.screening_status.set(screening_summary(self.scan))
        self.market_status.set(market_summary(self.scan))
        self.candidate_tree.delete(*self.candidate_tree.get_children())
        today = now_cst().date().isoformat()
        for item in self.scan.get("candidates", []):
            symbol, setup = item["symbol"], item["setup"]
            okay, review = review_valid(symbol, today)
            state = "已复核" if okay else "待当日复核"
            if review.get("status") == "blocked":
                state = "风险排除"
            quote = self.quotes.get(symbol, {})
            self.candidate_tree.insert("", "end", iid=symbol, values=(symbol, item["name"], setup.get("entry_price"), setup.get("stop_price"), quote.get("price", "—"), state))
        self.observation_tree.delete(*self.observation_tree.get_children())
        for item in observation_pool(self.scan):
            symbol = item["symbol"]
            quote = self.quotes.get(symbol, {})
            stamp = str(quote.get("timestamp", "尚未取价")).replace("T", " ").replace("+08:00", "")
            price = str(quote.get("price", "—"))
            if quote and not fresh(quote, now_cst()):
                price += "（过期/休市）"
            self.observation_tree.insert("", "end", iid=symbol, values=(symbol, item["name"], item["setup"].get("metrics", {}).get("close", "—"), price, stamp, "大盘趋势未通过"))
        self.position_tree.delete(*self.position_tree.get_children())
        for symbol, pos in self.ledger.state["positions"].items():
            self.position_tree.insert("", "end", iid=symbol, values=(symbol, pos["name"], pos["shares"], pos["entry_price"], pos["stop_price"], self.quotes.get(symbol, {}).get("price", "—")))
        summary = self.ledger.summary(self.quotes, now_cst())
        suffix = "（估值待更新）" if summary.get("valuation_stale") else ""
        drawdown = summary.get("drawdown")
        dd_text = f"{drawdown:.2%}" if drawdown is not None else "待有效估值"
        self.stats.set(f"模拟净值 ¥{summary['equity']:,.2f}    现金 ¥{summary['cash']:,.2f}    回撤 {dd_text} {suffix}")

    def toggle(self):
        self.active = not self.active
        self.toggle_button.configure(text="暂停监控" if self.active else "恢复监控")
        self.status.set("监控已暂停" if not self.active else "监控已恢复，等待下次检查")

    def start_scan(self):
        if self.scanning:
            return
        self.scanning = True
        self.last_scan_attempt = now_cst().date().isoformat()
        self.status.set("正在筛选…")
        def work():
            try:
                result = run_scan(lambda msg: self.events.put(("scan_progress", msg)))
                self.events.put(("scan_done", result))
            except Exception as exc:
                self.events.put(("scan_error", str(exc)))
        threading.Thread(target=work, daemon=True).start()

    def tick(self):
        if self.closed.is_set():
            return
        now = now_cst()
        if self.active:
            today = now.date().isoformat()
            close_check = now.weekday() < 5 and (now.hour * 60 + now.minute >= 905) and self.close_recorded_date != today
            if now.weekday() < 5 and now.hour >= 8 and self.last_scan_attempt != today:
                self.start_scan()
            if (trading_time(now) or close_check) and not self.polling:
                self.refresh_quotes(mode="close" if close_check else "monitor")
            elif not trading_time(now) and not self.scanning:
                self.status.set(f"{now:%H:%M:%S} 非连续交易时段，等待开盘；最近筛选 {self.scan.get('as_of', '尚未完成')}。")
        self.root.after(POLL_SECONDS * 1000, self.tick)

    def refresh_quotes(self, mode="display"):
        """Manual display refresh never evaluates signals or records ledger marks."""
        if self.polling:
            return
        self.polling = True
        self.status.set("正在读取公开行情…")
        today = now_cst().date().isoformat()
        def work():
            try:
                latest = read_json(DATA / "scan.json", {})
                symbols = monitored_symbols(latest, self.ledger.state["positions"])
                quotes = self.decorate_quotes(Provider().quotes(symbols), now_cst())
                kind = {"close": "closing_quotes", "monitor": "quotes"}.get(mode, "display_quotes")
                self.events.put((kind, (latest, quotes)))
                if mode != "display":
                    for owned in list(self.ledger.state["positions"]):
                        try:
                            history_cached(Provider(), owned, today)
                        except Exception as exc:
                            self.events.put(("history_error", f"{owned}: {exc}"))
            except Exception as exc:
                self.events.put(("quote_error", str(exc)))
        threading.Thread(target=work, daemon=True).start()

    def process_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "scan_progress":
                    self.status.set(data)
                    self.log(data)
                elif kind == "scan_done":
                    self.scanning = False
                    self.scan = data
                    self.status.set(f"已检查 {data['analyzed_count']} 只；量价候选 {len(data['candidates'])}；数据失败 {len(data['data_errors'])}。")
                    self.log(self.status.get())
                    self.refresh_rows()
                elif kind == "scan_error":
                    self.scanning = False
                    self.log("筛选失败：" + data)
                    self.status.set("筛选失败，未生成新候选：" + data[:150])
                elif kind == "quote_error":
                    self.polling = False
                    self.status.set("行情连接失败，停止生成交易信号；30秒后重试。")
                    self.notify_once("feederror:" + now_cst().date().isoformat(), "行情连接异常", data[:350] + "\n当前不会记录模拟成交。")
                elif kind == "history_error":
                    self.log("持仓日线更新失败（现价止损仍独立检查）：" + data)
                elif kind == "quotes":
                    self.polling = False
                    self.scan, self.quotes = data
                    self.evaluate()
                    self.refresh_rows()
                elif kind == "display_quotes":
                    self.polling = False
                    self.scan, self.quotes = data
                    self.refresh_rows()
                    self.status.set(f"{now_cst():%H:%M:%S} 已读取 {len(self.quotes)} 个行情，仅更新显示；请核对行情源时间。")
                elif kind == "closing_quotes":
                    self.polling = False
                    self.scan, self.quotes = data
                    result = self.ledger.record_close(self.quotes, now_cst())
                    if not result.get("valuation_stale"):
                        self.close_recorded_date = now_cst().date().isoformat()
                        self.log("已保存当日收盘估值；该报价仅用于记账。")
                    self.refresh_rows()
        except queue.Empty:
            pass
        except Exception as exc:
            self.polling = False
            self.log("处理异常：" + str(exc))
            (DATA / "last_error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        if not self.closed.is_set():
            self.root.after(300, self.process_events)

    def evaluate(self):
        now = now_cst()
        today = now.date().isoformat()
        stale = [symbol for symbol, quote in self.quotes.items() if not fresh(quote, now)]
        if stale:
            self.status.set(f"{now:%H:%M:%S} 行情过期或时间不符：{', '.join(stale[:4])}。不使用这些报价生成信号。")
        else:
            self.status.set(f"{now:%H:%M:%S} 已检查 {len(self.quotes)} 个行情；30秒后再次检查。")
        self.ledger.mark(self.quotes, now)
        summary = self.ledger.summary(self.quotes, now)
        risk = summary.get("risk_action", "NORMAL")
        if summary.get("needs_reduction"):
            dd = summary.get("drawdown")
            dd_text = f"{dd:.2%}" if dd is not None else "待有效估值（账户已冻结）"
            self.notify_once(f"reduce:{today}:{risk}", "模拟账户减仓提示", f"当前回撤 {dd_text}；请将总持仓控制在净值的50%以内。\n建议减少持仓市值约 ¥{summary.get('reduction_value') or 0:,.0f}。\n仍需满足T+1及可见买盘条件，不能保证按风控价成交。")
        pending = summary.get("corporate_action_pending", [])
        if pending:
            self.notify_once(f"corporate:{today}", "模拟账本需要核对", "持仓缺少可靠收盘基准，或前收盘价格发生调整：" + ", ".join(pending) + "\n请核对除权除息、股数及现金；暂停可信估值和新增模拟交易。")
        for symbol, pos in list(self.ledger.state["positions"].items()):
            if symbol in pending:
                continue
            quote = self.quotes.get(symbol)
            if not quote or not fresh(quote, now):
                continue
            bars = read_json(DATA / "history" / today / (symbol + ".json"), [])
            if not bars:
                # Never block price-based stops just because the new daily cache is absent.
                previous = sorted((DATA / "history").glob("*/" + symbol + ".json"))
                bars = read_json(previous[-1], []) if previous else []
            signal = exit_signal(pos, quote, bars, now)
            stop = signal.get("stop_price", pos["stop_price"])
            if stop > pos["stop_price"]:
                self.ledger.update_stop(symbol, stop)
            account_exit = risk in ("EXIT_ALL", "FROZEN")
            _, risk_review = review_valid(symbol, today)
            fundamental_exit = risk_review.get("as_of") == today and risk_review.get("status") == "blocked"
            if signal.get("triggered") or account_exit or fundamental_exit:
                reason = '账户回撤触发退出/冻结' if account_exit else ("当日公告/财务复核触发风险排除：" + str(risk_review.get("notes", "请检查复核来源")) if fundamental_exit else signal.get("reason"))
                text = f"{symbol} {pos['name']}，模拟持仓 {pos['shares']} 股\n行情 {quote['timestamp']}，参考价 {quote['price']}\n原因：{reason}\n"
                text += "当前存在成交限制，请检查T+1/跌停/买盘。" if signal.get("blocked") else "请查看当前盘口。点击持仓页记录模拟卖出。"
                self.notify_once(f"sell:{today}:{symbol}:{risk}", "模拟卖出 / 风险提示", text)
        if self.scan.get("as_of") != today or summary.get("valuation_stale") or risk in ("HALT_BUYS", "EXIT_ALL", "FROZEN"):
            return
        index_quote = self.quotes.get("sh000300")
        if not index_quote or not fresh(index_quote, now):
            return
        # No new entries during a broad intraday selloff.
        if index_quote["price"] / index_quote["prev_close"] - 1 <= -0.015:
            return
        for item in self.scan.get("candidates", []):
            symbol = item["symbol"]
            if symbol in self.ledger.state["positions"] or not review_valid(symbol, today)[0]:
                continue
            quote = self.quotes.get(symbol)
            if not quote:
                continue
            signal = entry_signal(item["setup"], quote, now)
            if not signal.get("triggered"):
                continue
            quantity = self.ledger.suggest_size(quote["ask"], item["setup"]["stop_price"], summary["equity"])
            quantity = min(quantity, int((quote.get("ask_volume") or 0) // 100) * 100)
            if quantity <= 0:
                continue
            self.notify_once(f"buy:{today}:{symbol}", "模拟买入候选触发", f"{symbol} {item['name']}\n行情 {quote['timestamp']}，参考价 {quote['price']}\n建议模拟股数 {quantity}；风控参考价 {item['setup']['stop_price']}\n量价突破且通过当日风险复核。\n这是待验证策略提示；请在候选页确认后记录模拟成交。")

    def get_selected(self, tree):
        selection = tree.selection()
        if not selection:
            raise ValueError("请先选中一只股票。")
        return selection[0]

    def open_filings(self):
        try:
            symbol = self.get_selected(self.candidate_tree)
            webbrowser.open("https://data.eastmoney.com/notices/stock/" + symbol[2:] + ".html")
        except Exception as exc:
            messagebox.showerror("无法打开", str(exc))

    def confirm_buy(self):
        try:
            symbol = self.get_selected(self.candidate_tree)
            now = now_cst()
            if self.scan.get("as_of") != now.date().isoformat() or not review_valid(symbol, now.date().isoformat())[0]:
                raise ValueError("缺少今日有效筛选或公告/财务复核，不能模拟买入。")
            item = next(x for x in self.scan["candidates"] if x["symbol"] == symbol)
            symbols = sorted(set(list(self.ledger.state["positions"]) + [symbol, "sh000300"]))
            latest = self.decorate_quotes(Provider().quotes(symbols), now_cst())
            self.quotes.update(latest)
            now = now_cst()
            index = latest.get("sh000300", {})
            if not fresh(index, now) or index["price"] / index["prev_close"] - 1 <= -0.015:
                raise ValueError("基准行情无效或大盘盘中跌幅触发禁买条件。")
            quote = latest[symbol]
            signal = entry_signal(item["setup"], quote, now)
            if not signal.get("triggered"):
                raise ValueError("买入条件已经不满足：" + str(signal.get("reason")))
            self.ledger.mark(latest, now)
            summary = self.ledger.summary(latest, now)
            qty = self.ledger.suggest_size(quote["ask"], item["setup"]["stop_price"], summary["equity"])
            qty = min(qty, int((quote.get("ask_volume") or 0) // 100) * 100)
            if qty <= 0:
                raise ValueError("当前现金、仓位、周频次或可见卖盘不足以新增100股。")
            if not messagebox.askyesno("确认记录模拟买入", f"{symbol} {item['name']}，{qty} 股。\n按新鲜卖一价和滑点、费用记录模拟成交。\n确认仅影响本地模拟账本。"):
                return
            # Re-fetch after the human delay. Signals and accounting are revalidated.
            self.quotes.update(self.decorate_quotes(Provider().quotes(symbols), now_cst()))
            now = now_cst()
            quote = self.quotes[symbol]
            if not review_valid(symbol, now.date().isoformat())[0]:
                raise ValueError("确认期间当日风险复核失效。")
            index = self.quotes.get("sh000300", {})
            if not fresh(index, now) or index["price"] / index["prev_close"] - 1 <= -0.015:
                raise ValueError("确认期间基准行情无效或触发大盘禁买条件。")
            if not entry_signal(item["setup"], quote, now).get("triggered"):
                raise ValueError("确认期间行情变化，触发条件已失效。")
            self.ledger.mark(self.quotes, now)
            trade = self.ledger.buy(symbol, item["name"], qty, quote["price"], item["setup"]["stop_price"], quote, now)
            self.log("已记录模拟买入：" + json.dumps(trade, ensure_ascii=False))
            self.refresh_rows()
        except Exception as exc:
            messagebox.showerror("未记录模拟买入", str(exc))

    def confirm_sell(self):
        try:
            symbol = self.get_selected(self.position_tree)
            if not messagebox.askyesno("确认记录模拟卖出", f"按最新买一价、滑点及费用卖出 {symbol} 全部模拟持仓？"):
                return
            quote = self.decorate_quotes(Provider().quotes([symbol]), now_cst())[symbol]
            self.quotes[symbol] = quote
            trade = self.ledger.sell(symbol, quote, now_cst())
            self.log("已记录模拟卖出：" + json.dumps(trade, ensure_ascii=False))
            self.refresh_rows()
        except Exception as exc:
            messagebox.showerror("未记录模拟卖出", str(exc))

    def export_report(self):
        report = self.ledger.report()
        path = BASE / "模拟盘报告.json"
        write_json(path, report)
        self.log("已导出模拟盘报告。")
        messagebox.showinfo("模拟盘报告", "已保存：" + str(path) + "\n模拟数据仅用于检验账本逻辑。")

    def close(self):
        self.closed.set()
        self.root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-popup", action="store_true")
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        identity = hashlib.sha256(str(BASE).lower().encode()).hexdigest()[:20]
        app_mutex = kernel.CreateMutexW(None, False, "Local\\ASharePaper_" + identity)
        if not app_mutex or ctypes.get_last_error() == 183:
            raise SystemExit("本目录已有模拟盘窗口，不能并发修改同一账本。")
    root = tk.Tk()
    app = App(root)
    if args.test_popup:
        root.after(900, lambda: app.popup("弹窗测试", "本机通知显示测试。\n这不是买卖信号。", test=True))
    root.mainloop()
