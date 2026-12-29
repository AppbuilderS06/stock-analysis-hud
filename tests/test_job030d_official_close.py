"""Exercise the official prior close through yfinance's real chart parsing."""

import re

import pandas as pd
import pytest
import yfinance as yf

import data
from conftest import rendered
from test_job030_fixes import (
    FakeHttpResponse,
    _good_chart_json,
    _good_quote_summary_json,
    _good_v7_quote_json,
    real_yf_net,  # noqa: F401 - pytest fixture
)


@pytest.fixture
def close_quotes(monkeypatch, real_yf_net):
    tz = "America/New_York"
    # FastInfo filters its one-year chart against the real clock.
    today = pd.offsets.BDay().rollback(pd.Timestamp.now(tz).normalize())
    monkeypatch.setattr(data, "_now_utc", lambda: (today + pd.Timedelta(hours=12)).tz_convert("UTC"))
    quote_time = int(today.replace(hour=11).timestamp())

    def configure(symbol, *, official_missing=False):
        def handler(url, *, body, params):
            params = params or {}
            if url.endswith(f"/chart/{symbol}"):
                interval = params.get("interval", "1d")
                period = params.get("range", "1d")
                if interval == "1h":
                    if params.get("includePrePost"):
                        closes, hours = [101.0, 99.0], [17, 11]
                    else:
                        closes, hours = [99.0], [11]
                elif official_missing and period == "1y":
                    # FastInfo falls back to hourly regular data with only one daily row.
                    closes, hours = [None], [16]
                else:
                    closes, hours = [98.0 if official_missing else 100.0, None], [16, 16]

                chart = _good_chart_json(symbol, base_price=99.25, n=2)
                result = chart["chart"]["result"][0]
                meta = result["meta"]
                close_time = int(today.replace(hour=16).timestamp())
                offset = close_time - meta["regularMarketTime"]
                for session in meta["currentTradingPeriod"].values():
                    session["start"] += offset
                    session["end"] += offset
                meta.update(dataGranularity=interval, range=period, regularMarketTime=quote_time)
                meta.pop("previousClose")
                if symbol != "SPY" and period == "2y":
                    # The stock path reaches FastInfo only when info and daily metadata lack a price.
                    meta.pop("regularMarketPrice")

                days = pd.bdate_range(end=today, periods=len(closes))
                result["timestamp"] = [int(day.replace(hour=hour).timestamp()) for day, hour in zip(days, hours)]
                indicators = result["indicators"]
                bar = indicators["quote"][0]
                for key, values in bar.items():
                    bar[key] = values[-len(closes):]
                bar["close"] = closes
                indicators["adjclose"][0]["adjclose"] = closes
                return FakeHttpResponse(200, url, chart)

            if url.endswith(f"/quoteSummary/{symbol}"):
                response = _good_quote_summary_json(symbol, market_state="REGULAR")
                quote = response["quoteSummary"]["result"][0]["price"]
            elif "/v7/finance/quote" in url and params.get("symbols") == symbol:
                response = _good_v7_quote_json(symbol, market_state="REGULAR")
                quote = response["quoteResponse"]["result"][0]
            else:
                return None
            quote.pop("regularMarketPrice")
            quote.pop("regularMarketPreviousClose")
            quote["regularMarketTime"] = quote_time
            return FakeHttpResponse(200, url, response)

        real_yf_net["handler"] = handler

    return configure


def test_spy_tile_uses_official_close(screen, close_quotes):
    close_quotes("SPY")
    fi = yf.Ticker("SPY").fast_info
    assert fi.regular_market_previous_close == 100.0
    assert fi.previous_close == 101.0

    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    spy_tile = re.search(r"<div><b>SPY</b>(.*?)</div>", page).group(1)
    assert "99.00" in spy_tile
    assert "-1.00%" in spy_tile


def test_stock_price_uses_official_close(screen, close_quotes):
    close_quotes("AEM")
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    headline = next(line for line in page.splitlines() if "<h1>" in line)
    assert "99.00" in headline
    assert "-1.00%" in headline


def test_spy_tile_uses_prior_row_when_official_close_is_missing(screen, close_quotes):
    close_quotes("SPY", official_missing=True)
    fi = yf.Ticker("SPY").fast_info
    assert fi.regular_market_previous_close is None
    assert fi.previous_close == 101.0

    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    spy_tile = re.search(r"<div><b>SPY</b>(.*?)</div>", page).group(1)
    assert "99.00" in spy_tile
    assert "+1.02%" in spy_tile
