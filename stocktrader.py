#!/usr/bin/env python3
"""
STOCKTRADER CLI v3 — standalone terminal stock analysis tool
Designed to be shelled out to by coding agents (Claude Code, OpenCode, etc.)
via `python stocktrader.py <command> <args>`.

Commands:
  analyze    TICKER [--period 1y] [--hours 72] [--json]
  news       TICKER [--hours 48] [--json]
  compare    T1 T2 T3 ... [--json]
  watchlist  T1,T2,T3 [--corr] [--json]
  market     [--json]
  backtest   TICKER [--period 2y] [--json]      Was the technical score ever predictive for THIS stock?
  position   TICKER --account 10000 [--risk 0.01] [--json]   Position size from account risk %
  watch      TICKER [--interval 300] [--threshold 10]        Poll and alert on outlook-score crossings

Config file: ~/.stocktrader.json (optional) — see DEFAULT_CONFIG below for keys.

HONESTY NOTE: the "outlook" score is a transparent, disclosed-weight blend of
technical/fundamental/news signals. It is not a forecast, not backtested to
have real edge market-wide (the `backtest` command tells you, per-ticker,
whether it historically would have helped — often the honest answer is "not
much"). Nothing here is financial advice.
"""

import sys
import os
import json
import argparse
import time
import sqlite3
import warnings
from datetime import datetime, timezone

warnings.filterwarnings('ignore')

try:
    import yfinance as yf
    import pandas as pd
    import numpy as np
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install",
                            "yfinance", "pandas", "numpy", "-q", "--break-system-packages"])
    import yfinance as yf
    import pandas as pd
    import numpy as np

APP_DIR = os.path.join(os.path.expanduser("~"), ".stocktrader")
DB_PATH = os.path.join(APP_DIR, "cache.db")
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".stocktrader.json")

DEFAULT_CONFIG = {
    "default_period": "1y",
    "price_cache_ttl_minutes": 15,
    "info_cache_ttl_minutes": 60,
    "news_cache_ttl_minutes": 10,
    "news_lookback_hours": 72,
    "default_watchlist": [],
    "account_size": None,
    "risk_per_trade": 0.01,
    "outlook_weights": {"technical": 0.45, "fundamental": 0.30, "news": 0.25},
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"WARNING: could not read {CONFIG_PATH} ({e}); using defaults", file=sys.stderr)
    return cfg


CFG = load_config()


# ═══════════════════════════════════════════════════════
#  SQLITE CACHE — replaces flat JSON files, keeps price history across runs
# ═══════════════════════════════════════════════════════

