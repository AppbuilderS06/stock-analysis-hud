"""Yahoo Finance data with optional Financial Modeling Prep fallback.

Designed against real yfinance 1.9.0 behavior:
- Sets `yf.config.debug.hide_exceptions = False` and observes real HTTP status codes per thread
  so HTTP 500/429/timeout/network failures are NEVER mistaken for "symbol not found" or "no data".
- Creates a fresh `yf.Ticker` on each retry attempt so internal per-Ticker caches never block recovery.
- Caps any failed snapshot to <= 2 minutes TOTAL (FAIL_TTL) across core + details, caps live-session
  prices to <= 5 minutes (LIVE_PRICE_TTL), and bounds caches to at most 50 stocks (oldest out first).
- Enforces bounded deadlines: 12 s for Stage 1 (price + market strip), 15 s more for Stage 2.
- Zero Streamlit calls inside worker threads.
"""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
import os
import threading
import time
from urllib.parse import urlsplit
import warnings
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf
import yfinance.data as _yf_data

import calc

ET = ZoneInfo("America/New_York")
FULL_TTL = 3600
LIVE_PRICE_TTL = 300
FAIL_TTL = 120
CORE_DEADLINE = 12.0
DETAILS_DEADLINE = 15.0
RETRY_COUNT = 2
RETRY_PAUSE = 0.35
MAX_WORKERS = 4
MAX_CACHE_SYMBOLS = 50

FUNDS = {
    "technology": "XLK", "information technology": "XLK", "financial services": "XLF",
    "financials": "XLF", "healthcare": "XLV", "health care": "XLV", "energy": "XLE",
    "consumer cyclical": "XLY", "consumer discretionary": "XLY", "industrials": "XLI",
    "consumer defensive": "XLP", "consumer staples": "XLP", "real estate": "XLRE",
    "utilities": "XLU", "basic materials": "XLB", "materials": "XLB",
    "communication services": "XLC",
}

_CLOSED_STATES = frozenset({"POST", "POSTPOST", "CLOSED", "PRE", "PREPRE"})
_ZERO_CHECK_KEYS = ("revenueGrowth", "earningsGrowth", "grossMargins", "operatingMargins", "profitMargins")

_LOCK = threading.Lock()
_SYMBOL_ORDER: OrderedDict[str, None] = OrderedDict()
_CORE_CACHE: dict[str, tuple[float, dict]] = {}
_DETAILS_CACHE: dict[str, tuple[float, dict]] = {}
_SNAPSHOT_CACHE: dict[str, tuple[float, dict]] = {}
_FUND_CACHE: dict[str, tuple[float, pd.Series, bool, dict]] = {}
_LAST_GOOD: dict[tuple[str, str], tuple[str, object]] = {}

_TLS = threading.local()
_HOOK_INSTALLED = False


def _configure_yfinance() -> None:
    try:
        yf.config.debug.hide_exceptions = False
        yf.config.network.retries = 0
    except Exception:
        pass


def _install_yf_http_hook() -> None:
    """Wrap YfData.get/post once so each worker thread records real HTTP status codes & errors."""
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    _configure_yfinance()
    orig_get = _yf_data.YfData.get
    orig_post = _yf_data.YfData.post

    def _record_event(code, body_text, exc_name):
        ev = getattr(_TLS, "events", None)
        if ev is not None:
            ev.append((code, (body_text or "")[:400], exc_name))

    def wrapped_get(self, url, *args, **kwargs):
        try:
            resp = orig_get(self, url, *args, **kwargs)
            _record_event(getattr(resp, "status_code", None), getattr(resp, "text", ""), None)
            return resp
        except Exception as exc:
            resp = getattr(exc, "response", None)
            _record_event(getattr(resp, "status_code", None),
                          getattr(resp, "text", "") or str(exc), type(exc).__name__)
            raise

    def wrapped_post(self, url, *args, **kwargs):
        try:
            resp = orig_post(self, url, *args, **kwargs)
            _record_event(getattr(resp, "status_code", None), getattr(resp, "text", ""), None)
            return resp
        except Exception as exc:
            resp = getattr(exc, "response", None)
            _record_event(getattr(resp, "status_code", None),
                          getattr(resp, "text", "") or str(exc), type(exc).__name__)
            raise

    _yf_data.YfData.get = wrapped_get
    _yf_data.YfData.post = wrapped_post
    _HOOK_INSTALLED = True


_install_yf_http_hook()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_et_str() -> str:
    return _now_utc().astimezone(ET).strftime("%Y-%m-%d %H:%M ET")


def _next_us_open_utc(now_utc: datetime) -> datetime:
    """Return the next 09:30 America/New_York weekday open strictly after `now_utc`."""
    now_et = now_utc.astimezone(ET)
    open_today = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    if now_et.weekday() < 5 and now_et < open_today:
        return open_today.astimezone(timezone.utc)
    day = now_et.date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET).astimezone(timezone.utc)


def _cap_expiry(now_utc: datetime, base_ttl: float) -> float:
    """Cap cache expiry to both `now_utc + base_ttl` and the next 09:30 ET weekday open."""
    return min(now_utc.timestamp() + float(base_ttl), _next_us_open_utc(now_utc).timestamp())


def _is_non_us_exchange(symbol: str, info: dict) -> bool:
    """True for non-US listings (.TO, .AX, .KS, etc., or exchange timezone outside America/New_York)."""
    if "." in symbol:
        return True
    tz_name = str((info or {}).get("exchangeTimezoneName") or "").strip()
    return bool(tz_name and tz_name != "America/New_York")


def _is_weekday_now(now_utc: datetime, tz_name: str | None = None) -> bool:
    if now_utc.astimezone(ET).weekday() < 5:
        return True
    if tz_name:
        try:
            return now_utc.astimezone(ZoneInfo(str(tz_name))).weekday() < 5
        except Exception:
            pass
    return False


def _canon(symbol: str) -> str:
    return {"BRK.B": "BRK-B", "BRK.A": "BRK-A"}.get(symbol, symbol)


