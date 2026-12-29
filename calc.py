"""Calculations on daily sessions in the listing's local calendar."""

from datetime import date, datetime, timezone
import math
import re
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

FUND_TYPES = frozenset({"ETF", "MUTUALFUND", "INDEX", "FUND", "ETN", "ETP"})


def ticker(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9.=\^-]{1,15}", value):
        return value.upper()
    return None


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def label(value):
    if isinstance(value, str) and value.strip().lower() not in ("", "unknown", "none", "n/a", "nan"):
        return value.strip()
    return None


def is_fund(info):
    qtype = str((info or {}).get("quoteType") or "").strip().upper()
    return qtype in FUND_TYPES


def currency(symbol, reported):
    if label(reported):
        return reported
    suffix = symbol.rpartition(".")[2] if "." in symbol else ""
    return {"TO": "CAD", "V": "CAD", "CN": "CAD", "AX": "AUD", "HK": "HKD",
            "KS": "KRW", "KQ": "KRW", "PA": "EUR", "DE": "EUR", "AS": "EUR", "": "USD"}.get(suffix)


def prices(raw):
    """Keep local session dates, including across daylight saving changes."""
    if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
        return pd.DataFrame(columns=["High", "Low", "Close"])
    frame = raw.reindex(columns=["High", "Low", "Close"]).apply(pd.to_numeric, errors="coerce")
    frame.index = pd.to_datetime(frame.index.astype(str).str[:10], errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna(subset=["Close"])
    return frame[frame.index.notna() & ~frame.index.duplicated(keep="last")].sort_index()


def trailing_empty_day(raw):
    """Return the local session date if `raw`'s last row exists with an empty/NaN Close, else None."""
    if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty or "Close" not in raw.columns:
        return None
    last_close = number(raw["Close"].iloc[-1])
    if last_close is not None:
        return None
    return day_of(raw.index[-1])


def quote_day(epoch_seconds, tz_name=None):
    """Convert a Unix epoch timestamp to the listing exchange's local date."""
    ts = number(epoch_seconds)
    if ts is None or ts <= 0:
        return None
    try:
        tz = ZoneInfo(str(tz_name)) if label(tz_name) else ZoneInfo("America/New_York")
    except Exception:
        tz = ZoneInfo("America/New_York")
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).date()
    except (OverflowError, OSError, ValueError):
        return None


def merge_quote_bar(raw, quote, *, now_utc=None):
    """Clean `raw` daily bars and, when the trailing row had an empty Close or is behind the
    live quote's exchange-local date, build that session's OHLC row from `quote`."""
    clean = prices(raw)
    if not isinstance(quote, dict):
        return clean
    px = number(quote.get("price"))
    if px is None or px <= 0:
        return clean
    tz_name = quote.get("tz") or "America/New_York"
    empty_day = trailing_empty_day(raw)
    q_day = quote_day(quote.get("time"), tz_name)
    if q_day is None and empty_day is not None:
        try:
            tz = ZoneInfo(str(tz_name))
        except Exception:
            tz = ZoneInfo("America/New_York")
        ref_now = now_utc or datetime.now(timezone.utc)
        if empty_day == ref_now.astimezone(tz).date():
            q_day = empty_day
    if q_day is None:
        return clean
    should_add = (
        (empty_day is not None and q_day == empty_day)
        or clean.empty
        or q_day > clean.index[-1].date()
    )
    if not should_add:
        return clean
    hi_vals = [v for v in (number(quote.get("high")), number(quote.get("open")), px) if v is not None and v > 0]
    lo_vals = [v for v in (number(quote.get("low")), number(quote.get("open")), px) if v is not None and v > 0]
    clean = clean.copy()
    clean.loc[pd.Timestamp(q_day)] = {"High": max(hi_vals), "Low": min(lo_vals), "Close": px}
    return clean[~clean.index.duplicated(keep="last")].sort_index()


def day_previous(frame, quote):
    """Return the prior close for day change: when `quote` belongs to the latest session shown in
    `frame`, use the quote's own previous close so gaps never distort day change."""
    q = quote if isinstance(quote, dict) else {}
    q_prev = number(q.get("prev_close"))
    if frame is not None and not frame.empty:
        last_day = frame.index[-1].date()
        q_day = quote_day(q.get("time"), q.get("tz"))
        if q_prev is not None and q_prev > 0 and (q_day == last_day or q.get("merged")):
            return q_prev
        if len(frame) > 1:
            return number(frame.Close.iloc[-2])
    return q_prev


