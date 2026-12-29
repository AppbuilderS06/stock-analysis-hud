"""Regression checks on the actual rendered screen."""

import re
from types import SimpleNamespace

import pytest

from conftest import SYMBOLS, fixture_stock, rendered


@pytest.mark.parametrize(("symbol", "quote"), list(zip(SYMBOLS, ("249.94 USD", "484.47 USD", "180.40 USD",
                                                              "152.77 USD", "222.95 CAD"))))
def test_listing(screen, symbol, quote):
    screen.query_params["t"] = symbol
    page = rendered(screen.run())
    assert quote in page and "2026-03-18" in page
    assert re.search(r"Updated \d{4}-\d\d-\d\d \d\d:\d\d ET", page)
    assert len(screen.get("plotly_chart")) == 1
    assert all(term in page for term in ("50-day", "200-day", "SPY", "QQQ", "DIA", "Support",
                                          "Resistance", "Analysts · information only", "href=", "ATR"))
    # Headlines may carry news titles containing words like "buy"/"invest"; our own copy must not
    without_headlines = re.sub(r"<section><h2>Headlines</h2>.*?</section>", "", page, flags=re.S)
    assert not re.search(r"\b(unknown|nan)\b", page, re.I)
    assert not re.search(r"\b(buy|avoid|invest)\b", without_headlines, re.I)
    if symbol == "PLTR":
        assert "251.6%" in page
    if symbol == "RY.TO":
        assert "3.92" in page and "Bibic" in page and "XLF" in page


@pytest.mark.parametrize("days", [1, 12, 60, 199])
def test_young_listing(days, screen, offline):
    stock = fixture_stock("AAPL")
    prices = stock.history().tail(days)
    offline.stocks["NEW.AX"] = SimpleNamespace(history=lambda **kw: prices)
    screen.query_params["t"] = "NEW.AX"
    page = rendered(screen.run())
    assert "249.94 AUD" in page and "not available" in page
    assert len(screen.get("plotly_chart")) == 1
    assert "Unknown" not in page


def test_failed_history_and_news(screen, offline):
    def broken(**kw):
        raise TimeoutError

    offline.stocks["XYZ"] = SimpleNamespace(history=broken, news=None,
        info={"longName": "Unknown", "regularMarketPrice": 105, "regularMarketPreviousClose": 100,
              "earningsGrowth": .7, "targetMeanPrice": 123.5})
    screen.query_params["t"] = "XYZ"
    page = rendered(screen.run())
    assert all(value in page for value in ("105.00", "+5.00%", "70.0%", "123.50", "not available"))
    assert "Unknown" not in page


def test_every_source_empty(screen, offline):
    offline.stocks.update(dict.fromkeys(("NONE", "SPY", "QQQ", "DIA"), SimpleNamespace()))
    screen.query_params["t"] = "NONE"
    page = rendered(screen.run())
    assert "not available" in page and "0.00" not in page


def test_safe_text(screen, offline):
    offline.stocks["ABC.V"] = SimpleNamespace(info={"longName": "<img src=x>"},
        news=[{"title": "<b>Update</b>", "link": "https://example.org/"}])
    screen.query_params["t"] = "ABC.V"
    page = rendered(screen.run())
    assert "&lt;img" in page and "&lt;b&gt;" in page and "CAD" in page