def _has_member(obj, attr: str) -> bool:
    return hasattr(type(obj), attr) or attr in getattr(obj, "__dict__", {})


def _evict_oldest_locked() -> None:
    while len(_SYMBOL_ORDER) > MAX_CACHE_SYMBOLS:
        old_sym, _ = _SYMBOL_ORDER.popitem(last=False)
        _CORE_CACHE.pop(old_sym, None)
        _DETAILS_CACHE.pop(old_sym, None)
        _SNAPSHOT_CACHE.pop(old_sym, None)
        for k in [key for key in _LAST_GOOD if key[0] == old_sym]:
            _LAST_GOOD.pop(k, None)


def _touch_symbol_locked(sym: str) -> None:
    if sym in _SYMBOL_ORDER:
        _SYMBOL_ORDER.move_to_end(sym)
    else:
        _SYMBOL_ORDER[sym] = None
        _evict_oldest_locked()


def _events_have_failure(events: list) -> bool:
    for code, _body, exc_name in events:
        if code is not None and (code >= 500 or code in (429, 401, 403, 408) or (code >= 400 and code != 404)):
            return True
        if exc_name and code != 404:
            return True
    return False


def _events_confirm_not_found(events: list) -> bool:
    if _events_have_failure(events):
        return False
    for code, body, _exc_name in events:
        low = (body or "").lower()
        if code == 404 and ("quote not found" in low or "no data found, symbol may be delisted" in low
                            or '"code":"not found"' in low or '"code": "not found"' in low):
            return True
    return False


def _events_confirm_no_fundamentals(events: list) -> bool:
    if _events_have_failure(events):
        return False
    for code, body, _exc_name in events:
        low = (body or "").lower()
        if code == 404 and ("no fundamentals data" in low or "quote not found" in low or "not found" in low):
            return True
    return False


def _is_explicit_not_found_exc(exc: Exception, events: list, *, allow_no_fundamentals: bool = False) -> tuple[bool, bool]:
    """Return `(is_ok_empty, confirmed_symbol_not_found)`.
    KeyError and IndexError are NEVER treated as not-found (they are subclasses of LookupError!)."""
    if _events_have_failure(events):
        return False, False
    # Exact LookupError only (offline test fixture), NEVER KeyError or IndexError!
    if type(exc) is LookupError:
        return True, True
    if isinstance(exc, (KeyError, IndexError)):
        return False, False
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    body = (getattr(resp, "text", "") or str(exc)).lower()
    if status == 404 or ("http error 404" in body and status is None):
        if _events_confirm_not_found(events) or "quote not found" in body or "no data found, symbol may be delisted" in body:
            return True, True
        if allow_no_fundamentals and ("no fundamentals data" in body or _events_confirm_no_fundamentals(events)):
            return True, False
        if _events_confirm_no_fundamentals(events):
            return True, True
    if type(exc).__name__ == "YFPricesMissingError" and _events_confirm_not_found(events):
        return True, True
    return False, False


def _make_ticker(symbol: str):
    """Return `(ticker_or_none, ok, confirmed_not_found)`."""
    _configure_yfinance()
    try:
        return yf.Ticker(symbol), True, False
    except Exception as exc:
        if type(exc) is LookupError:
            return None, True, True
        return None, False, False


def _clear_yf_lru() -> None:
    """Clear yfinance's internal YfData.cache_get LRU cache so a cached HTTP 500 never sticks across retries."""
    try:
        cache_fn = getattr(_yf_data.YfData(), "cache_get", None)
        if cache_fn is not None and hasattr(cache_fn, "cache_clear"):
            cache_fn.cache_clear()
    except Exception:
        pass


def _is_nonempty(val) -> bool:
    if isinstance(val, pd.DataFrame):
        return not val.empty
    return bool(val)


def _fetch_member(stock, attr: str, expected_type, default, *,
                  symbol: str | None = None, call: bool = False, kwargs: dict | None = None,
                  retries: int = RETRY_COUNT, treat_empty_as_fail: bool = False,
                  allow_no_fundamentals: bool = False, deadline: float | None = None):
    """Fetch `stock.<attr>` with retries, creating a FRESH `yf.Ticker(symbol)` on every retry.
    Returns `(value, ok, confirmed_not_found)`."""
    if stock is None:
        return default, True, False
    if not _has_member(stock, attr):
        return default, True, False

    cur_stock = stock
    for attempt in range(retries + 1):
        if deadline is not None and time.monotonic() >= deadline:
            return default, False, False
        if attempt > 0 and symbol is not None:
            _clear_yf_lru()
            fresh, ok_t, nf_t = _make_ticker(symbol)
            if not ok_t:
                return default, False, False
            if nf_t or fresh is None:
                return default, True, nf_t
            cur_stock = fresh

        _TLS.events = []
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                raw = getattr(cur_stock, attr)
                res = raw(**(kwargs or {})) if call else raw
            events = list(_TLS.events)
            _TLS.events = None

            if isinstance(res, expected_type):
                if _is_nonempty(res):
                    return res, True, False
                if _events_have_failure(events) or treat_empty_as_fail:
                    _clear_yf_lru()
                else:
                    return res, True, _events_confirm_not_found(events)
            elif res is None:
                if _events_have_failure(events) or treat_empty_as_fail:
                    _clear_yf_lru()
                else:
                    return default, True, _events_confirm_not_found(events)
        except Exception as exc:
            events = list(_TLS.events or [])
            _TLS.events = None
            is_empty, nf = _is_explicit_not_found_exc(exc, events, allow_no_fundamentals=allow_no_fundamentals)
            if is_empty:
                return default, True, nf
            _clear_yf_lru()
        finally:
            _TLS.events = None

        if attempt < retries and RETRY_PAUSE > 0:
            sleep_s = RETRY_PAUSE
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return default, False, False
                sleep_s = min(sleep_s, rem)
            time.sleep(sleep_s)
    return default, False, False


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


