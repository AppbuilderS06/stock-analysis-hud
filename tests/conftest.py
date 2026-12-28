"""Offline provider doubles for the captured March 2026 listings."""

import json
from datetime import date
from pathlib import Path
import re
from types import SimpleNamespace

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import data

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOLS = ("AAPL", "BRK-B", "NVDA", "PLTR", "RY.TO")


def fixture_stock(symbol):
    prefix = symbol.replace("-", "_").replace(".", "_")
    meta = json.loads((FIXTURES / f"{prefix}_meta.json").read_text(encoding="utf-8"))
    info = meta["info"]
    # Captures store debt as a multiple. Yahoo's info feed supplies a percentage.
    if "df_rows" in meta and "debtToEquity" in info:
        info["debtToEquity"] *= 100
    dates = re.findall(r"'Earnings Date': \[datetime.date\((\d+), (\d+), (\d+)\)", str(meta["calendar"]))
    calendar = {"Earnings Date": [date(*map(int, parts)) for parts in dates]} if dates else meta["calendar"]
    raw = pd.read_csv(FIXTURES / f"{prefix}_df.csv", index_col=0)
    return SimpleNamespace(info=info, news=meta["news"], calendar=calendar,
                           history=lambda **kwargs: raw[["High", "Low", "Close"]],
                           insider_transactions=pd.read_csv(FIXTURES / f"{prefix}_insider.csv"),
                           earnings_history=pd.DataFrame(meta.get("earnings", [])))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.setattr(data.requests, "get", lambda *a, **kw: pytest.fail("Unexpected HTTP request"))
    data.snapshot.clear()
    data.fund.clear()
    calls = []
    stocks = {}

    def lookup(symbol):
        calls.append(symbol)
        if symbol not in stocks:
            # No fund captures exist. Reuse local prices for the comparison lines.
            proxy = {"SPY": "AAPL", "DIA": "BRK-B", "QQQ": "NVDA", "XLK": "PLTR", "XLF": "RY.TO"}
            name = proxy.get(symbol, symbol)
            if name not in SYMBOLS:
                raise LookupError(symbol)
            stocks[symbol] = fixture_stock(name)
        return stocks[symbol]

    monkeypatch.setattr(data.yf, "Ticker", lookup)
    yield SimpleNamespace(stocks=stocks, calls=calls)
    data.snapshot.clear()
    data.fund.clear()


@pytest.fixture
def screen():
    return AppTest.from_file(str(FIXTURES.parents[1] / "app.py"), default_timeout=20)


def rendered(screen):
    assert not screen.exception, [error.message for error in screen.exception]
    return "\n".join(item.value for item in screen.markdown[1:])