def log_track_record(ticker, price, outlook_score, outlook_label, tech_score, fund_score, news_score):
    """Log today's outlook alongside price so we can check LATER whether it
    meant anything. This is the only honest way to know if the tool has any
    real value for how *you* use it — not theoretical backtesting."""
    conn = _db()
    today = datetime.now().strftime('%Y-%m-%d')
    conn.execute(
        "INSERT OR REPLACE INTO track_record "
        "(ticker, log_date, price, outlook_score, outlook_label, tech_score, fund_score, news_score, created_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (ticker, today, price, outlook_score, outlook_label, tech_score, fund_score, news_score, time.time()))
    conn.commit()
    conn.close()


def get_track_record(ticker):
    conn = _db()
    rows = conn.execute(
        "SELECT log_date, price, outlook_score, outlook_label FROM track_record "
        "WHERE ticker=? ORDER BY log_date", (ticker,)).fetchall()
    conn.close()
    return rows


def _normal_cdf(x):
    """Standard normal CDF via math.erf — avoids a scipy dependency."""
    import math
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def significance_test(returns):
    """One-sample test of whether the mean forward return differs from 0.
    Uses a normal approximation (z-test), not an exact Student's t-distribution
    — fine for n>=30, a rough guide for smaller n. Reports p-value and an
    honest plain-language read, not just a stars-and-asterisks stat."""
    import math
    arr = np.array(returns)
    n = len(arr)
    if n < 5:
        return {'n': n, 'note': 'Too few signals for any statistical read.'}
    mean, std = float(arr.mean()), float(arr.std(ddof=1))
    if std == 0:
        return {'n': n, 'note': 'No variance in returns; cannot test.'}
    z = mean / (std / math.sqrt(n))
    p_value = 2 * (1 - _normal_cdf(abs(z)))
    if n < 30:
        confidence_note = f"n={n} is small — treat this p-value as a rough guide, not a rigorous result."
    else:
        confidence_note = f"n={n} is large enough for the normal approximation to be reasonably trustworthy."
    return {
        'n': n, 'mean_return_pct': round(mean, 3), 'std_dev_pct': round(std, 3),
        'z_score': round(z, 2), 'p_value': round(p_value, 4),
        'significant_at_5pct': bool(p_value < 0.05),
        'note': confidence_note,
    }



def _db():
    os.makedirs(APP_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, ts REAL NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS ohlcv (
        ticker TEXT, period TEXT, date TEXT, open REAL, high REAL, low REAL,
        close REAL, volume INTEGER, fetched_ts REAL,
        PRIMARY KEY (ticker, period, date))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS track_record (
        ticker TEXT, log_date TEXT, price REAL, outlook_score INTEGER,
        outlook_label TEXT, tech_score INTEGER, fund_score INTEGER, news_score INTEGER,
        created_ts REAL, PRIMARY KEY (ticker, log_date))""")
    return conn


def cache_get(key, ttl_minutes):
    conn = _db()
    row = conn.execute("SELECT value, ts FROM kv WHERE key=?", (key,)).fetchone()
    conn.close()
    if not row:
        return None
    value, ts = row
    if time.time() - ts > ttl_minutes * 60:
        return None
    try:
        return json.loads(value)
    except Exception:
        return None


def cache_set(key, data):
    conn = _db()
    conn.execute("INSERT OR REPLACE INTO kv (key, value, ts) VALUES (?, ?, ?)", (key, json.dumps(data), time.time()))
    conn.commit()
    conn.close()


def price_history_cached(ticker, period, ttl_minutes):
    conn = _db()
    row = conn.execute("SELECT MAX(fetched_ts) FROM ohlcv WHERE ticker=? AND period=?", (ticker, period)).fetchone()
    fresh = row and row[0] and (time.time() - row[0] <= ttl_minutes * 60)
    if fresh:
        cur = conn.execute(
            "SELECT date, open, high, low, close, volume FROM ohlcv WHERE ticker=? AND period=? ORDER BY date",
            (ticker, period))
        rows = cur.fetchall()
        conn.close()
        if rows:
            df = pd.DataFrame(rows, columns=['Date', 'Open', 'High', 'Low', 'Close', 'Volume'])
            df['Date'] = pd.to_datetime(df['Date'])
            df.set_index('Date', inplace=True)
            return df

    hist = yf.Ticker(ticker).history(period=period)
    if not hist.empty:
        now = time.time()
        conn.executemany(
            "INSERT OR REPLACE INTO ohlcv (ticker, period, date, open, high, low, close, volume, fetched_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [(ticker, period, str(idx.date()), float(row.Open), float(row.High), float(row.Low),
              float(row.Close), int(row.Volume), now) for idx, row in hist.iterrows()])
        conn.commit()
    conn.close()
    return hist


# ═══════════════════════════════════════════════════════
#  TECHNICAL ANALYSIS
# ═══════════════════════════════════════════════════════

class TechnicalEngine:
    def __init__(self, df):
        self.df = df.copy()
        self.c, self.h, self.l, self.v = df['Close'], df['High'], df['Low'], df['Volume']

    def sma(self, n): return self.c.rolling(n).mean()
    def ema(self, n): return self.c.ewm(span=n, adjust=False).mean()

    def rsi(self, n=14):
        d = self.c.diff()
        g = d.where(d > 0, 0).rolling(n).mean()
        l = (-d.where(d < 0, 0)).rolling(n).mean()
        rs = g / l.replace(0, np.nan)
        return (100 - 100 / (1 + rs)).fillna(100)

    def macd(self, f=12, s=26, sig=9):
        ml = self.ema(f) - self.ema(s)
        sl = ml.ewm(span=sig, adjust=False).mean()
        return ml, sl, ml - sl

    def bollinger(self, n=20, k=2):
        m = self.sma(n); std = self.c.rolling(n).std()
        return m + k * std, m, m - k * std

    def atr(self, n=14):
        tr = pd.concat([self.h - self.l, (self.h - self.c.shift()).abs(),
                         (self.l - self.c.shift()).abs()], axis=1).max(axis=1)
        return tr.rolling(n).mean()

    def score_at(self, i):
        """Same bull/bear scoring logic evaluated as of index i (for backtesting)."""
        if i < 200:
            return None
        rsi_v = float(self.rsi().iloc[i])
        ml, sl, _ = self.macd()
        macd_bull = float(ml.iloc[i]) > float(sl.iloc[i])
        e50 = float(self.ema(50).iloc[i])
        e200 = float(self.ema(200).iloc[i])
        sc, mx = 0, 0
        mx += 15; sc += 15 if rsi_v < 30 else 10 if rsi_v < 40 else 0 if rsi_v > 70 else 5 if rsi_v > 60 else 7
        mx += 20; sc += 20 if macd_bull else 0
        mx += 20; sc += 20 if e50 > e200 else 0
        return round(sc / mx * 100)

    def analyze(self):
        price = float(self.c.iloc[-1])
        r = {'price': round(price, 2), 'indicators': {}, 'score': 0, 'trend': ''}
        sc, mx = 0, 0

        def score(name, val, cond, weight=10):
            nonlocal sc, mx
            mx += weight
            r['indicators'][name] = val
            sc += {'bull': weight, 'bear': 0, 'neutral': weight // 2,
                   'weak_bull': int(weight * 0.7), 'weak_bear': int(weight * 0.3)}[cond]

        rsi_v = float(self.rsi().iloc[-1])
        score('RSI(14)', round(rsi_v, 1),
              'bull' if rsi_v < 30 else 'weak_bull' if rsi_v < 40 else
              'bear' if rsi_v > 70 else 'weak_bear' if rsi_v > 60 else 'neutral', 15)

        ml, sl, hist = self.macd()
        mv, sv = float(ml.iloc[-1]), float(sl.iloc[-1])
        score('MACD', round(mv, 3), 'bull' if mv > sv else 'bear' if mv < sv else 'neutral', 20)

        ub, mb, lb = self.bollinger()
        ubv, lbv, mbv = float(ub.iloc[-1]), float(lb.iloc[-1]), float(mb.iloc[-1])
        cond = 'bull' if price <= lbv else 'bear' if price >= ubv else 'weak_bull' if price > mbv else 'weak_bear'
        score('Bollinger_Upper', round(ubv, 2), cond, 15)
        r['indicators']['Bollinger_Lower'] = round(lbv, 2)

        if len(self.c) >= 200:
            e50, e200 = float(self.ema(50).iloc[-1]), float(self.ema(200).iloc[-1])
            score('EMA_50', round(e50, 2), 'bull' if e50 > e200 else 'bear', 20)
            r['indicators']['EMA_200'] = round(e200, 2)
        else:
            score('EMA_50/200', 'insufficient history', 'neutral', 20)

        atr_val = float(self.atr().iloc[-1])
        r['indicators']['ATR'] = round(atr_val, 2)
        r['stop_loss'] = round(price - atr_val * 2, 2)
        r['tp1'] = round(price + atr_val * 2, 2)
        r['tp2'] = round(price + atr_val * 3, 2)

        pct = (sc / mx * 100) if mx else 50
        r['score'] = round(pct)
        r['trend'] = 'BULLISH' if pct >= 65 else 'BEARISH' if pct <= 35 else 'NEUTRAL'
        return r


# ═══════════════════════════════════════════════════════
#  FUNDAMENTALS (+ rough sector-relative context)
# ═══════════════════════════════════════════════════════

# Static, illustrative long-run average trailing P/E by GICS sector — good
# enough for an at-a-glance "expensive vs cheap for its sector" read, not
# precise enough to cite as fact (not live-fetched).
SECTOR_AVG_PE = {
    "Technology": 28, "Healthcare": 22, "Financial Services": 14,
    "Consumer Cyclical": 20, "Consumer Defensive": 20, "Energy": 11,
    "Industrials": 20, "Utilities": 18, "Real Estate": 35,
    "Basic Materials": 15, "Communication Services": 19,
}


class FundamentalEngine:
    def __init__(self, ticker):
        cached = cache_get(f"info_{ticker}", CFG["info_cache_ttl_minutes"])
        if cached is not None:
            self.info = cached
        else:
            self.info = yf.Ticker(ticker).info
            cache_set(f"info_{ticker}", self.info)

    def analyze(self):
        r = {'metrics': {}, 'score': 50, 'assessment': 'FAIR VALUE'}
        sc, mx = 0, 0
        pe = self.info.get('trailingPE')
        sector = self.info.get('sector')
        if pe:
            r['metrics']['P/E'] = round(pe, 2); mx += 10
            sc += 10 if pe < 15 else 7 if pe < 25 else 4 if pe < 35 else 1
            if sector in SECTOR_AVG_PE:
                bench = SECTOR_AVG_PE[sector]
                r['metrics']['Sector Avg P/E (approx)'] = bench
                r['metrics']['P/E vs Sector'] = f"{'below' if pe < bench else 'above'} average by {abs(pe - bench):.1f}"
        rg = self.info.get('revenueGrowth')
        if rg:
            r['metrics']['Revenue Growth'] = f"{rg*100:.1f}%"; mx += 10
            sc += 10 if rg > 0.2 else 7 if rg > 0.1 else 4 if rg > 0 else 1
        de = self.info.get('debtToEquity')
        if de:
            de_val = de / 100 if de > 100 else de
            r['metrics']['Debt/Equity'] = round(de_val, 2); mx += 10
            sc += 10 if de_val < 0.5 else 7 if de_val < 1 else 4 if de_val < 2 else 1
        roe = self.info.get('returnOnEquity')
        if roe:
            r['metrics']['ROE'] = f"{roe*100:.1f}%"; mx += 10
            sc += 10 if roe > 0.2 else 6 if roe > 0.1 else 2
        r['metrics']['Analyst Consensus'] = self.info.get('recommendationKey', 'N/A').upper()
        target = self.info.get('targetMeanPrice')
        if target:
            r['metrics']['Analyst Target'] = round(target, 2)
        pct = (sc / mx * 100) if mx else 50
        r['score'] = round(pct)
        r['assessment'] = 'UNDERVALUED' if pct >= 70 else 'FAIR VALUE' if pct >= 50 else 'OVERVALUED'
        return r


# ═══════════════════════════════════════════════════════
#  EARNINGS CALENDAR AWARENESS
# ═══════════════════════════════════════════════════════

def earnings_flag(ticker):
    """Warn if an earnings date falls within the next 7 days — technical/news
    signals are less reliable right around earnings surprises."""
    try:
        cal = yf.Ticker(ticker).calendar
        date = None
        if isinstance(cal, dict) and cal.get('Earnings Date'):
            date = cal['Earnings Date'][0]
        elif hasattr(cal, 'loc') and 'Earnings Date' in getattr(cal, 'index', []):
            date = cal.loc['Earnings Date'][0]
        if date is None:
            return None
        days_out = (pd.Timestamp(date) - pd.Timestamp.now()).days
        if 0 <= days_out <= 7:
            return f"Earnings in {days_out} day(s) — technical/news signals are less reliable around earnings."
        return None
    except Exception:
        return None


# ═══════════════════════════════════════════════════════
#  NEWS — recency-weighted sentiment with basic negation handling
# ═══════════════════════════════════════════════════════

POS_WORDS = ['surge', 'gain', 'rise', 'beat', 'strong', 'buy', 'bull', 'record',
             'growth', 'profit', 'upgrade', 'outperform', 'rally', 'soar', 'breakout']
NEG_WORDS = ['drop', 'fall', 'miss', 'weak', 'sell', 'bear', 'crash', 'loss',
             'decline', 'downgrade', 'underperform', 'plunge', 'crisis', 'recession', 'lawsuit']
NEGATORS = ["not", "no", "n't", "never", "without", "fails to", "unable to"]


def polarity_of(text):
    """Small negation-aware keyword scorer (not NLP-grade). A real upgrade
    path is a FinBERT model — intentionally not bundled here to keep this
    script dependency-light and runnable anywhere without a GPU/big download."""
    words = text.lower().split()
    score = 0
    for i, w in enumerate(words):
        window = " ".join(words[max(0, i - 3):i])
        negated = any(neg in window for neg in NEGATORS)
        if any(pw in w for pw in POS_WORDS):
            score += -1 if negated else 1
        if any(nw in w for nw in NEG_WORDS):
            score += 1 if negated else -1
    return max(-1, min(1, score))


class NewsEngine:
    def __init__(self, ticker):
        self.ticker = ticker
        self.stock = yf.Ticker(ticker)

    def analyze(self, max_age_hours=72):
        r = {'items': [], 'sentiment': 'NEUTRAL', 'weighted_score': 0.0, 'vix': None,
             'fear_greed': 'N/A', 'volatility_regime': 'NORMAL'}
        try:
            vix_cached = cache_get("vix", 15)
            if vix_cached is None:
                vix_hist = yf.Ticker('^VIX').history(period='1d')
                vix_cached = round(float(vix_hist['Close'].iloc[-1]), 2) if not vix_hist.empty else None
                cache_set("vix", vix_cached)
            r['vix'] = vix_cached
            if r['vix'] is not None:
                v = r['vix']
                r['fear_greed'] = ('EXTREME GREED' if v < 12 else 'GREED' if v < 18 else
                                    'NEUTRAL' if v < 22 else 'FEAR' if v < 30 else 'EXTREME FEAR')
                r['volatility_regime'] = 'HIGH' if v >= 25 else 'ELEVATED' if v >= 20 else 'NORMAL'
        except Exception:
            pass

        cache_key = f"news_{self.ticker}"
        news = cache_get(cache_key, CFG["news_cache_ttl_minutes"])
        if news is None:
            try:
                news = self.stock.news or []
            except Exception:
                news = []
            cache_set(cache_key, news)

        now = datetime.now(timezone.utc).timestamp()
        weighted_sum, weight_total = 0.0, 0.0
        for n in news[:25]:
            ts = n.get('providerPublishTime', 0)
            age_h = (now - ts) / 3600 if ts else 999
            if age_h > max_age_hours:
                continue
            title = n.get('title', '')
            polarity = polarity_of(title)
            recency_weight = 0.5 ** (age_h / 18)
            weighted_sum += polarity * recency_weight
            weight_total += recency_weight
            r['items'].append({'title': title, 'publisher': n.get('publisher', ''),
                                'age_hours': round(age_h, 1),
                                'sentiment': 'POSITIVE' if polarity > 0 else 'NEGATIVE' if polarity < 0 else 'NEUTRAL'})

        r['weighted_score'] = round(weighted_sum / weight_total, 3) if weight_total else 0.0
        r['sentiment'] = ('POSITIVE' if r['weighted_score'] > 0.15 else
                           'NEGATIVE' if r['weighted_score'] < -0.15 else 'NEUTRAL')
        r['score'] = round((r['weighted_score'] + 1) * 50)
        return r


# ═══════════════════════════════════════════════════════
#  BACKTEST — did this ticker's technical score historically lead anywhere?
# ═══════════════════════════════════════════════════════

def backtest_ticker(ticker, period='2y', horizon_days=10):
    hist = price_history_cached(ticker, period, CFG["price_cache_ttl_minutes"])
    if hist.empty or len(hist) < 220:
        return {'error': f"Not enough history to backtest '{ticker}' (need 220+ days, have {len(hist)})."}

    eng = TechnicalEngine(hist)
    closes = hist['Close'].values
    bull_returns, bear_returns = [], []

    for i in range(200, len(hist) - horizon_days):
        s = eng.score_at(i)
        if s is None:
            continue
        fwd_ret = (closes[i + horizon_days] / closes[i] - 1) * 100
        if s >= 65:
            bull_returns.append(fwd_ret)
        elif s <= 35:
            bear_returns.append(fwd_ret)

    def summarize(returns):
        if not returns:
            return None
        arr = np.array(returns)
        return {'n_signals': len(arr), 'avg_forward_return_pct': round(float(arr.mean()), 2),
                'win_rate_pct': round(float((arr > 0).mean() * 100), 1)}

    bull_stats = summarize(bull_returns)
    bear_stats = summarize(bear_returns)
    bull_significance = significance_test(bull_returns) if len(bull_returns) >= 5 else None
    verdict = "Not enough signals of either type to draw a conclusion."
    if bull_stats and bull_stats['n_signals'] >= 10:
        edge = bull_stats['avg_forward_return_pct']
        sig_note = ""
        if bull_significance and 'p_value' in bull_significance:
            if bull_significance['significant_at_5pct']:
                sig_note = (f" Statistically, this edge is unlikely to be pure chance "
                            f"(p={bull_significance['p_value']}), though {bull_significance['note'].lower()}")
            else:
                sig_note = (f" However, it is NOT statistically distinguishable from random noise "
                            f"(p={bull_significance['p_value']}) — treat this edge with real skepticism.")
        verdict = (f"When technical score was BULLISH historically, {ticker} moved "
                   f"{edge:+.2f}% on average over the next {horizon_days} days "
                   f"(win rate {bull_stats['win_rate_pct']}%, n={bull_stats['n_signals']})."
                   + sig_note)
    return {'ticker': ticker, 'horizon_days': horizon_days,
            'bullish_signal_stats': bull_stats, 'bearish_signal_stats': bear_stats,
            'bullish_significance': bull_significance, 'verdict': verdict}


# ═══════════════════════════════════════════════════════
#  POSITION SIZING
# ═══════════════════════════════════════════════════════

def position_size(price, stop_loss, account_size, risk_per_trade):
    """Fixed-fractional sizing: risk a fixed % of account on the distance
    between entry and stop-loss. Kelly sizing is intentionally NOT offered —
    it needs a reliable edge/win-rate estimate this tool can't honestly
    guarantee, and a mis-estimated Kelly fraction oversizes positions badly."""
    risk_per_share = abs(price - stop_loss)
    if risk_per_share <= 0:
        return {'error': 'Stop-loss equals entry price; cannot size position.'}
    dollars_at_risk = account_size * risk_per_trade
    shares = int(dollars_at_risk // risk_per_share)
    return {'account_size': account_size, 'risk_per_trade_pct': risk_per_trade * 100,
            'dollars_at_risk': round(dollars_at_risk, 2), 'entry_price': price, 'stop_loss': stop_loss,
            'risk_per_share': round(risk_per_share, 2), 'suggested_shares': shares,
            'position_value': round(shares * price, 2)}


# ═══════════════════════════════════════════════════════
#  CORRELATION MATRIX
# ═══════════════════════════════════════════════════════

def correlation_matrix(tickers, period='6mo'):
    closes = {}
    for t in tickers:
        h = price_history_cached(t, period, CFG["price_cache_ttl_minutes"])
        if not h.empty:
            closes[t] = h['Close'].pct_change().dropna()
    if len(closes) < 2:
        return None
    df = pd.DataFrame(closes).dropna()
    return df.corr().round(2).to_dict()


# ═══════════════════════════════════════════════════════
#  OUTLOOK
# ═══════════════════════════════════════════════════════

def compute_outlook(tech_score, fund_score, news_score, volatility_regime='NORMAL'):
    w = CFG["outlook_weights"]
    composite = round(tech_score * w["technical"] + fund_score * w["fundamental"] + news_score * w["news"])
    if composite >= 70:
        label, note = "LEANS UP", "Multiple signals aligned bullish"
    elif composite >= 55:
        label, note = "SLIGHT LEAN UP", "Mild bullish tilt, not strongly confirmed"
    elif composite > 45:
        label, note = "NEUTRAL / MIXED", "Signals conflicting or flat"
    elif composite > 30:
        label, note = "SLIGHT LEAN DOWN", "Mild bearish tilt, not strongly confirmed"
    else:
        label, note = "LEANS DOWN", "Multiple signals aligned bearish"
    if volatility_regime in ('HIGH', 'ELEVATED'):
        note += f" (confidence dampened: {volatility_regime.lower()} market-wide volatility)"
    return composite, label, note


# ═══════════════════════════════════════════════════════
#  MAIN ANALYSIS
# ═══════════════════════════════════════════════════════

def err(code, message, ticker=None):
    return {'error': {'code': code, 'message': message}, 'ticker': ticker}


def analyze_ticker(ticker, period=None, news_hours=None):
    ticker = ticker.upper()
    period = period or CFG["default_period"]
    news_hours = news_hours or CFG["news_lookback_hours"]

    try:
        hist = price_history_cached(ticker, period, CFG["price_cache_ttl_minutes"])
    except Exception as e:
        return err('FETCH_FAILED', f"Could not fetch data for '{ticker}': {e}", ticker)

    if hist.empty:
        return err('NO_DATA', f"No data for '{ticker}'. Check the symbol.", ticker)
    if len(hist) < 30:
        return err('INSUFFICIENT_HISTORY', f"Only {len(hist)} days of history — try a longer --period.", ticker)

    price = float(hist['Close'].iloc[-1])
    prev = float(hist['Close'].iloc[-2]) if len(hist) > 1 else price
    chg_pct = (price / prev - 1) * 100

    tech = TechnicalEngine(hist).analyze()
    fund = FundamentalEngine(ticker).analyze()
    news = NewsEngine(ticker).analyze(max_age_hours=news_hours)
    earnings_warning = earnings_flag(ticker)
    composite, label, note = compute_outlook(tech['score'], fund['score'], news['score'],
                                              news.get('volatility_regime', 'NORMAL'))
    try:
        log_track_record(ticker, round(price, 2), composite, label, tech['score'], fund['score'], news['score'])
    except Exception:
        pass  # logging is best-effort; never let it break the actual analysis

    return {'ticker': ticker, 'price': round(price, 2), 'change_pct': round(chg_pct, 2),
            'technical': tech, 'fundamental': fund, 'news': news, 'earnings_warning': earnings_warning,
            'outlook_score': composite, 'outlook_label': label, 'outlook_note': note,
            'generated_at': datetime.now(timezone.utc).isoformat()}


def format_report(r):
    if 'error' in r:
        e = r['error']
        return f"ERROR [{e['code']}]: {e['message']}"
    sep = '=' * 62
    t, f, n = r['technical'], r['fundamental'], r['news']
    lines = [sep, f"  STOCKTRADER — {r['ticker']}", sep,
             f"Price: ${r['price']:.2f}   Change: {r['change_pct']:+.2f}%"]
    if r.get('earnings_warning'):
        lines.append(f"WARNING: {r['earnings_warning']}")
    lines += ["", f"TECHNICAL   {t['score']}/100 [{t['trend']}]",
              f"  RSI(14): {t['indicators'].get('RSI(14)')}   MACD: {t['indicators'].get('MACD')}",
              f"  Stop-loss (2x ATR): ${t['stop_loss']}   Target 1: ${t['tp1']}",
              "", f"FUNDAMENTAL {f['score']}/100 [{f['assessment']}]"]
    for k, v in f['metrics'].items():
        lines.append(f"  {k}: {v}")
    lines += ["", f"NEWS  sentiment={n['sentiment']}  VIX={n.get('vix')} "
                  f"({n.get('fear_greed')}, regime={n.get('volatility_regime')})"]
    for item in n['items'][:6]:
        icon = '+' if item['sentiment'] == 'POSITIVE' else '-' if item['sentiment'] == 'NEGATIVE' else '.'
        lines.append(f"  [{icon}] ({item['age_hours']}h ago) {item['title'][:70]}")
    lines += [sep, f"OUTLOOK SCORE: {r['outlook_score']}/100 — {r['outlook_label']}",
              f"  {r['outlook_note']}", sep,
              "Heuristic blend, not a prediction or financial advice.", sep]
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════

def cmd_analyze(args):
    r = analyze_ticker(args.ticker, args.period, args.hours)
    print(json.dumps(r, indent=2) if args.json else format_report(r))


def cmd_news(args):
    n = NewsEngine(args.ticker.upper()).analyze(max_age_hours=args.hours)
    if args.json:
        print(json.dumps(n, indent=2)); return
    print(f"News for {args.ticker.upper()} (last {args.hours}h) — sentiment: {n['sentiment']}")
    for item in n['items']:
        icon = '+' if item['sentiment'] == 'POSITIVE' else '-' if item['sentiment'] == 'NEGATIVE' else '.'
        print(f"  [{icon}] ({item['age_hours']}h ago) {item['title']}  — {item['publisher']}")


def cmd_compare(args):
    rows = [analyze_ticker(t, args.period) for t in args.tickers]
    if args.json:
        print(json.dumps(rows, indent=2)); return
    print(f"{'TICKER':8s} {'PRICE':>10s} {'CHG%':>8s} {'TECH':>6s} {'FUND':>6s} {'NEWS':>6s} {'OUTLOOK':>10s}  LABEL")
    for r in rows:
        if 'error' in r:
            print(f"{(r.get('ticker') or '?'):8s}  ERROR: {r['error']['message']}"); continue
        print(f"{r['ticker']:8s} {r['price']:>10.2f} {r['change_pct']:>7.2f}% "
              f"{r['technical']['score']:>6d} {r['fundamental']['score']:>6d} {r['news']['score']:>6d} "
              f"{r['outlook_score']:>9d}  {r['outlook_label']}")


def cmd_watchlist(args):
    tickers = [t.strip().upper() for t in args.tickers.split(',') if t.strip()]
    rows = [analyze_ticker(t) for t in tickers]
    out = {'results': rows}
    if args.corr:
        out['correlation'] = correlation_matrix(tickers)
    if args.json:
        print(json.dumps(out, indent=2)); return
    for r in rows:
        if 'error' in r:
            print(f"{(r.get('ticker') or '?'):8s} ERROR: {r['error']['message']}")
        else:
            print(f"{r['ticker']:8s} ${r['price']:>9.2f} {r['change_pct']:>+7.2f}%  "
                  f"outlook={r['outlook_score']:>3d} ({r['outlook_label']})")
    if args.corr and out.get('correlation'):
        print("\nCorrelation matrix (daily returns, 6mo):")
        corr = out['correlation']
        for t1 in tickers:
            if t1 not in corr:
                continue
            row_str = "  ".join(f"{corr[t1].get(t2, 0):+.2f}" for t2 in tickers if t2 in corr)
            print(f"  {t1:6s} {row_str}")
        print("  (values near +/-1.0 mean two tickers move almost identically —")
        print("   holding several highly-correlated names isn't real diversification)")


def cmd_market(args):
    idx = {'S&P500': '^GSPC', 'NASDAQ': '^IXIC', 'DOW': '^DJI', 'VIX': '^VIX'}
    out = {}
    for name, sym in idx.items():
        try:
            h = price_history_cached(sym, '5d', CFG["price_cache_ttl_minutes"])
            if len(h) >= 2:
                last, prev = float(h['Close'].iloc[-1]), float(h['Close'].iloc[-2])
                out[name] = {'price': round(last, 2), 'change_pct': round((last / prev - 1) * 100, 2)}
        except Exception:
            out[name] = {'error': 'unavailable'}
    if args.json:
        print(json.dumps(out, indent=2)); return
    print("MARKET SNAPSHOT")
    for name, v in out.items():
        print(f"  {name:8s} unavailable" if 'error' in v else
              f"  {name:8s} {v['price']:>10.2f}  {v['change_pct']:+.2f}%")


def cmd_backtest(args):
    r = backtest_ticker(args.ticker.upper(), args.period)
    if args.json:
        print(json.dumps(r, indent=2)); return
    if 'error' in r:
        print(f"ERROR: {r['error']}"); return
    print(f"{r['ticker']} backtest ({r['horizon_days']}d horizon):")
    print(f"  Bullish-signal stats: {r['bullish_signal_stats']}")
    print(f"  Bearish-signal stats: {r['bearish_signal_stats']}")
    print(f"  {r['verdict']}")


def cmd_position(args):
    r = analyze_ticker(args.ticker)
    if 'error' in r:
        print(json.dumps(r, indent=2) if args.json else f"ERROR: {r['error']['message']}"); return
    account = args.account if args.account is not None else CFG.get("account_size")
    risk = args.risk if args.risk is not None else CFG.get("risk_per_trade", 0.01)
    if not account:
        print("ERROR: pass --account <size> or set account_size in ~/.stocktrader.json"); return
    sizing = position_size(r['price'], r['technical']['stop_loss'], account, risk)
    if args.json:
        print(json.dumps({'analysis': r, 'sizing': sizing}, indent=2)); return
    print(f"{r['ticker']} @ ${r['price']:.2f}  (stop-loss ${r['technical']['stop_loss']})")
    for k, v in sizing.items():
        print(f"  {k}: {v}")


def cmd_track(args):
    ticker = args.ticker.upper()
    rows = get_track_record(ticker)
    if not rows:
        print(f"No logged history for {ticker} yet — run 'analyze {ticker}' on different days to build one up.")
        return

    try:
        current_hist = price_history_cached(ticker, '5d', CFG["price_cache_ttl_minutes"])
        current_price = float(current_hist['Close'].iloc[-1]) if not current_hist.empty else None
    except Exception:
        current_price = None

    results = []
    correct, total = 0, 0
    for log_date, logged_price, score, label in rows:
        days_ago = (datetime.now() - datetime.strptime(log_date, '%Y-%m-%d')).days
        if current_price is None or days_ago < 1:
            continue
        actual_return = (current_price / logged_price - 1) * 100
        predicted_up = score >= 55
        predicted_down = score <= 45
        was_right = None
        if predicted_up:
            was_right = actual_return > 0
        elif predicted_down:
            was_right = actual_return < 0
        if was_right is not None:
            total += 1
            correct += int(was_right)
        results.append({'date': log_date, 'days_ago': days_ago, 'logged_price': logged_price,
                         'outlook_score': score, 'outlook_label': label,
                         'actual_return_pct': round(actual_return, 2),
                         'call_was_directionally_right': was_right})

    hit_rate = round(correct / total * 100, 1) if total else None
    out = {'ticker': ticker, 'current_price': current_price, 'entries': results,
           'directional_hit_rate_pct': hit_rate, 'n_scored': total,
           'note': ("This is YOUR actual track record using this tool on this ticker — "
                    "the only accuracy number that matters more than a generic backtest. "
                    f"{'Too few entries yet for this to mean much.' if total < 10 else ''}")}
    if args.json:
        print(json.dumps(out, indent=2)); return
    print(f"Track record for {ticker} (current price ${current_price}):")
    for e in results:
        mark = '✓' if e['call_was_directionally_right'] else ('✗' if e['call_was_directionally_right'] is False else '-')
        print(f"  [{mark}] {e['date']} ({e['days_ago']}d ago): logged ${e['logged_price']}, "
              f"outlook {e['outlook_score']} ({e['outlook_label']}) -> actual {e['actual_return_pct']:+.2f}%")
    if hit_rate is not None:
        print(f"\nDirectional hit rate: {hit_rate}% over {total} scored calls.")
        if total < 10:
            print("(Too few calls yet for this number to mean much — keep logging.)")
    else:
        print("\nNo calls old enough / directional enough to score yet.")


def cmd_watch(args):
    ticker = args.ticker.upper()
    print(f"Watching {ticker} every {args.interval}s (Ctrl+C to stop)...")
    last_score = None
    try:
        while True:
            r = analyze_ticker(ticker)
            if 'error' in r:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] ERROR: {r['error']['message']}")
            else:
                score = r['outlook_score']
                crossed = last_score is not None and abs(score - last_score) >= args.threshold
                if crossed or last_score is None:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] {ticker} outlook={score} "
                          f"({r['outlook_label']})  price=${r['price']:.2f}"
                          + ("  <-- CROSSED THRESHOLD" if crossed else ""))
                last_score = score
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")


def main():
    p = argparse.ArgumentParser(description="STOCKTRADER — terminal stock analysis tool")
    sub = p.add_subparsers(dest='command', required=True)

    a = sub.add_parser('analyze'); a.add_argument('ticker')
    a.add_argument('--period', default=None); a.add_argument('--hours', type=int, default=None)
    a.add_argument('--json', action='store_true'); a.set_defaults(func=cmd_analyze)

    nws = sub.add_parser('news'); nws.add_argument('ticker')
    nws.add_argument('--hours', type=int, default=48); nws.add_argument('--json', action='store_true')
    nws.set_defaults(func=cmd_news)

    c = sub.add_parser('compare'); c.add_argument('tickers', nargs='+')
    c.add_argument('--period', default=None); c.add_argument('--json', action='store_true')
    c.set_defaults(func=cmd_compare)

    w = sub.add_parser('watchlist'); w.add_argument('tickers')
    w.add_argument('--corr', action='store_true', help='include correlation matrix')
    w.add_argument('--json', action='store_true'); w.set_defaults(func=cmd_watchlist)

    m = sub.add_parser('market'); m.add_argument('--json', action='store_true')
    m.set_defaults(func=cmd_market)

    bt = sub.add_parser('backtest'); bt.add_argument('ticker')
    bt.add_argument('--period', default='2y'); bt.add_argument('--json', action='store_true')
    bt.set_defaults(func=cmd_backtest)

    ps = sub.add_parser('position'); ps.add_argument('ticker')
    ps.add_argument('--account', type=float, default=None)
    ps.add_argument('--risk', type=float, default=None, help='fraction of account, e.g. 0.01 = 1%%')
    ps.add_argument('--json', action='store_true'); ps.set_defaults(func=cmd_position)

    wt = sub.add_parser('watch'); wt.add_argument('ticker')
    wt.add_argument('--interval', type=int, default=300, help='seconds between polls')
    wt.add_argument('--threshold', type=int, default=10, help='outlook-score change that triggers an alert')
    wt.set_defaults(func=cmd_watch)

    tr = sub.add_parser('track', help="review your own logged outlook calls vs what actually happened")
    tr.add_argument('ticker'); tr.add_argument('--json', action='store_true')
    tr.set_defaults(func=cmd_track)

    args = p.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