def _quote_from_info(info: dict) -> dict:
    if not isinstance(info, dict):
        return {}
    return {
        "price": info.get("regularMarketPrice"),
        "time": info.get("regularMarketTime"),
        "open": info.get("regularMarketOpen"),
        "high": info.get("regularMarketDayHigh"),
        "low": info.get("regularMarketDayLow"),
        "prev_close": info.get("regularMarketPreviousClose"),
        "tz": info.get("exchangeTimezoneName") or "America/New_York",
        "market_state": info.get("marketState"),
    }


def _quote_from_history_metadata(stock) -> dict:
    """Extract quote metadata already populated by `stock.history()` (zero extra network calls).
    Uses `previousClose` ONLY — never `chartPreviousClose` (which is the range-start close)."""
    if stock is None or not _has_member(stock, "history_metadata"):
        return {}
    try:
        meta = stock.history_metadata
        if not isinstance(meta, dict):
            return {}
        return {
            "price": meta.get("regularMarketPrice"),
            "time": meta.get("regularMarketTime"),
            "high": meta.get("regularMarketDayHigh"),
            "low": meta.get("regularMarketDayLow"),
            "prev_close": meta.get("previousClose"),
            "tz": meta.get("exchangeTimezoneName") or "America/New_York",
        }
    except Exception:
        return {}


def _quote_from_fast_info(stock) -> dict:
    if stock is None or not _has_member(stock, "fast_info"):
        return {}
    _TLS.events = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            fi = stock.fast_info
        if fi is None:
            return {}
        return {
            "price": getattr(fi, "last_price", None),
            "open": getattr(fi, "open", None),
            "high": getattr(fi, "day_high", None),
            "low": getattr(fi, "day_low", None),
            # FastInfo.previous_close can include after-hours trades.
            "prev_close": getattr(fi, "regular_market_previous_close", None),
            "tz": getattr(fi, "timezone", None) or "America/New_York",
        }
    except Exception:
        return {}
    finally:
        _TLS.events = None


def _intraday_quote(stock) -> dict:
    """Fast 1-day intraday fallback for funds when daily history drops today's empty close."""
    if stock is None or not _has_member(stock, "history"):
        return {}
    _TLS.events = []
    try:
        intra = stock.history(period="1d", interval="5m", auto_adjust=False)
        if not isinstance(intra, pd.DataFrame) or intra.empty:
            return {}
        closes = pd.to_numeric(intra.get("Close"), errors="coerce").dropna()
        if closes.empty:
            return {}
        highs = pd.to_numeric(intra.get("High"), errors="coerce").dropna()
        lows = pd.to_numeric(intra.get("Low"), errors="coerce").dropna()
        opens = pd.to_numeric(intra.get("Open"), errors="coerce").dropna()
        last_idx = closes.index[-1]
        epoch = last_idx.timestamp() if hasattr(last_idx, "timestamp") else None
        tz_name = str(getattr(last_idx, "tzinfo", None) or "America/New_York")
        return {
            "price": float(closes.iloc[-1]),
            "open": float(opens.iloc[0]) if not opens.empty else float(closes.iloc[0]),
            "high": float(highs.max()) if not highs.empty else float(closes.max()),
            "low": float(lows.min()) if not lows.empty else float(closes.min()),
            "time": epoch,
            "tz": tz_name,
        }
    except Exception:
        return {}
    finally:
        _TLS.events = None


def _us_regular_hours_now() -> bool:
    now_et = _now_utc().astimezone(ET)
    if now_et.weekday() >= 5:
        return False
    return (9, 30) <= (now_et.hour, now_et.minute) <= (16, 5)


def history(stock, quote: dict | None = None):
    raw, _ok, _nf = _fetch_member(
        stock, "history", pd.DataFrame, pd.DataFrame(),
        call=True, kwargs={"period": "2y", "interval": "1d", "auto_adjust": False},
    )
    return calc.merge_quote_bar(raw, quote, now_utc=_now_utc())


def _fund_fetch_full(symbol: str, *, deadline: float | None = None) -> tuple[pd.Series, bool, dict]:
    """Fetch fund closing series, ok status, and quote metadata (for previous close);
    caps expiry at both base TTL and the next 09:30 ET weekday open, and <= 2 min on failure."""
    now_utc = _now_utc()
    now_ts = now_utc.timestamp()
    with _LOCK:
        hit = _FUND_CACHE.get(symbol)
        if hit and now_ts < hit[0]:
            return hit[1], hit[2], dict(hit[3])

    fund_quote: dict = {}
    stock, ok_t, nf_t = _make_ticker(symbol)
    if not ok_t:
        series, ok = pd.Series(dtype=float), False
    elif stock is None or nf_t:
        series, ok = pd.Series(dtype=float), True
    else:
        raw, ok, _nf = _fetch_member(
            stock, "history", pd.DataFrame, pd.DataFrame(),
            symbol=symbol, call=True, kwargs={"period": "2y", "interval": "1d", "auto_adjust": False},
            deadline=deadline,
        )
        if not ok:
            series = pd.Series(dtype=float)
        else:
            meta_q = _quote_from_history_metadata(stock)
            fund_quote.update({k: v for k, v in meta_q.items() if v is not None})
            before_clean = calc.prices(raw)
            empty_day = calc.trailing_empty_day(raw)
            today_et = now_utc.astimezone(ET).date()
            need_live = empty_day is not None or (not before_clean.empty and before_clean.index[-1].date() < today_et)
            if need_live:
                fi_q = _quote_from_fast_info(stock)
                if calc.number(fi_q.get("price")) is not None:
                    fund_quote.update({k: v for k, v in fi_q.items() if v is not None})
                elif calc.number(fund_quote.get("price")) is None:
                    intra_q = _intraday_quote(stock)
                    fund_quote.update({k: v for k, v in intra_q.items() if v is not None})
            elif (calc.number(fund_quote.get("prev_close")) is None and _has_member(stock, "fast_info")
                  and (deadline is None or time.monotonic() < deadline)):
                fi_q = _quote_from_fast_info(stock)
                for k, v in fi_q.items():
                    if v is not None and fund_quote.get(k) is None:
                        fund_quote[k] = v
            clean = calc.merge_quote_bar(raw, fund_quote, now_utc=now_utc)
            if len(clean) > len(before_clean) or (
                not clean.empty and not before_clean.empty and clean.index[-1] == before_clean.index[-1]
                and empty_day is not None
            ):
                fund_quote["merged"] = True
            series = clean.Close if "Close" in clean else pd.Series(dtype=float)

    base_ttl = FAIL_TTL if (not ok or series.empty) else (LIVE_PRICE_TTL if _us_regular_hours_now() else FULL_TTL)
    expires_at = _cap_expiry(now_utc, base_ttl)
    with _LOCK:
        _FUND_CACHE[symbol] = (expires_at, series, ok, dict(fund_quote))
    return series, ok, fund_quote


