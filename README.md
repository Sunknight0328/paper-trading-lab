# Paper Trading Lab

What should a simulator do when a price is stale, a stock cannot be sold yet, or an overnight corporate action changes the position? This Python project separates market observations, rule checks and simulated fills so each decision can be tested in isolation. All trades stay in a local paper ledger.

## Run an offline example

Use Python 3.11 or later. The demo uses only the standard library. The full test suite also imports Tkinter, which may require a separate OS package on Linux. Tests run without opening a window.

```sh
python demo.py
python -m unittest discover -s tests
```

The demo uses invented quotes and a temporary ledger. It opens a position, rejects a same-day sale, records a close, reloads the ledger and reconciles the next day's sale against cash.

```text
Day 1 | buy 500 @ 10.03 | fees 5.05
Day 1 | same-day sale rejected by the T+1 rule
Day 2 | sell 500 @ 9.88 | fees 7.52
Day 2 | realized P&L -87.57 | closing cash 49912.43
```

## Where to look in the code

| Question | Implementation |
| --- | --- |
| How do different providers encode timestamps, lots and turnover? | [market_data.py](market_data.py) normalizes quote fields and rejects inconsistent responses. |
| Can an incomplete daily bar affect a decision? | [scan.py](scan.py) filters by session date before [strategy.py](strategy.py) evaluates a setup. |
| Can a watchlist entry turn into a simulated purchase? | [diagnostics.py](diagnostics.py) separates observations from candidates. [Integration tests](tests/test_observation.py) exercise the boundary. |
| What happens when cash or holdings change? | [paper.py](paper.py) checks visible depth, adverse slippage, fees, settlement and drawdown. It writes a temporary file before replacing the ledger. |
| What if a prior close cannot be reconciled? | [Ledger tests](tests/test_paper.py) cover blocked fills, stale valuations and explicit corrections with supporting evidence. |

## Optional desktop monitor

`python app.py` opens a Chinese-language Tkinter interface. It can request data from public market websites and stores local files in `data/`. The monitor requires a dated review record for paper entries and asks for confirmation before recording a fill. The [integration fixtures](tests/test_app.py) show the review schema. The repository includes no account history, market snapshots or review records.

The providers may change, delay or restrict access. The offline tests use fixtures and mocks, so they do not verify live availability. Simulated costs and trading rules are assumptions. The project has no brokerage integration and makes no claim about trading performance.

Development and preparation of this standalone example used AI assistance.
