"""Job 030 / 030b (Item 152): tests against the REAL yfinance 1.9.0 library with network-level
failures (HTTP 500, 429, timeout, hanging socket, 404), never fake Ticker failure stubs."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, datetime, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yfinance as yf
import yfinance.data as yd
from curl_cffi.requests.exceptions import HTTPError
from yfinance.exceptions import YFRateLimitError
from yfinance.ticker import Ticker as RealTicker

import app
import calc
import data
from conftest import fixture_stock, rendered


class FakeHttpResponse:
    """Minimal curl_cffi-compatible HTTP response returned from YfData._make_request."""

    def __init__(self, status_code: int, url: str, body: str | dict):
        self.status_code = status_code
        self.url = url
        self.text = json.dumps(body) if isinstance(body, dict) else body
        self.content = self.text.encode("utf-8")
        self.headers = {"content-type": "application/json"}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(f"HTTP Error {self.status_code}: {self.text}", response=self)


def _good_chart_json(symbol: str, base_price: float = 170.0, n: int = 60) -> dict:
    # Build 60 clean weekday timestamps ending 2026-12-28 16:00 ET
    days = pd.bdate_range(end="2026-12-28", periods=n, tz="America/New_York")
    ts = [int(d.replace(hour=16).timestamp()) for d in days]
    closes = [round(base_price + (i - n) * 0.25, 2) for i in range(n)]
    highs = [round(c + 2.0, 2) for c in closes]
    lows = [round(c - 2.0, 2) for c in closes]
    opens = [round(c - 0.5, 2) for c in closes]
    vols = [1_500_000] * n
    return {
        "chart": {
            "result": [{
                "meta": {
                    "currency": "USD",
                    "symbol": symbol,
                    "exchangeName": "NYQ",
                    "instrumentType": "EQUITY",
                    "timezone": "EST",
                    "exchangeTimezoneName": "America/New_York",
                    "regularMarketPrice": closes[-1],
                    "chartPreviousClose": closes[0],
                    "previousClose": closes[-2],
                    "regularMarketTime": ts[-1],
                    "regularMarketDayHigh": highs[-1],
                    "regularMarketDayLow": lows[-1],
                    "regularMarketVolume": vols[-1],
                    "priceHint": 2,
                    "dataGranularity": "1d",
                    "range": "2y",
                    "validRanges": ["1d", "5d", "1mo", "1y", "2y"],
                    "currentTradingPeriod": {
                        "pre": {"timezone": "EST", "start": ts[-1] - 43200, "end": ts[-1] - 23400, "gmtoffset": -18000},
                        "regular": {"timezone": "EST", "start": ts[-1] - 23400, "end": ts[-1], "gmtoffset": -18000},
                        "post": {"timezone": "EST", "start": ts[-1], "end": ts[-1] + 14400, "gmtoffset": -18000},
                    },
                },
                "timestamp": ts,
                "indicators": {
                    "quote": [{"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}],
                    "adjclose": [{"adjclose": closes}],
                },
            }],
            "error": None,
        }
    }


def _good_quote_summary_json(symbol: str, *, market_state: str = "POST") -> dict:
    def f(val, s=None):
        return {"raw": val, "fmt": str(val) if s is None else s}

    return {
        "quoteSummary": {
            "result": [{
                "price": {
                    "symbol": symbol,
                    "longName": f"{symbol} Corp.",
                    "shortName": f"{symbol} Corp.",
                    "quoteType": "EQUITY",
                    "currency": "USD",
                    "exchangeTimezoneName": "America/New_York",
                    "marketState": market_state,
                    "regularMarketPrice": f(169.75),
                    "regularMarketPreviousClose": f(169.50),
                    "regularMarketTime": 1798491600,
                },
                "assetProfile": {"sector": "Basic Materials", "industry": "Gold"},
                "financialData": {
                    "revenueGrowth": f(0.171),
                    "earningsGrowth": f(0.271),
                    "grossMargins": f(0.745),
                    "operatingMargins": f(0.603),
                    "profitMargins": f(0.410),
                    "debtToEquity": f(1.2),
                    "recommendationMean": f(1.73),
                    "numberOfAnalystOpinions": f(14),
                    "targetLowPrice": f(90.0),
                    "targetMeanPrice": f(208.37),
                    "targetHighPrice": f(253.0),
                },
                "calendarEvents": {"earnings": {"earningsDate": [1802304000]}},
                "earningsHistory": {"history": [
                    {"quarter": f(1790726400, "2026-09-30"), "epsActual": f(2.61), "epsEstimate": f(2.56)},
                    {"quarter": f(1782777600, "2026-06-30"), "epsActual": f(3.05), "epsEstimate": f(2.91)},
                    {"quarter": f(1774915200, "2026-03-31"), "epsActual": f(3.40), "epsEstimate": f(3.21)},
                    {"quarter": f(1767139200, "2025-12-31"), "epsActual": f(2.70), "epsEstimate": f(2.65)},
                ]},
                "insiderTransactions": {"transactions": []},
            }],
            "error": None,
        }
    }


def _good_v7_quote_json(symbol: str, *, market_state: str = "POST") -> dict:
    return {
        "quoteResponse": {
            "result": [{
                "symbol": symbol,
                "longName": f"{symbol} Corp.",
                "quoteType": "EQUITY",
                "currency": "USD",
                "exchangeTimezoneName": "America/New_York",
                "marketState": market_state,
                "regularMarketPrice": 169.75,
                "regularMarketPreviousClose": 169.50,
                "regularMarketTime": 1798491600,
            }],
            "error": None,
        }
    }


def _good_timeseries_json(symbol: str, *, equity: float = 100_000_000.0, debt: float = 5_000_000.0) -> dict:
    return {
        "timeseries": {
            "result": [
                {
                    "meta": {"symbol": [symbol], "type": ["quarterlyStockholdersEquity"]},
                    "timestamp": [1790726400],
                    "quarterlyStockholdersEquity": [{"asOfDate": "2026-09-30", "reportedValue": {"raw": equity}}],
                },
                {
                    "meta": {"symbol": [symbol], "type": ["quarterlyTotalDebt"]},
                    "timestamp": [1790726400],
                    "quarterlyTotalDebt": [{"asOfDate": "2026-09-30", "reportedValue": {"raw": debt}}],
                },
            ],
            "error": None,
        }
    }


def _good_news_json(symbol: str) -> dict:
    return {
        "data": {
            "lightyearList": {
                "main": {
                    "edges": [{
                        "node": {
                            "asset": {
                                "id": "1",
                                "title": f"{symbol} quarterly update for investors",
                                "canonicalUrl": {"url": "https://example.org/news/1"},
                            }
                        }
                    }],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }


@pytest.fixture
def real_yf_net(monkeypatch):
    """Run REAL yfinance.Ticker against an interceptable HTTP transport (YfData._make_request)."""
    monkeypatch.setattr(data.yf, "Ticker", RealTicker)
    monkeypatch.setattr(data, "RETRY_PAUSE", 0.0)
    data.snapshot.clear()
    data.fund.clear()
    yf_data = yd.YfData()
    # Keep cookie/crumb offline so _make_request never touches the real internet
    monkeypatch.setattr(yf_data, "_get_cookie_and_crumb", lambda timeout=30: ("crumb", "basic"))

    state = {"handler": None, "urls": []}

    def dispatch(self, url, request_method, *, timeout=30, body=None, params=None, data=None, headers=None):
        state["urls"].append(url)
        if state["handler"] is not None:
            resp = state["handler"](url, body=body, params=params)
            if resp is not None:
                return resp
        # Default healthy Yahoo response by endpoint
        sym = "AEM"
        m = re.search(r"/(?:chart|quoteSummary|timeseries)/([^/?]+)", url)
        if m:
            sym = m.group(1)
        elif params and "symbols" in params:
            sym = str(params["symbols"]).split(",")[0]
        if "/v8/finance/chart/" in url:
            return FakeHttpResponse(200, url, _good_chart_json(sym))
        if "/v10/finance/quoteSummary/" in url:
            return FakeHttpResponse(200, url, _good_quote_summary_json(sym))
        if "/v7/finance/quote" in url:
            return FakeHttpResponse(200, url, _good_v7_quote_json(sym))
        if "fundamentals-timeseries" in url:
            return FakeHttpResponse(200, url, _good_timeseries_json(sym))
        if "nexus-finance" in url or (body and "FinanceTickerListNews" in str(body)):
            return FakeHttpResponse(200, url, _good_news_json(sym))
        return FakeHttpResponse(200, url, {})

    monkeypatch.setattr(yd.YfData, "_make_request", dispatch)
    return state


# ------------------------------------------------------------------ 1. All calls 500 (real yfinance)

def test_030b_all_calls_500_never_says_not_found_and_caps_ttl(screen, real_yf_net):
    real_yf_net["handler"] = lambda url, **kw: FakeHttpResponse(500, url, {"error": "Internal Server Error"})
    snap = data.snapshot("AEM")
    assert snap["not_found"] is False
    assert snap["failures"].get("history") is True
    assert snap["failures"].get("info") is True
    assert snap["failures"].get("news") is True
    assert snap["cache_ttl"] <= 120

    data.snapshot.clear()
    data.fund.clear()
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "not found" not in page.lower()
    assert "Yahoo did not answer. Try again in a minute." in page
    assert "fewer than 50 sessions" not in page.lower()
    assert "no price history on yahoo" not in page.lower()
    assert any("Try again" in b.label for b in screen.button)
    # KeyError / IndexError are subclasses of LookupError but MUST NOT be treated as "not found"
    assert data._is_explicit_not_found_exc(KeyError("missing"), []) == (False, False)
    assert data._is_explicit_not_found_exc(IndexError("oob"), []) == (False, False)


# ------------------------------------------------------------------ 2. Only price calls 500 (real yfinance)

def test_030b_only_price_calls_500_shows_failed_history_not_1_session(screen, real_yf_net):
    def handler(url, **kw):
        if "/v8/finance/chart/AEM" in url:
            return FakeHttpResponse(500, url, {"error": "chart down"})
        return None

    real_yf_net["handler"] = handler
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "not found" not in page.lower()
    assert "fewer than 50 sessions" not in page.lower()
    assert "no price history on yahoo" not in page.lower()
    assert "Yahoo did not answer. Try again in a minute." in page
    # Company finances from healthy info still appear
    assert "74.5%" in page
    assert any("Try again" in b.label for b in screen.button)


# ------------------------------------------------------------------ 3. Only company data 500 (real yfinance)

def test_030b_only_company_data_500_shows_failed_finances_and_no_statement_fallback(screen, real_yf_net):
    def handler(url, **kw):
        if "/v10/finance/quoteSummary/AEM" in url or "/v7/finance/quote" in url:
            return FakeHttpResponse(500, url, {"error": "quoteSummary down"})
        return None

    real_yf_net["handler"] = handler
    snap = data.snapshot("AEM")
    assert snap["failures"].get("info") is True
    assert snap["failures"].get("finances") is True
    assert snap["failures"].get("analysts") is True
    assert snap["cache_ttl"] <= 120
    # Point 7: statement fallback removed for growth/margins/ratings
    assert snap["finances"]["grossMargins"] is None
    assert snap["analysts"]["rating"] is None

    data.snapshot.clear()
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "Yahoo did not answer. Try again in a minute." in page
    assert len(screen.get("plotly_chart")) == 1
    assert any("Try again" in b.label for b in screen.button)


def test_030b_balance_sheet_500_is_counted_and_clamps_total_cache_to_2min(real_yf_net):
    """Point 2: balance sheet HTTP 500 failure is counted and clamps core+details cache <= 120s total."""
    def handler(url, **kw):
        if "fundamentals-timeseries" in url:
            return FakeHttpResponse(500, url, {"error": "bs down"})
        return None

    real_yf_net["handler"] = handler
    snap = data.snapshot("AEM")
    assert snap["failures"].get("balance_sheet") is True
    assert snap["cache_ttl"] <= 120
    assert data._CORE_CACHE["AEM"][1]["cache_ttl"] <= 120


# ------------------------------------------------------------------ 4. HTTP 429 rate limit (real yfinance)

def test_030b_http_429_rate_limit_treated_as_failure_not_not_found(screen, real_yf_net):
    def handler(url, **kw):
        raise YFRateLimitError()

    real_yf_net["handler"] = handler
    snap = data.snapshot("AEM")
    assert snap["not_found"] is False
    assert snap["failures"].get("history") is True
    assert snap["failures"].get("info") is True
    assert snap["cache_ttl"] <= 120

    data.snapshot.clear()
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "not found" not in page.lower()
    assert "Yahoo did not answer. Try again in a minute." in page


# ------------------------------------------------------------------ 5. Hanging calls respect overall deadlines

def test_030b_hanging_calls_hit_deadlines_and_return_partial_results(monkeypatch, real_yf_net):
    monkeypatch.setattr(data, "CORE_DEADLINE", 0.35)
    monkeypatch.setattr(data, "DETAILS_DEADLINE", 0.35)
    release = threading.Event()

    def handler(url, **kw):
        if "/v10/finance/quoteSummary/" in url or "fundamentals-timeseries" in url or "nexus-finance" in url:
            release.wait(timeout=5.0)
        return None

    real_yf_net["handler"] = handler
    try:
        t0 = time.monotonic()
        core = data.fetch_core("AEM", with_funds=True)
        t1 = time.monotonic()
        details = data.fetch_details("AEM", core, with_sector=True)
        t2 = time.monotonic()
    finally:
        release.set()

    # Stage 1 and Stage 2 each finish promptly near their scaled deadlines, never hanging 5s
    assert (t1 - t0) < 1.5, f"Stage 1 hung: {t1 - t0:.2f}s"
    assert (t2 - t1) < 1.5, f"Stage 2 hung: {t2 - t1:.2f}s"
    # Chart arrived, hung sections marked failed and cache capped <= 120s
    assert not core["frame"].empty
    assert details["failures"].get("info") is True or details["failures"].get("finances") is True
    assert details["cache_ttl"] <= 120


# ------------------------------------------------------------------ 6. Good load -> clear -> 500 keeps last good + time

def test_030b_good_load_then_clear_then_500_keeps_last_good_with_time(real_yf_net):
    first = data.snapshot("AEM")
    assert first["failures"] == {}
    assert first["finances"]["grossMargins"] == pytest.approx(0.745)
    assert 0 < first["cache_ttl"] <= 3600

    # Clear ONLY AEM and fail quoteSummary + v7/quote with HTTP 500
    data.clear_symbol("AEM")

    def fail_company(url, **kw):
        if "/v10/finance/quoteSummary/AEM" in url or "/v7/finance/quote" in url:
            return FakeHttpResponse(500, url, {"error": "down"})
        return None

    real_yf_net["handler"] = fail_company
    second = data.snapshot("AEM")
    assert second["cache_ttl"] <= 120
    assert second["failures"].get("finances") is True
    assert second["finances"]["grossMargins"] == pytest.approx(0.745)
    assert second["section_times"]["finances"] == first["updated"]


# ------------------------------------------------------------------ 7. SPY alone failing is counted, capped <= 120s, refreshed on Try again

def test_030b_spy_alone_failing_counted_capped_and_refreshed_on_clear(real_yf_net):
    fail_spy = {"on": True}

    def handler(url, **kw):
        if fail_spy["on"] and "/v8/finance/chart/SPY" in url:
            return FakeHttpResponse(500, url, {"error": "SPY down"})
        return None

    real_yf_net["handler"] = handler
    core = data.fetch_core("AEM", with_funds=True)
    details = data.fetch_details("AEM", core, with_sector=True)
    assert details["failures"], "SPY failure must be counted in failures"
    assert details["cache_ttl"] <= 120
    assert core["cache_ttl"] <= 120

    # Now SPY recovers and user clicks "Try again" -> clear_symbol("AEM") refreshes SPY too!
    fail_spy["on"] = False
    data.clear_symbol("AEM")
    core2 = data.fetch_core("AEM", with_funds=True)
    details2 = data.fetch_details("AEM", core2, with_sector=True)
    assert not core2["funds"]["SPY"].empty
    assert details2["failures"] == {}


# ------------------------------------------------------------------ 8. Three false zeros from saved raw Yahoo answers + <0.01 debt ratio

def test_030b_three_false_zeros_and_small_debt_ratio(screen, offline):
    """Saved raw Yahoo answers captured 2026-12-29:
    - RY.TO: grossMargins=0.0 (bank; no Gross Profit in income stmt) -> unusable
    - ANT: profitMargins=0.0 (Net Income -23.29B on 16.96B rev) -> unusable
    - SLX.AX: revenueGrowth=0.0 (no confirming ~0% YoY stmt) -> unusable; debtToEquity=0.319 -> '<0.01'
    """
    base = fixture_stock("AAPL")

    # 1) RY.TO (bank)
    ry_inc = pd.DataFrame(
        {pd.Timestamp("2026-07-31"): [18_538_000_000.0, 6_022_000_000.0]},
        index=["Total Revenue", "Net Income"],
    )
    ry_bs = pd.DataFrame(
        {pd.Timestamp("2026-07-31"): [595_325_000_000.0, 145_036_000_000.0]},
        index=["Total Debt", "Stockholders Equity"],
    )
    offline.stocks["RY.TO"] = SimpleNamespace(
        history=base.history,
        info={"longName": "Royal Bank of Canada", "currency": "CAD", "quoteType": "EQUITY",
              "revenueGrowth": 0.07, "earningsGrowth": 0.085, "grossMargins": 0.0,
              "operatingMargins": 0.45651, "profitMargins": 0.33825, "debtToEquity": None},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
        quarterly_income_stmt=ry_inc, quarterly_balance_sheet=ry_bs,
    )
    screen.query_params["t"] = "RY.TO"
    ry_page = rendered(screen.run())
    assert "Gross margin</span><span>not available (Yahoo gives no usable figure)" in ry_page

    # 2) ANT (big net loss reported as profitMargins=0.0, negative equity)
    ant_inc = pd.DataFrame(
        {pd.Timestamp("2026-09-30"): [16_956_000_000.0, 14_524_000_000.0, -567_000_000.0, -23_291_000_000.0]},
        index=["Total Revenue", "Gross Profit", "Operating Income", "Net Income"],
    )
    ant_bs = pd.DataFrame(
        {pd.Timestamp("2026-09-30"): [133_312_000_000.0, -149_873_000_000.0]},
        index=["Total Debt", "Stockholders Equity"],
    )
    offline.stocks["ANT"] = SimpleNamespace(
        history=base.history,
        info={"longName": "Anthropic, PBC", "currency": "USD", "quoteType": "EQUITY",
              "revenueGrowth": 11.269, "earningsGrowth": None, "grossMargins": 0.22261,
              "operatingMargins": -0.11609, "profitMargins": 0.0, "debtToEquity": 1767.527},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
        quarterly_income_stmt=ant_inc, quarterly_balance_sheet=ant_bs,
    )
    screen.query_params["t"] = "ANT"
    ant_page = rendered(screen.run())
    assert "Net margin</span><span>not available (Yahoo gives no usable figure)" in ant_page
    assert "owners' equity is negative" in ant_page.lower()

    # 3) SLX.AX (revenueGrowth=0.0 unconfirmed, debtToEquity=0.319 -> 0.00319 -> '<0.01')
    slx_bs = pd.DataFrame(
        {pd.Timestamp("2026-06-30"): [642_197.0, 201_196_597.0]},
        index=["Total Debt", "Stockholders Equity"],
    )
    offline.stocks["SLX.AX"] = SimpleNamespace(
        history=base.history,
        info={"longName": "Silex Systems Limited", "currency": "AUD", "quoteType": "EQUITY",
              "revenueGrowth": 0.0, "earningsGrowth": None, "grossMargins": 0.2099,
              "operatingMargins": 0.0353, "profitMargins": -2.04714, "debtToEquity": 0.319},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
        quarterly_income_stmt=pd.DataFrame(), quarterly_balance_sheet=slx_bs,
    )
    screen.query_params["t"] = "SLX.AX"
    slx_page = rendered(screen.run())
    assert "Revenue growth</span><span>not available (Yahoo gives no usable figure)" in slx_page
    assert "&lt;0.01" in slx_page


# ------------------------------------------------------------------ 9. Day change over a gap (row empty AND row missing)

@pytest.mark.parametrize("with_empty_row", [True, False])
def test_030b_day_change_over_gap_uses_quote_previous_close(screen, monkeypatch, offline, with_empty_row):
    """History 12-23=100, 12-24 empty OR missing, quote 12-28=110 with prev_close=105 -> +5.00 (+4.76%), NOT +10."""
    raw = pd.DataFrame(
        {"High": [101.0, 102.0], "Low": [98.0, 99.0], "Close": [99.0, 100.0]},
        index=pd.DatetimeIndex([
            pd.Timestamp("2026-12-22 00:00:00-05:00"),
            pd.Timestamp("2026-12-23 00:00:00-05:00"),
        ]),
    )
    if with_empty_row:
        raw.loc[pd.Timestamp("2026-12-24 00:00:00-05:00")] = [np.nan, np.nan, np.nan]
    q_epoch = int(datetime(2026, 12, 28, 16, 0, tzinfo=data.ET).timestamp())
    info = {
        "longName": "Gap Test Inc.", "currency": "USD", "quoteType": "EQUITY",
        "exchangeTimezoneName": "America/New_York", "marketState": "POST",
        "regularMarketPrice": 110.0, "regularMarketPreviousClose": 105.0,
        "regularMarketTime": q_epoch, "regularMarketOpen": 106.0,
        "regularMarketDayHigh": 111.0, "regularMarketDayLow": 105.5,
    }
    offline.stocks["GAP"] = SimpleNamespace(
        history=lambda **kw: raw, info=info, news=[], calendar={},
        insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    monkeypatch.setattr(data, "_now_utc", lambda: datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc))
    screen.query_params["t"] = "GAP"
    page = rendered(screen.run())
    assert "110.00 USD" in page
    assert "+5.00" in page and "+4.76%" in page
    assert "+10.00" not in page


# ------------------------------------------------------------------ 10. Missing marketState during & after session

def test_030b_missing_market_state_never_falsely_labels_close(monkeypatch):
    frame = pd.DataFrame(
        {"High": [101.0], "Low": [99.0], "Close": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-29")]),
    )
    info = {"exchangeTimezoneName": "America/New_York"}  # marketState missing!

    # During regular US session (11:00 ET = 16:00 UTC) -> must NOT say "close"
    monkeypatch.setattr(data, "_now_utc", lambda: datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc))
    lbl_during = data._price_label(frame, info)
    assert "close" not in lbl_during.lower()
    assert "latest price" in lbl_during.lower() or "price now" in lbl_during.lower()

    # After session (18:30 ET = 23:30 UTC) -> honest label (latest price or close), includes date
    monkeypatch.setattr(data, "_now_utc", lambda: datetime(2026, 12, 29, 23, 30, tzinfo=timezone.utc))
    lbl_after = data._price_label(frame, info)
    assert "2026-12-29" in lbl_after
    assert "latest price" in lbl_after.lower() or "close" in lbl_after.lower()


# ------------------------------------------------------------------ 11. Real wrong ticker still says "not found" (real yfinance)

def test_030b_real_wrong_ticker_404_says_not_found(screen, real_yf_net):
    def handler(url, **kw):
        if "/v8/finance/chart/ZZZZZZ" in url:
            return FakeHttpResponse(404, url, {
                "chart": {"result": None, "error": {"code": "Not Found", "description": "No data found, symbol may be delisted"}}
            })
        if "/v10/finance/quoteSummary/ZZZZZZ" in url:
            return FakeHttpResponse(404, url, {
                "quoteSummary": {"result": None, "error": {"code": "Not Found", "description": "Quote not found for symbol: ZZZZZZ"}}
            })
        if "/v7/finance/quote" in url and "ZZZZZZ" in str(kw.get("params") or url):
            return FakeHttpResponse(200, url, {"quoteResponse": {"result": [], "error": None}})
        if "nexus-finance" in url:
            return FakeHttpResponse(200, url, {"data": {"lightyearList": {"main": {"edges": [], "pageInfo": {"hasNextPage": False}}}}})
        return None

    real_yf_net["handler"] = handler
    snap = data.snapshot("ZZZZZZ")
    assert snap["not_found"] is True
    assert snap["failures"] == {}

    data.snapshot.clear()
    screen.query_params["t"] = "ZZZZZZ"
    page = rendered(screen.run())
    assert "not found" in page.lower()
    assert "Yahoo did not answer" not in page


# ------------------------------------------------------------------ 12. Cache evicts oldest at 51 stocks + 5-min live TTL

def test_030b_cache_eviction_at_51_stocks_and_5min_live_ttl(offline):
    base = fixture_stock("AAPL")
    for i in range(51):
        sym = f"SYM{i:02d}"
        offline.stocks[sym] = SimpleNamespace(
            history=base.history,
            info=dict(base.info, marketState="REGULAR"),
            news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
        )
        snap = data.snapshot(sym)
        # During REGULAR session, live price cache is capped at <= 300s (5 minutes)
        assert snap["cache_ttl"] <= 300

    assert len(data._CORE_CACHE) <= 50
    assert len(data._DETAILS_CACHE) <= 50
    assert len(data._SNAPSHOT_CACHE) <= 50
    assert "SYM00" not in data._SNAPSHOT_CACHE
    assert "SYM50" in data._SNAPSHOT_CACHE


# ------------------------------------------------------------------ Preserved non-failure regression tests (Points 2, 3, 4, 5, 6, 7)

def test_p2_fund_recovers_empty_trailing_close_from_fast_info_and_intraday(monkeypatch, offline):
    base = fixture_stock("AAPL")
    raw = base.history().tail(10).copy()
    raw.loc[pd.Timestamp("2026-12-28 00:00:00-05:00")] = [np.nan, np.nan, np.nan]
    fi = SimpleNamespace(last_price=738.58, open=737.0, day_high=739.1, day_low=734.8,
                         previous_close=740.23, timezone="America/New_York")
    offline.stocks["SPY"] = SimpleNamespace(history=lambda **kw: raw, fast_info=fi)
    monkeypatch.setattr(data, "_now_utc", lambda: datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc))
    series = data.fund("SPY")
    assert series.index[-1].date() == date(2026, 12, 28)
    assert float(series.iloc[-1]) == pytest.approx(738.58)

    # Intraday fallback when fast_info has no price
    data.fund.clear()
    intra = pd.DataFrame(
        {"Open": [676.0, 677.0], "High": [678.5, 679.0], "Low": [675.5, 676.8], "Close": [677.2, 678.4]},
        index=pd.DatetimeIndex([
            pd.Timestamp("2026-12-29 09:35:00-05:00"),
            pd.Timestamp("2026-12-29 09:40:00-05:00"),
        ]),
    )
    raw2 = base.history().tail(10).copy()
    raw2.loc[pd.Timestamp("2026-12-29 00:00:00-05:00")] = [np.nan, np.nan, np.nan]
    offline.stocks["QQQ"] = SimpleNamespace(
        history=lambda **kw: intra if kw.get("period") == "1d" else raw2,
        fast_info=SimpleNamespace(last_price=None),
    )
    monkeypatch.setattr(data, "_now_utc", lambda: datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc))
    q_series = data.fund("QQQ")
    assert q_series.index[-1].date() == date(2026, 12, 29)
    assert float(q_series.iloc[-1]) == pytest.approx(678.4)


def test_p3_empty_foreign_insiders_message(screen, offline):
    base = fixture_stock("RY.TO")
    offline.stocks["AEM"] = SimpleNamespace(
        history=base.history, info=dict(base.info, quoteType="EQUITY"), news=base.news,
        calendar=base.calendar, insider_transactions=pd.DataFrame(),
        earnings_history=base.earnings_history,
    )
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "Yahoo lists no insider trades for this stock. Common for companies outside the US." in page


def test_p5_headlines_keep_buy_avoid_invest_news_titles():
    news = [
        {"title": "Analysts say buy gold miners as prices rise", "link": "https://example.org/1"},
        {"title": "Risks to avoid in tech earnings", "link": "https://example.org/2"},
        {"title": "How pensions invest in infrastructure", "link": "https://example.org/3"},
    ]
    got = data.headlines(news)
    assert [t for t, _ in got] == [n["title"] for n in news]


def test_p6_parallel_fetches_run_concurrently_within_4_threads(offline):
    base = fixture_stock("AAPL")
    threads_seen: set[int] = set()
    active = {"n": 0, "max": 0}
    lock = threading.Lock()

    def slow(val):
        with lock:
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            threads_seen.add(threading.get_ident())
        time.sleep(0.05)
        with lock:
            active["n"] -= 1
        return val

    class SlowStock:
        def history(self, **kw): return slow(base.history(**kw))
        @property
        def info(self): return slow(dict(base.info))
        @property
        def news(self): return slow(base.news)
        @property
        def insider_transactions(self): return slow(base.insider_transactions)
        @property
        def calendar(self): return slow(base.calendar)
        @property
        def earnings_history(self): return slow(base.earnings_history)

    offline.stocks["FAST"] = SlowStock()
    core = data.fetch_core("FAST")
    details = data.fetch_details("FAST", core)
    assert details["news"] and not core["frame"].empty
    assert 2 <= active["max"] <= 4 and len(threads_seen) >= 2


def test_p7_korean_currency_fund_copy_and_no_bare_not_available(screen, offline):
    assert calc.currency("000660.KS", None) == "KRW"
    base = fixture_stock("AAPL")
    offline.stocks["000660.KS"] = SimpleNamespace(
        history=base.history, info={"longName": "SK hynix Inc.", "currency": "KRW", "sector": "Technology"},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    offline.stocks["BHP.AX"] = SimpleNamespace(
        history=base.history, info={"longName": "BHP Group", "currency": "AUD", "sector": "Basic Materials"},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    offline.stocks["SPY"] = SimpleNamespace(
        history=base.history, info={"quoteType": "ETF", "longName": "SPDR S&P 500 ETF Trust", "currency": "USD"},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    offline.stocks["NEWIPO"] = SimpleNamespace(
        history=lambda **kw: base.history().tail(12), info={"longName": "New IPO Inc.", "currency": "USD"},
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    for sym in ("AAPL", "RY.TO", "BHP.AX", "000660.KS", "SPY", "NEWIPO"):
        screen.query_params["t"] = sym
        page = rendered(screen.run())
        bare = re.findall(r"not available(?!\s*\(|\s*·|\s*—)", page, re.I)
        assert bare == [], (sym, bare)
    assert ":last-child:not(:first-child)" in app.STYLE