def _fund_fetch(symbol: str, *, deadline: float | None = None) -> tuple[pd.Series, bool]:
    series, ok, _q = _fund_fetch_full(symbol, deadline=deadline)
    return series, ok


def _load_market_funds(deadline: float) -> tuple[dict[str, pd.Series], dict[str, dict], list[str]]:
    """Load SPY, QQQ and DIA outside `_LOCK`; cached hits return immediately, stale ones run in parallel."""
    now_ts = _now_utc().timestamp()
    mf: dict[str, pd.Series] = {}
    mfq: dict[str, dict] = {}
    mf_failed: list[str] = []
    missing: list[str] = []
    with _LOCK:
        for k in ("SPY", "QQQ", "DIA"):
            hit = _FUND_CACHE.get(k)
            if hit and now_ts < hit[0]:
                mf[k] = hit[1]
                mfq[k] = dict(hit[3])
                if not hit[2]:
                    mf_failed.append(k)
            else:
                missing.append(k)
    if missing:
        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        try:
            futs = {k: pool.submit(_fund_fetch_full, k, deadline=deadline) for k in missing}
            done, not_done = wait(futs.values(), timeout=max(0.0, deadline - time.monotonic()))
            for f in not_done:
                f.cancel()
            for k, f in futs.items():
                if f in done and not f.cancelled():
                    try:
                        s, ok_f, q_f = f.result()
                        mf[k] = s
                        mfq[k] = q_f
                        if not ok_f:
                            mf_failed.append(k)
                    except Exception:
                        mf[k] = pd.Series(dtype=float)
                        mfq[k] = {}
                        mf_failed.append(k)
                else:
                    mf[k] = pd.Series(dtype=float)
                    mfq[k] = {}
                    mf_failed.append(k)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return mf, mfq, mf_failed


def _fund_impl(symbol: str) -> pd.Series:
    return _fund_fetch(symbol)[0]


def _clear_funds():
    with _LOCK:
        _FUND_CACHE.clear()


fund = _fund_impl
fund.clear = _clear_funds  # type: ignore[attr-defined]


def headlines(items):
    """Return up to 5 valid (title, url) news links without filtering news wording."""
    links = []
    for item in items or []:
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
        if not title:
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


def _results_with_status(stock, symbol, today, *, deadline: float | None = None):
    calendar, cal_ok, _ = _fetch_member(
        stock, "calendar", dict, {}, symbol=symbol, allow_no_fundamentals=True, deadline=deadline
    )
    dates = calendar.get("Earnings Date", [])
    if not isinstance(dates, (list, tuple)):
        dates = [dates]
    upcoming = [day for d in dates if (day := calc.day_of(d)) and day >= today]
    eh_df, eh_ok, _ = _fetch_member(
        stock, "earnings_history", pd.DataFrame, pd.DataFrame(),
        symbol=symbol, allow_no_fundamentals=True, deadline=deadline
    )
    past = calc.earnings(eh_df, today)
    basis = "Quarter ends"
    ed_ok = True
    if not upcoming or len(past) < 4:
        schedule, ed_ok, _ = _fetch_member(
            stock, "earnings_dates", pd.DataFrame, pd.DataFrame(),
            symbol=symbol, allow_no_fundamentals=True, deadline=deadline
        )
        if not upcoming and isinstance(schedule, pd.DataFrame) and not schedule.empty:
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
    res_ok = bool(cal_ok and eh_ok and ed_ok)
    return past, min(upcoming, default=None), basis, source, res_ok


def results(stock, symbol, today):
    past, upcoming, basis, source, _ok = _results_with_status(stock, symbol, today)
    return past, upcoming, basis, source


def _targets_with_status(stock, symbol, info, *, deadline: float | None = None):
    prices_list = [calc.number((info or {}).get(f"target{key}Price")) for key in ("Low", "Mean", "High")]
    source = "Yahoo Finance"
    tgt_ok = True
    if None in prices_list:
        more, tgt_ok, _ = _fetch_member(
            stock, "analyst_price_targets", dict, {},
            symbol=symbol, allow_no_fundamentals=True, deadline=deadline
        )
        prices_list = [p or calc.number(more.get(k)) for p, k in zip(prices_list, ("low", "mean", "high"))]
    if None in prices_list:
        rows = fmp("price-target-consensus", symbol)
        if rows:
            source += " / FMP"
            keys = ("targetLow", "targetConsensus", "targetHigh")
            prices_list = [p or calc.number(rows[0].get(k)) for p, k in zip(prices_list, keys)]
    return [p if p and p > 0 else None for p in prices_list], source, tgt_ok


def targets(stock, symbol, info):
    prices_list, source, _ok = _targets_with_status(stock, symbol, info)
    return prices_list, source


def _price_label(frame: pd.DataFrame, info: dict, *, info_failed: bool = False) -> str:
    """Return 'price now', 'close', 'latest price' (unknown state / info failed), or 'latest available: <date>'."""
    if frame.empty:
        return ""
    last_day = frame.index[-1].date()
    tz_name = (info or {}).get("exchangeTimezoneName") or "America/New_York"
    try:
        tz = ZoneInfo(str(tz_name))
    except Exception:
        tz = ET
    today_exch = _now_utc().astimezone(tz).date()
    if last_day == today_exch:
        if info_failed:
            return f"latest price · {last_day}"
        state = str((info or {}).get("marketState") or "").strip().upper()
        if state == "REGULAR":
            return f"price now · {last_day}"
        if state in _CLOSED_STATES:
            return f"close · {last_day}"
        return f"latest price · {last_day}"
    return f"latest available: {last_day}"


