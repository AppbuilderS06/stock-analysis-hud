"""Job 030c (Item 152): fail-before tests for lock deadlock, next-open cache expiry,
foreign weekday TTL, dated tiles, info-failed fresh price label & warning, SPY gap tile,
and zero 'not reported by Yahoo' on info failure."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import data
from conftest import fixture_stock, rendered
from test_job030_fixes import (
    FakeHttpResponse,
    _good_chart_json,
    real_yf_net,  # noqa: F401 - pytest fixture
)


def _et(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=data.ET).astimezone(timezone.utc)


# ------------------------------------------------------------------ Point 1: deadlock test (exact 2-visitor order, real threads, 10 s limit)

def test_030c_p1_concurrent_details_sector_fetch_never_deadlocks(monkeypatch, real_yf_net):
    """Exact Point 1 scenario with real threads and 10 s limit:
    Two visitors open AEM concurrently; company info fails for Visitor B; Visitor B finishes
    fetch_details last (overwriting _DETAILS_CACHE without XLB while _CORE_CACHE has Visitor A's
    sector=XLB). Then a refresh of AEM and a concurrent load of DELL must both finish within 10 s,
    DELL loads cleanly, and _LOCK is free."""
    monkeypatch.setattr(data, "RETRY_PAUSE", 0.01)

    bad_info_calls = {"n": 0}
    bad_info_failed = threading.Event()
    good_entered_core = threading.Event()
    bad_core_finished = threading.Event()
    good_core_finished = threading.Event()
    bad_in_details = threading.Event()
    good_details_finished = threading.Event()

    chart_calls = {"n": 0}
    news_calls = {"n": 0}
    lock = threading.Lock()

    def handler(url, **kw):
        # Visitor B's chart call #1 waits until Visitor A has ALSO entered fetch_core (both see cold cache)
        if "/v8/finance/chart/AEM" in url:
            with lock:
                chart_calls["n"] += 1
                c = chart_calls["n"]
            if c == 1:
                good_entered_core.wait(timeout=5.0)
                return None
            if c == 2:
                good_entered_core.set()
                # Let Visitor B write _CORE_CACHE first so Visitor A writes _CORE_CACHE second (sector=XLB)
                bad_core_finished.wait(timeout=5.0)
                return None

        # Visitor B's info fails (HTTP 500 across initial try + 2 retries); Visitor A's info succeeds
        if "/v10/finance/quoteSummary/AEM" in url or "/v7/finance/quote" in url:
            if not bad_info_failed.is_set():
                with lock:
                    bad_info_calls["n"] += 1
                return FakeHttpResponse(500, url, {"error": "visitor B info outage"})
            return None

        # Inside fetch_details: Visitor B enters first, pauses in news until Visitor A finishes fetch_details
        if "nexus-finance" in url and bad_core_finished.is_set() and not good_details_finished.is_set():
            with lock:
                news_calls["n"] += 1
                n = news_calls["n"]
            if n == 1:
                bad_in_details.set()
                good_details_finished.wait(timeout=5.0)
                return None

        return None

    real_yf_net["handler"] = handler

    box: dict[str, object] = {}

    def visitor_b():
        try:
            c_b = data.fetch_core("AEM", with_funds=True)
            box["core_b"] = c_b
            bad_core_finished.set()
            # Enter fetch_details immediately (while _DETAILS_CACHE is still empty)
            box["details_b"] = data.fetch_details("AEM", c_b, with_sector=True)
        except Exception as exc:
            box["err_b"] = exc
            bad_core_finished.set()
            bad_in_details.set()

    def visitor_a():
        try:
            # Wait until Visitor B has failed info attempts so Visitor A's info succeeds
            deadline = threading.Event()
            for _ in range(200):
                if bad_info_calls["n"] >= 3:
                    break
                deadline.wait(0.01)
            bad_info_failed.set()
            c_a = data.fetch_core("AEM", with_funds=True)
            box["core_a"] = c_a
            good_core_finished.set()
            bad_in_details.wait(timeout=5.0)
            box["details_a"] = data.fetch_details("AEM", c_a, with_sector=True)
        except Exception as exc:
            box["err_a"] = exc
        finally:
            good_details_finished.set()

    tb = threading.Thread(target=visitor_b, daemon=True)
    ta = threading.Thread(target=visitor_a, daemon=True)
    tb.start()
    ta.start()
    ta.join(timeout=8.0)
    tb.join(timeout=8.0)
    assert not ta.is_alive() and not tb.is_alive(), "setup threads did not finish"
    assert "err_a" not in box and "err_b" not in box, box
    assert box["core_a"]["sector"] == "XLB"
    assert box["core_b"]["sector"] is None
    # Confirm exact precondition: _CORE_CACHE has sector=XLB while _DETAILS_CACHE (from Visitor B) lacks XLB
    assert data._CORE_CACHE["AEM"][1]["sector"] == "XLB"
    assert "XLB" not in data._DETAILS_CACHE["AEM"][1]["funds"]

    # Now: refresh AEM + open another stock (DELL) concurrently under a strict 10 s limit
    def refresh_aem():
        try:
            c = data.fetch_core("AEM", with_funds=True)
            box["refresh"] = data.fetch_details("AEM", c, with_sector=True)
        except Exception as exc:
            box["refresh_err"] = exc

    def load_dell():
        try:
            c = data.fetch_core("DELL", with_funds=True)
            box["dell"] = data.fetch_details("DELL", c, with_sector=True)
        except Exception as exc:
            box["dell_err"] = exc

    t_ref = threading.Thread(target=refresh_aem, daemon=True)
    t_dell = threading.Thread(target=load_dell, daemon=True)
    t_ref.start()
    t_dell.start()
    t_ref.join(timeout=10.0)
    t_dell.join(timeout=10.0)
    hung = t_ref.is_alive() or t_dell.is_alive()
    if hung:
        # Unstick leaked lock so pytest fixture teardown finishes cleanly and reports the failure
        try:
            data._LOCK.release()
        except RuntimeError:
            pass
    assert not hung, f"DEADLOCK: refresh hung holding _LOCK (ref_alive={t_ref.is_alive()}, dell_alive={t_dell.is_alive()})"
    assert "refresh_err" not in box and "dell_err" not in box, box
    assert "XLB" in box["refresh"]["funds"]
    assert box["dell"] is not None
    got_lock = data._LOCK.acquire(blocking=False)
    assert got_lock, "_LOCK remained held after refresh!"
    data._LOCK.release()


# ------------------------------------------------------------------ Point 2: market tiles open cap & weekend date

def test_030c_p2_market_tiles_expire_at_0930_open_and_show_date_when_not_today(screen, monkeypatch, offline):
    """Tiles loaded 09:00 ET -> page opened 09:45 ET refetches; loaded Fri 17:00 -> opened Mon 09:35
    refetches; loaded Saturday -> opened Sunday shows Friday's date inside the tile."""
    base = fixture_stock("AAPL")
    hist_fri = pd.DataFrame(
        {"High": [735.0, 740.0], "Low": [730.0, 734.0], "Close": [733.0, 738.0]},
        index=pd.DatetimeIndex([
            pd.Timestamp("2026-12-24 00:00:00-05:00"),
            pd.Timestamp("2026-12-25 00:00:00-05:00"),
        ]),
    )
    spy_calls = {"n": 0}

    def spy_hist(**kw):
        if kw.get("interval", "1d") == "1d":
            spy_calls["n"] += 1
            return hist_fri
        return pd.DataFrame()

    for sym in ("SPY", "QQQ", "DIA"):
        offline.stocks[sym] = SimpleNamespace(
            history=spy_hist if sym == "SPY" else (lambda **kw: hist_fri if kw.get("interval", "1d") == "1d" else pd.DataFrame())
        )
    offline.stocks["AEM"] = base

    # (a) Loaded Tue 2026-12-29 09:00 ET -> page opened 09:45 ET -> SPY must be fetched again
    now = {"t": _et(2026, 12, 29, 9, 0)}
    monkeypatch.setattr(data, "_now_utc", lambda: now["t"])
    screen.query_params["t"] = "AEM"
    screen.run()
    assert spy_calls["n"] == 1
    now["t"] = _et(2026, 12, 29, 9, 45)
    screen.run()
    assert spy_calls["n"] == 2, "09:00 ET tiles must expire at 09:30 ET open and refetch by 09:45 ET"

    # (b) Loaded Fri 2026-12-25 17:00 ET -> opened Mon 2026-12-28 09:35 ET -> fetched again
    data.fund.clear()
    data.snapshot.clear()
    spy_calls["n"] = 0
    now["t"] = _et(2026, 12, 25, 17, 0)
    data.fund("SPY")
    assert spy_calls["n"] == 1
    now["t"] = _et(2026, 12, 28, 9, 35)
    data.fund("SPY")
    assert spy_calls["n"] == 2, "Fri 17:00 ET fund cache must expire by Mon 09:35 ET"

    # (c) Loaded Sat 2026-12-26 12:00 ET -> opened Sun 2026-12-27 12:00 ET -> tile shows date 2026-12-25
    data.fund.clear()
    data.snapshot.clear()
    now["t"] = _et(2026, 12, 26, 12, 0)
    data.fund("SPY")
    now["t"] = _et(2026, 12, 27, 12, 0)
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    m_start = page.index('<div class="market">')
    m_end = page.index('<small>US market', 0)
    market_block = page[m_start:page.index("<h1>", m_start) if "<h1>" in page[m_start:] else m_start + 500]
    assert "2026-12-25" in market_block, market_block