def _stmt_series(df, names):
    """Return a date-sorted (newest-first) numeric Series for the first matching row label in `df`."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return pd.Series(dtype=float)
    lookup = {str(idx).strip().lower(): idx for idx in df.index}
    for name in names:
        key = lookup.get(name.lower())
        if key is not None:
            row = pd.to_numeric(df.loc[key], errors="coerce").dropna()
            if not row.empty:
                dates = pd.to_datetime(row.index.astype(str).str[:10], errors="coerce")
                row = pd.Series(row.values, index=dates).dropna()
                row = row[row.index.notna()].sort_index(ascending=False)
                if not row.empty:
                    return row
    return pd.Series(dtype=float)


def _yoy_growth(series):
    """Latest quarter vs the matching quarter ~1 year earlier (300-430 days back, else 4th prior column)."""
    if len(series) < 2:
        return None
    latest_dt, latest_val = series.index[0], number(series.iloc[0])
    if latest_val is None:
        return None
    prior_val = None
    for dt, val in zip(series.index[1:], series.iloc[1:]):
        diff = (latest_dt - dt).days
        if 300 <= diff <= 430:
            prior_val = number(val)
            break
    if prior_val is None and len(series) >= 5:
        prior_val = number(series.iloc[4])
    if prior_val is None or prior_val <= 0:
        return None
    return (latest_val - prior_val) / abs(prior_val)


def is_equity_negative(bs):
    """Return True iff the latest quarterly balance sheet reports owners' equity <= 0."""
    eq = _stmt_series(bs, ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"))
    if eq.empty:
        return False
    eq_val = number(eq.iloc[0])
    return eq_val is not None and eq_val <= 0


def confirm_zero_metric(key, inc):
    """Return True iff `quarterly_income_stmt` confirms an exact 0.0 growth/margin from Yahoo `info`."""
    if inc is None or not isinstance(inc, pd.DataFrame) or inc.empty:
        return False
    rev = _stmt_series(inc, ("Total Revenue", "Operating Revenue"))
    if key == "revenueGrowth":
        g = _yoy_growth(rev)
        return g is not None and abs(g) < 0.005
    ni = _stmt_series(inc, ("Net Income", "Net Income Common Stockholders",
                            "Net Income From Continuing Operation Net Minority Interest",
                            "Net Income Continuous Operations"))
    if key == "earningsGrowth":
        g = _yoy_growth(ni)
        return g is not None and abs(g) < 0.005
    if rev.empty:
        return False
    n_q = min(4, len(rev))
    rev_sum = number(rev.iloc[:n_q].sum())
    if rev_sum is None or rev_sum <= 0:
        return False
    if key == "grossMargins":
        gp = _stmt_series(inc, ("Gross Profit",))
        if len(gp) < n_q:
            return False
        v = number(gp.iloc[:n_q].sum())
        return v is not None and abs(v / rev_sum) < 0.005
    if key == "operatingMargins":
        op = _stmt_series(inc, ("Operating Income", "Total Operating Income As Reported", "EBIT"))
        if len(op) < n_q:
            return False
        v = number(op.iloc[:n_q].sum())
        return v is not None and abs(v / rev_sum) < 0.005
    if key == "profitMargins":
        if len(ni) < n_q:
            return False
        v = number(ni.iloc[:n_q].sum())
        return v is not None and abs(v / rev_sum) < 0.005
    return False


def indicators(frame):
    """Warm the averages with data preceding the visible chart."""
    close = frame.Close
    high, low, prev = frame.High, frame.Low, close.shift()
    ranges = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1)
    tr = ranges.max(axis=1).where(high >= low)
    # Wilder's first value is the mean of 14 ranges. Restart after a gap.
    seed = tr.rolling(14).mean()
    atr = seed.copy()
    for i in range(14, len(tr)):
        if pd.notna(atr.iloc[i - 1]):
            atr.iloc[i] = (13 * atr.iloc[i - 1] + tr.iloc[i]) / 14
    return frame.assign(MA50=close.rolling(50).mean(), MA200=close.rolling(200).mean(),
                        ATR=atr)