def _save_good(symbol: str, section: str, updated: str, value) -> None:
    with _LOCK:
        _touch_symbol_locked(symbol)
        _LAST_GOOD[(symbol, section)] = (updated, value)


def _get_good(symbol: str, section: str):
    with _LOCK:
        return _LAST_GOOD.get((symbol, section))


def clear_symbol(symbol: str) -> None:
    """Clear cached entries ONLY for `symbol` (plus any failed market/sector funds), keeping
    other stocks' caches and last-good fallbacks intact."""
    sym = _canon(symbol)
    _clear_yf_lru()
    with _LOCK:
        core_hit = _CORE_CACHE.pop(sym, None)
        _DETAILS_CACHE.pop(sym, None)
        _SNAPSHOT_CACHE.pop(sym, None)
        sector = core_hit[1].get("sector") if core_hit else None
        # Refresh any failed fund entry (SPY/QQQ/DIA/sector) when user clicks "Try again"
        for fk in list(_FUND_CACHE.keys()):
            if not _FUND_CACHE[fk][2] or (sector and fk == sector and not _FUND_CACHE[fk][2]):
                _FUND_CACHE.pop(fk, None)


def fetch_core(symbol: str, *, with_funds: bool = False) -> dict:
    """Stage 1: fetch history and quote/info (plus SPY/QQQ/DIA if `with_funds=True`) in parallel
    (<= 4 workers, bounded by CORE_DEADLINE, no Streamlit calls)."""
    sym = _canon(symbol)
    now_utc = _now_utc()
    now_ts = now_utc.timestamp()
    deadline = time.monotonic() + CORE_DEADLINE

    cached = None
    with _LOCK:
        hit = _CORE_CACHE.get(sym)
        if hit and now_ts < hit[0]:
            cached = dict(hit[1])
            _touch_symbol_locked(sym)

    if cached is not None:
        if with_funds:
            mf, mfq, mf_failed = _load_market_funds(deadline)
            cached["funds"] = mf
            cached["fund_quotes"] = mfq
            cached["market_failed"] = mf_failed
            if mf_failed:
                failures = dict(cached.get("failures") or {})
                failures["market"] = True
                cached["failures"] = failures
                fetched_dt = datetime.fromtimestamp(float(cached.get("fetched_at") or now_ts), tz=timezone.utc)
                fail_exp = _cap_expiry(fetched_dt, FAIL_TTL)
                cached["cache_ttl"] = min(int(cached.get("cache_ttl") or FULL_TTL), FAIL_TTL)
                with _LOCK:
                    old = _CORE_CACHE.get(sym)
                    if old:
                        clamped = min(old[0], fail_exp)
                        cached["expires_at"] = clamped
                        _CORE_CACHE[sym] = (clamped, cached)
        return cached

    updated = now_utc.astimezone(ET).strftime("%Y-%m-%d %H:%M ET")
    stock, ticker_ok, ticker_nf = _make_ticker(sym)
    failures: dict[str, bool] = {}
    market_funds: dict[str, pd.Series] = {}
    market_fund_quotes: dict[str, dict] = {}
    market_failed: list[str] = []
    hist_nf = ticker_nf
    info_nf = ticker_nf

    if stock is None:
        raw_hist, hist_ok = pd.DataFrame(), ticker_ok
        info, info_ok = {}, ticker_ok
        if with_funds:
            market_funds, market_fund_quotes, market_failed = _load_market_funds(deadline)
    else:
        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        try:
            f_hist = pool.submit(
                _fetch_member, stock, "history", pd.DataFrame, pd.DataFrame(),
                symbol=sym, call=True, kwargs={"period": "2y", "interval": "1d", "auto_adjust": False},
                deadline=deadline,
            )
            f_info = pool.submit(_fetch_member, stock, "info", dict, {}, symbol=sym, deadline=deadline)
            fund_futs = ({k: pool.submit(_fund_fetch_full, k, deadline=deadline) for k in ("SPY", "QQQ", "DIA")}
                         if with_funds else {})
            all_futs = [f_hist, f_info, *fund_futs.values()]
            done, not_done = wait(all_futs, timeout=max(0.0, deadline - time.monotonic()))
            for f in not_done:
                f.cancel()

            if f_hist in done and not f_hist.cancelled():
                raw_hist, hist_ok, hist_nf = f_hist.result()
            else:
                raw_hist, hist_ok, hist_nf = pd.DataFrame(), False, False

            if f_info in done and not f_info.cancelled():
                info_raw, info_ok, info_nf = f_info.result()
                info = dict(info_raw)
            else:
                info, info_ok, info_nf = {}, False, False

            for k, f in fund_futs.items():
                if f in done and not f.cancelled():
                    try:
                        s, ok_f, q_f = f.result()
                        market_funds[k] = s
                        market_fund_quotes[k] = q_f
                        if not ok_f:
                            market_failed.append(k)
                    except Exception:
                        market_funds[k] = pd.Series(dtype=float)
                        market_fund_quotes[k] = {}
                        market_failed.append(k)
                else:
                    market_funds[k] = pd.Series(dtype=float)
                    market_fund_quotes[k] = {}
                    market_failed.append(k)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # Empty info dict on a stock that HAS price history -> treat as transient Yahoo failure and retry with fresh Ticker
        if info_ok and not info and not raw_hist.empty and _has_member(stock, "info") and time.monotonic() < deadline:
            info_raw2, info_ok, info_nf = _fetch_member(
                stock, "info", dict, {}, symbol=sym, treat_empty_as_fail=True, deadline=deadline
            )
            info = dict(info_raw2)

    if not hist_ok:
        failures["history"] = True
    if not info_ok:
        failures["info"] = True
    if market_failed:
        failures["market"] = True

    quote_source = "Yahoo Finance"
    quote_dict = _quote_from_info(info)
    if hist_ok and stock is not None:
        meta_q = _quote_from_history_metadata(stock)
        for k, v in meta_q.items():
            if v is not None and quote_dict.get(k) is None:
                quote_dict[k] = v
    if calc.number(quote_dict.get("price")) is None and stock is not None and hist_ok and time.monotonic() < deadline:
        fi_q = _quote_from_fast_info(stock)
        if calc.number(fi_q.get("price")) is not None:
            quote_dict.update({k: v for k, v in fi_q.items() if v is not None})

    # Point 6: NEVER build a fake 1-session frame from `info` when `history` failed!
    if failures.get("history"):
        frame = pd.DataFrame()
    else:
        before_clean = calc.prices(raw_hist)
        frame = calc.merge_quote_bar(raw_hist, quote_dict, now_utc=now_utc)
        if len(frame) > len(before_clean) or (
            not frame.empty and not before_clean.empty and frame.index[-1] == before_clean.index[-1]
            and calc.trailing_empty_day(raw_hist) is not None
        ):
            quote_dict["merged"] = True

    if not calc.label(info.get("sector")) or (frame.empty and not failures.get("history")):
        rows = fmp("profile", sym)
        if rows:
            quote_source += " / FMP"
            for dest, key in (("longName", "companyName"), ("sector", "sector"),
                              ("currency", "currency"), ("regularMarketPrice", "price")):
                if not info.get(dest):
                    info[dest] = rows[0].get(key)
            quote_dict = _quote_from_info(info)
            if frame.empty and not failures.get("history"):
                frame = calc.merge_quote_bar(raw_hist, quote_dict, now_utc=now_utc)

    fresh_info = dict(info)
    has_identity = any(info.get(k) for k in ("regularMarketPrice", "longName", "shortName", "quoteType",
                                             "regularMarketPreviousClose", "earningsGrowth", "targetMeanPrice"))
    # Point 1: "not found" ONLY when Yahoo explicitly confirmed 404 Not Found (or offline LookupError)!
    not_found = (
        frame.empty and not has_identity
        and not failures.get("history") and not failures.get("info")
        and bool(ticker_nf or hist_nf or info_nf)
    )

    section_times: dict[str, str] = {}
    if failures.get("history"):
        prev = _get_good(sym, "frame")
        if prev is not None:
            section_times["frame"], frame = prev
    elif not frame.empty:
        _save_good(sym, "frame", updated, frame)

    if failures.get("info"):
        prev_info = _get_good(sym, "info")
        if prev_info is not None:
            section_times["info"], info = prev_info[0], dict(prev_info[1])
            # Keep fresh quote_dict from today's history_metadata/fast_info; never overwrite with stale saved info!
            if not quote_dict.get("tz") and info.get("exchangeTimezoneName"):
                quote_dict["tz"] = info["exchangeTimezoneName"]
    elif info:
        _save_good(sym, "info", updated, dict(info))

    info_failed = bool(failures.get("info"))
    price_label = _price_label(frame, info, info_failed=info_failed)
    state_up = "" if info_failed else str((info or {}).get("marketState") or "").strip().upper()
    tz_name = str(quote_dict.get("tz") or (info or {}).get("exchangeTimezoneName") or "America/New_York")
    non_us_weekday = _is_non_us_exchange(sym, info) and _is_weekday_now(now_utc, tz_name)
    is_live_session = (
        (state_up == "REGULAR")
        or price_label.startswith(("price now", "latest price"))
        or non_us_weekday
    )
    base_ttl = FAIL_TTL if failures else (LIVE_PRICE_TTL if is_live_session else FULL_TTL)
    expires_at = _cap_expiry(now_utc, base_ttl)
    core_ttl = max(0, int(round(expires_at - now_ts)))

    sector = FUNDS.get(str(info.get("sector")).lower())
    core = {
        "symbol": sym,
        "stock_obj": stock,
        "frame": frame,
        "info": info,
        "fresh_info": fresh_info,
        "quote": quote_dict,
        "currency": calc.currency(sym, info.get("currency")),
        "quote_source": quote_source,
        "price_label": price_label,
        "sector": sector,
        "is_fund": calc.is_fund(info),
        "not_found": not_found,
        "funds": market_funds,
        "fund_quotes": market_fund_quotes,
        "market_failed": market_failed,
        "failures": failures,
        "section_times": section_times,
        "updated": updated,
        "fetched_at": now_ts,
        "cache_ttl": core_ttl,
        "expires_at": expires_at,
    }
    with _LOCK:
        _touch_symbol_locked(sym)
        _CORE_CACHE[sym] = (expires_at, core)
    return core