# ------------------------------------------------------------------ Point 2b: foreign stock (.TO) weekday TTL + open cap

def test_030c_p2_foreign_stock_ry_to_expires_after_open_and_within_5min(monkeypatch, offline):
    """RY.TO loaded at 09:29 ET -> opened at 09:36 ET -> fetched again; also 5-min weekday TTL mid-day."""
    base = fixture_stock("RY.TO")
    calls = {"n": 0}

    def ry_hist(**kw):
        calls["n"] += 1
        return base.history(**kw)

    offline.stocks["RY.TO"] = SimpleNamespace(
        history=ry_hist,
        info=dict(base.info, marketState="PRE"),
        news=[], calendar={}, insider_transactions=pd.DataFrame(), earnings_history=pd.DataFrame(),
    )
    now = {"t": _et(2026, 12, 29, 9, 29)}
    monkeypatch.setattr(data, "_now_utc", lambda: now["t"])
    data.fetch_core("RY.TO")
    assert calls["n"] == 1

    now["t"] = _et(2026, 12, 29, 9, 36)
    data.fetch_core("RY.TO")
    assert calls["n"] == 2, "RY.TO loaded at 09:29 ET must refetch by 09:36 ET"

    # Weekday 5-minute TTL even outside US open crossing (e.g. 14:00 -> 14:06 ET with non-REGULAR state)
    now["t"] = _et(2026, 12, 29, 14, 0)
    data.fetch_core("RY.TO")
    c_mid = calls["n"]
    now["t"] = _et(2026, 12, 29, 14, 6)
    data.fetch_core("RY.TO")
    assert calls["n"] == c_mid + 1, "RY.TO on a weekday must use 5-minute TTL"


