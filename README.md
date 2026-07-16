# stocktrader — terminal stock analysis for AI coding agents

## What's in this zip
- `stocktrader.py` — the actual analysis engine (technical/fundamental/news/
  backtest/track-record/position-sizing). Real data, real math.
- `SKILL.md` — instructions telling Claude Code / OpenCode / similar agents
  how to call the script and talk about its output honestly.
- `stocktrader.example.json` — optional config template.

## Setup (do this once)
```bash
pip install yfinance pandas numpy --break-system-packages
cp stocktrader.example.json ~/.stocktrader.json   # optional, edit as you like
```
Put `stocktrader.py` and `SKILL.md` in the same folder your agent works in
(e.g. your project root, or wherever it looks for skills).

## Quick manual test
```bash
python stocktrader.py market --json
python stocktrader.py analyze AAPL
python stocktrader.py backtest AAPL
python stocktrader.py track AAPL        # meaningful only after you've run
                                         # analyze on AAPL on a few different days
```

## All commands
```
analyze    TICKER [--period 1y] [--hours 72] [--json]
news       TICKER [--hours 48] [--json]
compare    T1 T2 T3 ... [--json]
watchlist  T1,T2,T3 [--corr] [--json]
market     [--json]
backtest   TICKER [--period 2y] [--json]
track      TICKER [--json]
position   TICKER --account 10000 [--risk 0.01] [--json]
watch      TICKER [--interval 300] [--threshold 10]
```

## What this tool actually is (please read before trusting any output)
This blends technical indicators, fundamentals, and recency-weighted news
sentiment into a transparent 0-100 "outlook" score. It is NOT a prediction
engine and does not have a proven edge. Two features exist specifically to
keep you honest about that:

- **`backtest`** tells you, per ticker, whether the technical score has
  historically preceded real price moves for THAT stock — including a
  statistical significance check, so a lucky-looking edge from a handful of
  signals gets flagged as noise rather than dressed up as a pattern.
- **`track`** logs every `analyze` call automatically and lets you check,
  later, whether the outlook score was actually right for a specific
  ticker — the only accuracy number that matters more than a backtest,
  because it's your own real usage.

Data comes from yfinance (free, delayed ~15-20 min, not tick-level live).
Nothing here is financial advice. Position sizing output is informational,
not a directive to trade.

## First real run — what to expect
This was built and syntax/logic-tested against synthetic data (no internet
in the build sandbox), not against live yfinance end-to-end. yfinance's
response format shifts occasionally and is the most likely thing to break
on your first real run. If `analyze` errors out, the error message will
usually tell you what broke — happy to help fix it if you hit one.
