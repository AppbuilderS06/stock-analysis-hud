"""Calculations on daily sessions in the listing's local calendar."""

import math
import re

import numpy as np
import pandas as pd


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


def currency(symbol, reported):
    if label(reported):
        return reported
    suffix = symbol.rpartition(".")[2] if "." in symbol else ""
    return {"TO": "CAD", "V": "CAD", "CN": "CAD", "AX": "AUD", "HK": "HKD",
            "PA": "EUR", "DE": "EUR", "AS": "EUR", "": "USD"}.get(suffix)


def prices(raw):
    """Keep local session dates, including across daylight saving changes."""
    frame = raw.reindex(columns=["High", "Low", "Close"]).apply(pd.to_numeric, errors="coerce")
    frame.index = pd.to_datetime(frame.index.astype(str).str[:10], errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna(subset=["Close"])
    return frame[frame.index.notna() & ~frame.index.duplicated(keep="last")].sort_index()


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
    for price, date in sorted(points, key=lambda p: abs(p[0] - close)):
        for level, dates in groups:
            if abs(price - level) <= atr / 2:
                dates.append(date)
                break
        else:
            groups.append((price, [date]))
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
    results = {}
    for date, row in frame.iterrows():
        day = day_of(row.get("period", date))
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
    date = pd.to_datetime(str(value)[:10], errors="coerce")
    return None if pd.isna(date) else date.date()


def insider_trades(frame):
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