def fetch_details(symbol: str, core: dict, *, with_sector: bool = False) -> dict:
    """Stage 2: fetch balance sheet (negative equity), optional income stmt (zero-check only),
    price targets, earnings, insiders, news, and sector fund in parallel (<= 4 workers, DETAILS_DEADLINE)."""
    sym = _canon(symbol)
    now_utc = _now_utc()
    now_ts = now_utc.timestamp()
    core_t0 = float(core.get("fetched_at") or now_ts)
    core_t0_dt = datetime.fromtimestamp(core_t0, tz=timezone.utc)
    deadline = time.monotonic() + DETAILS_DEADLINE

    cached = None
    hit_exp = 0.0
    with _LOCK:
        hit = _DETAILS_CACHE.get(sym)
        if hit and now_ts < hit[0]:
            hit_exp = hit[0]
            cached = dict(hit[1])
            _touch_symbol_locked(sym)

    if cached is not None:
        if core.get("funds"):
            merged_funds = dict(cached.get("funds") or {})
            merged_funds.update(core["funds"])
            cached["funds"] = merged_funds
        sector = core.get("sector")
        if with_sector and sector and sector not in cached.get("funds", {}):
            # Fetch sector fund strictly OUTSIDE _LOCK so _LOCK is never re-entered or held across network I/O
            sec_s, sec_ok, _sec_q = _fund_fetch_full(sector, deadline=deadline)
            funds_all = dict(cached.get("funds") or {})
            funds_all[sector] = sec_s
            cached["funds"] = funds_all
            new_exp = hit_exp
            if not sec_ok:
                fl = dict(cached.get("failures") or {})
                fl["sector_fund"] = True
                cached["failures"] = fl
                cached["cache_ttl"] = min(int(cached.get("cache_ttl") or FULL_TTL), FAIL_TTL)
                new_exp = min(hit_exp, _cap_expiry(core_t0_dt, FAIL_TTL))
                cached["expires_at"] = new_exp
            with _LOCK:
                if sym in _DETAILS_CACHE:
                    _DETAILS_CACHE[sym] = (new_exp, cached)
                if not sec_ok and sym in _CORE_CACHE:
                    old_core_exp, old_core = _CORE_CACHE[sym]
                    clamped = min(old_core_exp, new_exp)
                    old_core["cache_ttl"] = min(int(old_core.get("cache_ttl") or FULL_TTL), FAIL_TTL)
                    old_core["expires_at"] = clamped
                    _CORE_CACHE[sym] = (clamped, old_core)
        return cached

    updated = core["updated"]
    fresh_info = dict(core.get("fresh_info") if "fresh_info" in core else core["info"])
    stock = core["stock_obj"] if "stock_obj" in core else (None if core.get("not_found") else _make_ticker(sym)[0])
    sector = core.get("sector")
    is_fund = bool(core.get("is_fund"))
    not_found = bool(core.get("not_found"))
    failures = dict(core.get("failures") or {})
    section_times = dict(core.get("section_times") or {})
    today_et = _now_utc().astimezone(ET).date()

    # Only fetch quarterly_income_stmt when `info` gave an exact 0.0 for growth/margin (Point 3 + Point 7)
    need_zero_check = any(calc.number(fresh_info.get(k)) == 0.0 for k in _ZERO_CHECK_KEYS)

    def load_statements():
        if is_fund or not_found or stock is None:
            return pd.DataFrame(), pd.DataFrame(), True, True
        bs, bs_ok, _ = _fetch_member(
            stock, "quarterly_balance_sheet", pd.DataFrame, pd.DataFrame(),
            symbol=sym, allow_no_fundamentals=True, deadline=deadline,
        )
        if need_zero_check:
            inc, inc_ok, _ = _fetch_member(
                stock, "quarterly_income_stmt", pd.DataFrame, pd.DataFrame(),
                symbol=sym, allow_no_fundamentals=True, deadline=deadline,
            )
        else:
            inc, inc_ok = pd.DataFrame(), True
        return inc, bs, inc_ok, bs_ok

    def load_targets():
        if is_fund or not_found:
            return ([None, None, None], "Yahoo Finance", True)
        return _targets_with_status(stock, sym, fresh_info, deadline=deadline)

    def load_results():
        if is_fund or not_found:
            return ([], None, "Quarter ends", "Yahoo Finance", True)
        return _results_with_status(stock, sym, today_et, deadline=deadline)

    def load_insiders_news_sector():
        ins_df, ins_ok = (pd.DataFrame(), True)
        if not is_fund and not not_found and stock is not None:
            ins_df, ins_ok, _ = _fetch_member(
                stock, "insider_transactions", pd.DataFrame, pd.DataFrame(),
                symbol=sym, allow_no_fundamentals=True, deadline=deadline,
            )
        news_raw, news_ok = (([], True) if (not_found or stock is None)
                             else _fetch_member(stock, "news", list, [], symbol=sym, deadline=deadline)[:2])
        if with_sector and sector:
            sec_series, sec_ok = _fund_fetch(sector, deadline=deadline)
        else:
            sec_series, sec_ok = pd.Series(dtype=float), True
        return ins_df, ins_ok, news_raw, news_ok, sec_series, sec_ok

    pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    try:
        f_stmt = pool.submit(load_statements)
        f_tgt = pool.submit(load_targets)
        f_res = pool.submit(load_results)
        f_ins = pool.submit(load_insiders_news_sector)
        done, not_done = wait([f_stmt, f_tgt, f_res, f_ins], timeout=max(0.0, deadline - time.monotonic()))
        for f in not_done:
            f.cancel()

        if f_stmt in done and not f_stmt.cancelled():
            inc_df, bs_df, inc_ok, bs_ok = f_stmt.result()
        else:
            inc_df, bs_df, inc_ok, bs_ok = pd.DataFrame(), pd.DataFrame(), False, False

        if f_tgt in done and not f_tgt.cancelled():
            tgt_prices, tgt_src, tgt_ok = f_tgt.result()
        else:
            tgt_prices, tgt_src, tgt_ok = [None, None, None], "Yahoo Finance", False

        if f_res in done and not f_res.cancelled():
            past_r, up_r, basis_r, src_r, res_ok = f_res.result()
            reports = (past_r, up_r, basis_r, src_r)
        else:
            reports, res_ok = ([], None, "Quarter ends", "Yahoo Finance"), False

        if f_ins in done and not f_ins.cancelled():
            ins_df, ins_ok, news_raw, news_ok, sec_series, sec_ok = f_ins.result()
        else:
            ins_df, ins_ok, news_raw, news_ok, sec_series, sec_ok = (
                pd.DataFrame(), False, [], False, pd.Series(dtype=float), not bool(with_sector and sector)
            )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # Point 7 + Point 3: finances ONLY from `info` (no statement fallback for growth/margins);
    # exact 0.0 rejected as unusable unless statements confirm it; balance sheet ONLY for negative equity.
    equity_neg = calc.is_equity_negative(bs_df)
    info_debt = calc.number(fresh_info.get("debtToEquity"))
    debt_ratio = None if equity_neg else (info_debt / 100.0 if info_debt is not None else None)
    unusable: set[str] = set()
    finances: dict[str, object] = {"debt_to_equity": debt_ratio, "equity_negative": equity_neg, "unusable": unusable}
    for key in _ZERO_CHECK_KEYS:
        val = calc.number(fresh_info.get(key))
        if val == 0.0 and not calc.confirm_zero_metric(key, inc_df):
            unusable.add(key)
            val = None
        finances[key] = val

    if not bs_ok:
        failures["balance_sheet"] = True
    if not inc_ok and need_zero_check:
        failures["income_stmt"] = True

    if failures.get("info"):
        failures["finances"] = True
        prev_fin = _get_good(sym, "finances")
        if prev_fin is not None:
            section_times["finances"], finances = prev_fin[0], dict(prev_fin[1])
    elif any(finances[k] is not None for k in (*_ZERO_CHECK_KEYS, "debt_to_equity")) or equity_neg:
        _save_good(sym, "finances", updated, dict(finances))

    # Point 7: Analysts ONLY from `info` + `analyst_price_targets` (no `recommendations` fallback)
    rating = calc.number(fresh_info.get("recommendationMean"))
    if rating is not None and not 1 <= rating <= 5:
        rating = None
    an_count = calc.number(fresh_info.get("numberOfAnalystOpinions"))
    analysts = {"rating": rating, "count": an_count, "targets": tgt_prices, "source": tgt_src}
    an_failed = bool(failures.get("info")) or (not tgt_ok)
    if an_failed:
        failures["analysts"] = True
        prev_an = _get_good(sym, "analysts")
        if prev_an is not None:
            section_times["analysts"], analysts = prev_an[0], dict(prev_an[1])
    elif rating is not None or an_count is not None or any(tgt_prices):
        _save_good(sym, "analysts", updated, dict(analysts))

    # Insiders
    trades = calc.insider_trades(ins_df)
    if not ins_ok:
        failures["insiders"] = True
        prev_ins = _get_good(sym, "insiders")
        if prev_ins is not None:
            section_times["insiders"], trades = prev_ins[0], list(prev_ins[1])
    elif trades:
        _save_good(sym, "insiders", updated, list(trades))

    # Results (calendar + earnings_history + earnings_dates all counted!)
    if not res_ok:
        failures["results"] = True
        prev_res = _get_good(sym, "results")
        if prev_res is not None:
            section_times["results"], reports = prev_res
    elif reports[0] or reports[1]:
        _save_good(sym, "results", updated, reports)

    # Headlines (no advice-word filter)
    news = headlines(news_raw)
    news_source = "Yahoo Finance"
    if not news and not not_found:
        news = headlines(fmp("news/stock", sym))
        if news:
            news_source = "FMP"
    if not news_ok and not news:
        failures["news"] = True
        prev_news = _get_good(sym, "news")
        if prev_news is not None:
            section_times["news"], news = prev_news[0], list(prev_news[1])
    elif news:
        _save_good(sym, "news", updated, list(news))

    # Sector fund failure counted
    funds_all = dict(core.get("funds") or {})
    if with_sector and sector:
        funds_all[sector] = sec_series
        if not sec_ok:
            failures["sector_fund"] = True

    # Point 2: total cache window <= 2 min (120 s from core_t0) and never past next 09:30 ET open!
    if failures:
        expires_at = _cap_expiry(core_t0_dt, FAIL_TTL)
        cache_ttl = max(0, int(round(expires_at - core_t0)))
    else:
        expires_at = float(core.get("expires_at") or _cap_expiry(core_t0_dt, FULL_TTL))
        cache_ttl = int(core.get("cache_ttl") or FULL_TTL)

    details = {
        "finances": finances,
        "analysts": analysts,
        "estimates": (analysts["targets"], analysts["source"]),
        "trades": trades,
        "reports": reports,
        "news": news,
        "news_source": news_source,
        "funds": funds_all,
        "failures": failures,
        "section_times": section_times,
        "cache_ttl": cache_ttl,
        "expires_at": expires_at,
    }
    with _LOCK:
        _touch_symbol_locked(sym)
        _DETAILS_CACHE[sym] = (expires_at, details)
        # Clamp core cache expiry too so core + details never exceed 2 minutes combined on failure!
        if failures and sym in _CORE_CACHE:
            old_exp, old_core = _CORE_CACHE[sym]
            clamped = min(old_exp, expires_at)
            old_core["cache_ttl"] = min(int(old_core.get("cache_ttl") or FULL_TTL), FAIL_TTL)
            old_core["expires_at"] = clamped
            _CORE_CACHE[sym] = (clamped, old_core)
    return details


