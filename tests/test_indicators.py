import math

import numpy as np
import pandas as pd
import pytest

import calc


def bars(n):
    close = np.arange(1., n + 1)
    return pd.DataFrame({"High": close + 1, "Low": close - 1, "Close": close},
                        index=pd.bdate_range("2024-01-01", periods=n))


def test_ma_ordering_in_uptrend():
    frame = calc.indicators(bars(300))
    assert len(frame) == 300
    assert frame.MA200.first_valid_index() == frame.index[199]
    assert frame.MA50.iloc[-1] == 275.5 and frame.MA200.iloc[-1] == 200.5
    assert calc.trend(frame.iloc[-1]).startswith("Uptrend")


def test_atr_warmup_gap_and_wilder_smoothing():
    raw = bars(15)
    raw.iloc[-2:] += 14
    atr = calc.indicators(raw).ATR
    assert atr.iloc[:13].isna().all()
    assert atr.iloc[13] == 3
    assert atr.iloc[14] == pytest.approx((13 * 3 + 2) / 14)


def test_missing_range_does_not_erase_prices():
    raw = bars(25)
    raw.iloc[-5, 0] = np.nan
    frame = calc.indicators(raw)
    assert pd.isna(frame.ATR.iloc[-1]) and frame.Close.iloc[-1] == 25


def test_volatility_needs_full_window():
    series = bars(31).Close
    assert calc.volatility(series, 30) == pytest.approx(np.diff(np.log(series)).std(ddof=1) * math.sqrt(252))
    assert calc.volatility(series, 90) is None


def test_returns_match_dates_and_include_first_session():
    prices = pd.Series([100., 101., 105., 106., 108., 110.], index=pd.to_datetime(
        ["2024-01-08", "2024-12-09", "2024-12-31", "2025-01-02", "2025-01-08", "2025-01-09"]))
    end, rows = calc.strength(prices, prices.iloc[:-1], pd.Series(dtype=float))
    values = dict(rows)
    assert str(end) == "2025-01-08"
    assert values["1 year"]["stock"] == pytest.approx(.08)
    assert values["Year to date"]["stock"] == pytest.approx(108 / 105 - 1)
    assert values["Quarter to date"] == values["Year to date"]
    assert "sector" not in values["1 week"]


def test_no_shortened_year_or_fake_flat_day():
    prices = bars(50).Close
    _, rows = calc.strength(prices, prices, prices)
    assert not dict(rows)["1 year"]
    assert calc.change(1, None) == (None, None)
    assert calc.change(10, 10) == (0, 0)


def test_local_dates_across_time_zones():
    raw = bars(2)
    raw.index = ["2026-04-02 00:00:00+11:00", "2026-04-07 00:00:00+10:00"]
    assert list(calc.prices(raw).index.strftime("%Y-%m-%d")) == ["2026-04-02", "2026-04-07"]
