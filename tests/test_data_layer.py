from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

import calc
import data


@pytest.mark.parametrize("body", [{"Error Message": "Limit"}, {"message": "Denied"}, None, []])
def test_fmp_errors(monkeypatch, body):
    monkeypatch.setenv("FMP_API_KEY", "offline")
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
    monkeypatch.setattr(data.requests, "get", lambda *args, **kwargs: response)
    assert data.fmp("profile", "ABC") == []


def test_no_key_and_cache(offline):
    first = data.snapshot("NVDA")
    assert data.snapshot("NVDA")["updated"] == first["updated"]
    assert offline.calls == ["NVDA"]
    assert first["news"] and first["trades"]
    assert data.fmp("profile", "ABC") == []


def test_optional_fmp(monkeypatch, offline):
    monkeypatch.setenv("FMP_API_KEY", "offline")

    def get(url, params, timeout):
        assert params["symbol"] == "ABC"
        rows = {"profile": [{"sector": "Technology", "price": 2}],
                "earnings": [{"date": "2024-06-01", "epsActual": 1, "epsEstimated": 0}],
                "price-target-consensus": [{"targetConsensus": 12}]}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: rows.get(url.split("/")[-1]))

    monkeypatch.setattr(data.requests, "get", get)
    snapshot = data.snapshot("ABC")
    assert snapshot["sector"] == "XLK"
    assert snapshot["reports"][0][0][-1] == "Beat"
    assert snapshot["estimates"][0] == [None, 12, None]


def test_four_actual_quarters_in_date_order():
    frame = pd.DataFrame({"epsActual": [1, 2, 3, -1, 0, None], "epsEstimate": [1, None, 3, -2, 1, 2]},
                         index=pd.date_range("2024-01-01", periods=6, freq="QS"))
    reports = calc.earnings(frame, date(2026, 1, 1))
    assert [outcome for _, _, _, outcome in reports] == ["Miss", "Beat", "Met", None]


def test_release_dates_and_stale_calendar():
    stock = SimpleNamespace(calendar={"Earnings Date": [date(2024, 1, 1)]},
        earnings_dates=pd.DataFrame({"Reported EPS": [0.8, None], "EPS Estimate": [1, 2]},
                                    index=pd.to_datetime(["2025-03-01", "2025-06-01"])))
    past, upcoming, basis, _ = data.results(stock, "ABC", date(2025, 4, 1))
    assert upcoming == date(2025, 6, 1)
    assert past[0][-1] == "Miss" and basis == "Report dates"


def test_news_filters_bad_links():
    news = [None, {"title": "Bad", "link": "javascript:alert(1)"},
            {"content": {"title": "Report", "canonicalUrl": {"url": "https://example.org"}}}]
    assert data.headlines(news) == [("Report", "https://example.org")]
