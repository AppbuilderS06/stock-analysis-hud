"""Yahoo Finance data with optional Financial Modeling Prep fallback."""

import os
import re
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st
import yfinance as yf

import calc

ET = ZoneInfo("America/New_York")
FUNDS = {
    "technology": "XLK", "information technology": "XLK", "financial services": "XLF",
    "financials": "XLF", "healthcare": "XLV", "health care": "XLV", "energy": "XLE",
    "consumer cyclical": "XLY", "consumer discretionary": "XLY", "industrials": "XLI",
    "consumer defensive": "XLP", "consumer staples": "XLP", "real estate": "XLRE",
    "utilities": "XLU", "basic materials": "XLB", "materials": "XLB",
    "communication services": "XLC",
}


def read(fetch, default):
    """Isolate provider exceptions and unexpected response types at each request."""
    try:
        result = fetch()
        if isinstance(result, type(default)):
            return result
    except Exception:
        pass
    return default


def fmp(endpoint, symbol):
    key = os.getenv("FMP_API_KEY")
    if not key:
        return []

    def records():
        response = requests.get(f"https://financialmodelingprep.com/stable/{endpoint}",
                                params={"symbol": symbol, "apikey": key}, timeout=6)
        response.raise_for_status()
        body = response.json()
        return [row for row in body if isinstance(row, dict)] if isinstance(body, list) else []

    return read(records, [])


def history(stock):
    return read(lambda: calc.prices(stock.history(period="2y", interval="1d", auto_adjust=False)),
                calc.prices(pd.DataFrame()))


@st.cache_data(ttl=3600, show_spinner=False)
def fund(symbol):
    return history(read(lambda: yf.Ticker(symbol), object())).Close


def headlines(items):
    links = []
    for item in items:
        if not isinstance(item, dict):
            continue
        content = item.get("content") or item
        if not isinstance(content, dict):
            continue
        title = calc.label(content.get("title"))
        canonical = content.get("canonicalUrl")
        url = content.get("link") or content.get("url")
        if isinstance(canonical, dict):
            url = canonical.get("url") or url
        if not title or re.search(r"\b(buy|avoid|invest)\w*", title, re.I):
            continue
        if not isinstance(url, str) or any(c.isspace() for c in url):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ("http", "https") and parsed.hostname:
                links.append((title, url))
        except ValueError:
            continue
    return links[:5]


def results(stock, symbol, today):
    calendar = read(lambda: stock.calendar, {})
    dates = calendar.get("Earnings Date", [])
    if not isinstance(dates, (list, tuple)):
        dates = [dates]
    upcoming = [day for d in dates if (day := calc.day_of(d)) and day >= today]
    past = calc.earnings(read(lambda: stock.earnings_history, pd.DataFrame()), today)
    basis = "Quarter ends"
    if not upcoming or len(past) < 4:
        schedule = read(lambda: stock.earnings_dates, pd.DataFrame())
        if not upcoming:
            upcoming = [day for d in schedule.index if (day := calc.day_of(d)) and day > today]
        reports = calc.earnings(schedule, today)
        if len(reports) > len(past):
            past, basis = reports, "Report dates"
    source = "Yahoo Finance"
    if not upcoming or len(past) < 4:
        backup = pd.DataFrame(fmp("earnings", symbol)).rename(columns={"date": "period",
                                                                      "epsEstimated": "epsEstimate"})
        reports = calc.earnings(backup, today)
        if len(reports) > len(past):
            past, basis, source = reports, "Report dates", "Yahoo Finance / FMP" if upcoming else "FMP"
        if not upcoming:
            upcoming = [day for d in backup.get("period", []) if (day := calc.day_of(d)) and day > today]
            if upcoming:
                source = "Yahoo Finance / FMP"
    return past, min(upcoming, default=None), basis, source


def targets(stock, symbol, info):
    prices = [calc.number(info.get(f"target{key}Price")) for key in ("Low", "Mean", "High")]
    source = "Yahoo Finance"
    if None in prices:
        more = read(lambda: stock.analyst_price_targets, {})
        prices = [p or calc.number(more.get(k)) for p, k in zip(prices, ("low", "mean", "high"))]
    if None in prices:
        rows = fmp("price-target-consensus", symbol)
        if rows:
            source += " / FMP"
            keys = ("targetLow", "targetConsensus", "targetHigh")
            prices = [p or calc.number(rows[0].get(k)) for p, k in zip(prices, keys)]
    return [p if p and p > 0 else None for p in prices], source


@st.cache_data(ttl=3600, show_spinner=False)
def snapshot(symbol):
    """Stamp the cached result once, even when the screen reruns."""
    symbol = {"BRK.B": "BRK-B", "BRK.A": "BRK-A"}.get(symbol, symbol)
    stock = read(lambda: yf.Ticker(symbol), object())
    frame = history(stock)
    info = read(lambda: stock.info, {}).copy()
    quote_source = "Yahoo Finance"
    if not calc.label(info.get("sector")) or frame.empty:
        rows = fmp("profile", symbol)
        if rows:
            quote_source += " / FMP"
            for dest, key in (("longName", "companyName"), ("sector", "sector"),
                              ("currency", "currency"), ("regularMarketPrice", "price")):
                if not info.get(dest):
                    info[dest] = rows[0].get(key)
    sector = FUNDS.get(str(info.get("sector")).lower())
    news = headlines(read(lambda: stock.news, []))
    news_source = "Yahoo Finance"
    if not news:
        news = headlines(fmp("news/stock", symbol))
        if news:
            news_source = "FMP"
    trades = calc.insider_trades(read(lambda: stock.insider_transactions, pd.DataFrame()))
    reports = results(stock, symbol, datetime.now(ET).date())
    estimates = targets(stock, symbol, info)
    return dict(frame=frame, info=info, currency=calc.currency(symbol, info.get("currency")),
                quote_source=quote_source, sector=sector, news=news, news_source=news_source,
                trades=trades, reports=reports, estimates=estimates,
                updated=datetime.now(ET).strftime("%Y-%m-%d %H:%M ET"))
