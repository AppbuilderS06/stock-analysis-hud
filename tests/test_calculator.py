"""Tests for the pure support and resistance calculation."""

import pandas as pd
import pytest

from calc import swing_levels


def flat(n=110):
    return pd.DataFrame({"High": 101., "Low": 99., "Close": 100.},
                        index=pd.bdate_range("2025-01-01", periods=n))


def test_confirm_both_sides_and_limit_count():
    frame = flat()
    frame.iloc[[4, 15, 26, 37, 48], 0] = [101.1, 110, 106, 108, 102]
    frame.iloc[[59, 70, 81, 92, 105], 1] = [98, 92, 94, 90, 98.9]
    before = frame.copy()
    below, above = swing_levels(frame, 2)
    assert [p for p, _ in below] == [98, 94, 92]
    assert [p for p, _ in above] == [102, 106, 108]
    assert above[0][1] == [frame.index[48].date()]
    pd.testing.assert_frame_equal(frame, before)


def test_exactly_five_and_no_ties():
    frame = flat(11)
    frame.iloc[5, :2] = [105, 95]
    below, above = swing_levels(frame, 2)
    assert below[0][0] == 95 and above[0][0] == 105
    frame.iloc[0, 0] = 105
    frame.iloc[-1, 1] = 94
    assert swing_levels(frame, 2) == ([], [])


def test_merge_boundary_and_all_dates():
    frame = flat()
    frame.iloc[[10, 30, 50, 70], 0] = [106, 105, 105.75, 106.01]
    _, above = swing_levels(frame, 2)
    assert above == [(105, [frame.index[i].date() for i in (10, 30, 50)]),
                     (106.01, [frame.index[70].date()])]


def test_only_last_252_sessions_and_side_from_close():
    frame = flat(300)
    frame.iloc[[30, 52, 70, 90], 0] = [112, 113, 114, 115]
    frame.iloc[-1, 2] = 115
    below, above = swing_levels(frame, 1)
    assert below == [(114, [frame.index[70].date()])] and not above


@pytest.mark.parametrize("atr", [None, float("nan"), -1])
def test_missing_range(atr):
    assert swing_levels(flat(), atr) == ([], [])