def _snapshot_impl(symbol: str) -> dict:
    """Combined snapshot (Stage 1 + Stage 2), cached <= 2 min on failure, <= 5 min live, 60 min closed,
    and never kept past the next 09:30 ET weekday open."""
    sym = _canon(symbol)
    now_utc = _now_utc()
    now_ts = now_utc.timestamp()
    with _LOCK:
        hit = _SNAPSHOT_CACHE.get(sym)
        if hit and now_ts < hit[0]:
            _touch_symbol_locked(sym)
            return hit[1]
    core = fetch_core(sym, with_funds=False)
    details = fetch_details(sym, core, with_sector=False)
    snap = {k: v for k, v in core.items() if k not in ("stock_obj", "fresh_info")}
    snap.update(details)
    default_exp = _cap_expiry(now_utc, FULL_TTL)
    expires_at = min(float(core.get("expires_at") or default_exp),
                     float(details.get("expires_at") or default_exp))
    with _LOCK:
        _touch_symbol_locked(sym)
        _SNAPSHOT_CACHE[sym] = (expires_at, snap)
    return snap


def _clear_snapshots():
    _clear_yf_lru()
    with _LOCK:
        _SYMBOL_ORDER.clear()
        _CORE_CACHE.clear()
        _DETAILS_CACHE.clear()
        _SNAPSHOT_CACHE.clear()
        _LAST_GOOD.clear()


snapshot = _snapshot_impl
snapshot.clear = _clear_snapshots  # type: ignore[attr-defined]