# ------------------------------------------------------------------ Point 3: info fails next day with fresh price

def test_030c_p3_info_failed_next_day_fresh_price_says_latest_price_and_company_details_saved(
    screen, monkeypatch, real_yf_net
):
    """Good load at 22:00 (POST -> close); next day 11:00 info fails (HTTP 500) with fresh price for today:
    label must be 'latest price', NEVER 'close'; warning must name company details (not saved price/quote)."""
    now = {"t": _et(2026, 12, 28, 22, 0)}
    monkeypatch.setattr(data, "_now_utc", lambda: now["t"])

    def day1_chart(sym):
        return _good_chart_json(sym, base_price=170.0, n=60)  # ends 2026-12-28

    def day2_chart(sym):
        days = pd.bdate_range(end="2026-12-29", periods=60, tz="America/New_York")
        ts = [int(d.replace(hour=11 if i == 59 else 16).timestamp()) for i, d in enumerate(days)]
        closes = [round(170.0 + (i - 59) * 0.25, 2) for i in range(60)]
        closes[-1] = 172.50
        highs = [round(c + 2.0, 2) for c in closes]
        lows = [round(c - 2.0, 2) for c in closes]
        opens = [round(c - 0.5, 2) for c in closes]
        vols = [1_500_000] * 60
        return {
            "chart": {
                "result": [{
                    "meta": {
                        "currency": "USD", "symbol": sym, "exchangeName": "NYQ", "instrumentType": "EQUITY",
                        "timezone": "EST", "exchangeTimezoneName": "America/New_York",
                        "regularMarketPrice": 172.50, "chartPreviousClose": closes[0],
                        "previousClose": closes[-2], "regularMarketTime": ts[-1],
                        "regularMarketDayHigh": highs[-1], "regularMarketDayLow": lows[-1],
                        "regularMarketVolume": vols[-1], "priceHint": 2, "dataGranularity": "1d",
                        "range": "2y", "validRanges": ["1d", "5d", "1mo", "1y", "2y"],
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

    phase = {"day": 1}

    def handler(url, **kw):
        if phase["day"] == 1:
            if "/v8/finance/chart/AEM" in url:
                return FakeHttpResponse(200, url, day1_chart("AEM"))
            return None
        if "/v8/finance/chart/AEM" in url:
            return FakeHttpResponse(200, url, day2_chart("AEM"))
        if "/v10/finance/quoteSummary/AEM" in url or "/v7/finance/quote" in url:
            return FakeHttpResponse(500, url, {"error": "info outage"})
        return None

    real_yf_net["handler"] = handler

    # Day 1 good load at 22:00 ET -> saves last-good info with marketState="POST" ("close")
    screen.query_params["t"] = "AEM"
    page1 = rendered(screen.run())
    assert "close · 2026-12-28" in page1.lower(), page1

    # Day 2 at 11:00 ET -> cache expired at 09:30 ET open; info fails while price is fresh (172.50)
    phase["day"] = 2
    now["t"] = _et(2026, 12, 29, 11, 0)
    page2 = rendered(screen.run())
    quote_block = page2.split('<div class="market">', 1)[0]
    assert "172.50 USD" in quote_block, quote_block
    assert "latest price · 2026-12-29" in quote_block.lower(), quote_block
    assert "close · 2026-12-29" not in quote_block.lower(), quote_block
    assert "company details" in quote_block.lower(), quote_block
    assert "saved quote" not in quote_block.lower(), quote_block


# ------------------------------------------------------------------ Point 4: SPY tile day change over missing day

def test_030c_p4_spy_tile_uses_quote_previous_close_over_missing_day(screen, monkeypatch, offline):
    """History 12-23=100, 12-24 missing, 12-28=110 with quote prev_close=105 -> tile shows +4.76%, not +10.00%
    (both when 12-28 is already in history and when 12-28 is merged from fast_info + history_metadata)."""
    base = fixture_stock("AAPL")
    q_epoch = int(_et(2026, 12, 28, 16, 0).timestamp())
    meta_spy = {
        "regularMarketPrice": 110.0, "regularMarketTime": q_epoch,
        "previousClose": 105.0, "exchangeTimezoneName": "America/New_York",
    }

    # Case 1: 12-28 row present in history, 12-24 missing -> old code used iloc[-2]=100 (+10.00%)
    raw_with_today = pd.DataFrame(
        {"High": [101.0, 102.0, 111.0], "Low": [98.0, 99.0, 105.5], "Close": [99.0, 100.0, 110.0]},
        index=pd.DatetimeIndex([
            pd.Timestamp("2026-12-22 00:00:00-05:00"),
            pd.Timestamp("2026-12-23 00:00:00-05:00"),
            pd.Timestamp("2026-12-28 00:00:00-05:00"),
        ]),
    )
    offline.stocks["SPY"] = SimpleNamespace(
        history=lambda **kw: raw_with_today if kw.get("interval", "1d") == "1d" else pd.DataFrame(),
        history_metadata=meta_spy,
    )
    offline.stocks["QQQ"] = SimpleNamespace(history=lambda **kw: raw_with_today if kw.get("interval", "1d") == "1d" else pd.DataFrame())
    offline.stocks["DIA"] = SimpleNamespace(history=lambda **kw: raw_with_today if kw.get("interval", "1d") == "1d" else pd.DataFrame())
    offline.stocks["AEM"] = base

    monkeypatch.setattr(data, "_now_utc", lambda: _et(2026, 12, 28, 20, 0))
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    m_start = page.index('<div class="market">')
    spy_tile = page[m_start:page.index("<b>QQQ</b>", m_start)]
    assert "110.00" in spy_tile, spy_tile
    assert "+4.76%" in spy_tile and "+10.00%" not in spy_tile, spy_tile

    # Case 2: 12-28 not yet in daily history, merged from fast_info + history_metadata
    data.fund.clear()
    data.snapshot.clear()
    raw_gap = raw_with_today.iloc[:-1].copy()
    fi_spy = SimpleNamespace(
        last_price=110.0, open=106.0, day_high=111.0, day_low=105.5,
        previous_close=105.0, timezone="America/New_York",
    )
    offline.stocks["SPY"] = SimpleNamespace(
        history=lambda **kw: raw_gap if kw.get("interval", "1d") == "1d" else pd.DataFrame(),
        fast_info=fi_spy,
        history_metadata=meta_spy,
    )
    page2 = rendered(screen.run())
    m_start2 = page2.index('<div class="market">')
    spy_tile2 = page2[m_start2:page2.index("<b>QQQ</b>", m_start2)]
    assert "110.00" in spy_tile2, spy_tile2
    assert "+4.76%" in spy_tile2 and "+10.00%" not in spy_tile2, spy_tile2


# ------------------------------------------------------------------ Point 5: info failed -> zero 'not reported by Yahoo'

def test_030c_p5_info_failed_has_no_not_reported_by_yahoo_anywhere(screen, real_yf_net):
    """When info returns HTTP 500 under real yfinance, 'not reported by Yahoo' must appear NOWHERE on the page."""
    def handler(url, **kw):
        if "/v10/finance/quoteSummary/AEM" in url or "/v7/finance/quote" in url:
            return FakeHttpResponse(500, url, {"error": "info down"})
        return None

    real_yf_net["handler"] = handler
    screen.query_params["t"] = "AEM"
    page = rendered(screen.run())
    assert "not reported by yahoo" not in page.lower(), page
    assert "Yahoo did not answer" in page