def trend(row):
    price, fast, slow = row.Close, row.MA50, row.MA200
    if pd.isna(fast):
        return "Trend not available · fewer than 50 days."
    if pd.isna(slow):
        side = "above" if price > fast else "below" if price < fast else "at"
        return f"Early trend · price {side} the 50-day average."
    if price > fast > slow:
        return "Uptrend · price above the 50-day average, which is above the 200-day."
    if price < fast < slow:
        return "Downtrend · price below the 50-day average, which is below the 200-day."
    return "Mixed trend · price and both averages are out of order or tied."


def swing_levels(frame, atr):
    """Strict five-session pivots. Retain the nearest traded price in each group."""
    window = frame.tail(252)
    if len(window) < 11 or number(atr) is None or atr < 0:
        return [], []
    close = window.Close.iloc[-1]
    points = []
    for series, extreme in ((window.High, max), (window.Low, min)):
        for i in range(5, len(window) - 5):
            values = series.iloc[i - 5:i + 6].to_list()
            price = values[5]
            if (price != close and all(map(math.isfinite, values))
                    and price == extreme(values) and values.count(price) == 1):
                points.append((price, window.index[i].date()))

    groups = []
    for price, dt in sorted(points, key=lambda p: abs(p[0] - close)):
        for level, dates in groups:
            if abs(price - level) <= atr / 2:
                dates.append(dt)
                break
        else:
            groups.append((price, [dt]))
    below = [(p, sorted(d)) for p, d in groups if p < close]
    above = [(p, sorted(d)) for p, d in groups if p > close]
    return below[:3], above[:3]


def volatility(close, days):
    """Annualized sample deviation of daily log returns."""
    sample = close.tail(days + 1)
    if len(sample) == days + 1 and (sample > 0).all():
        return number(np.log(sample).diff().std() * math.sqrt(252))
    return None


def change(latest, previous):
    a, b = number(latest), number(previous)
    if a is None or b is None:
        return None, None
    return a - b, (a - b) / abs(b) if b else None


def strength(stock, spy, sector):
    """Use shared end points so holidays cannot add a session to just one side."""
    series = {key: s for key, s in zip(("stock", "spy", "sector"), (stock, spy, sector))
              if not s.empty}
    if not series:
        return None, []
    frame = pd.DataFrame(series).dropna().sort_index()
    if frame.empty:
        return None, []
    end = frame.index[-1]
    starts = {"1 week": end - pd.Timedelta(days=7), "1 month": end - pd.DateOffset(months=1),
              "Quarter to date": end.to_period("Q").start_time - pd.Timedelta(days=1),
              "Year to date": end.to_period("Y").start_time - pd.Timedelta(days=1),
              "1 year": end - pd.DateOffset(years=1)}
    rows = []
    for period, start in starts.items():
        prior = frame.loc[:start]
        values = {}
        if not prior.empty and (start - prior.index[-1]).days <= 7:
            for key in frame:
                values[key] = change(frame[key].iloc[-1], prior[key].iloc[-1])[1]
        rows.append((period, values))
    return end.date(), rows


def earnings(frame, today):
    """Accept either quarter ends or release dates from the source."""
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    results = {}
    for dt_idx, row in frame.iterrows():
        day = day_of(row.get("period", dt_idx))
        actual = number(row.get("epsActual", row.get("Reported EPS")))
        estimate = number(row.get("epsEstimate", row.get("EPS Estimate")))
        if day is None or day > today or actual is None:
            continue
        outcome = None
        if estimate is not None:
            outcome = "Beat" if actual > estimate else "Miss" if actual < estimate else "Met"
        results[day] = (actual, estimate, outcome)
    return [(day, *results[day]) for day in sorted(results, reverse=True)[:4]]


def day_of(value):
    dt = pd.to_datetime(str(value)[:10], errors="coerce")
    return None if pd.isna(dt) else dt.date()


def insider_trades(frame):
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    trades = []
    for row in frame.to_dict("records"):
        description = f"{row.get('Text', '')} {row.get('Transaction', '')}".lower()
        if re.search(r"grant|award|gift|exercise|repurchase|withhold", description):
            continue
        if re.search(r"\b(sale|sell|sold)\b|disposition in the public market", description):
            side = "Sale"
        elif re.search(r"\bpurchase\b|acquisition in the public market", description):
            side = "Purchase"
        else:
            continue
        day = day_of(row.get("Start Date", row.get("Date")))
        shares = number(row.get("Shares"))
        trades.append((day, side, label(row.get("Insider")), abs(shares) if shares else None))
    return sorted(trades, key=lambda t: str(t[0] or ""), reverse=True)
