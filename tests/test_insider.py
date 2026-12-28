import pandas as pd
import pytest

from calc import insider_trades


@pytest.mark.parametrize(("description", "side"), [
    ("Purchase of shares", "Purchase"), ("Sale of shares", "Sale"), ("SELL", "Sale"),
    ("Disposition in the public market", "Sale"), ("Acquisition in the public market", "Purchase"),
])
def test_classification_even_with_positive_shares(description, side):
    frame = pd.DataFrame([{"Text": description, "Shares": 1000, "Insider": "Owner",
                           "Start Date": "2026-01-15"}])
    day, action, name, count = insider_trades(frame)[0]
    assert (str(day), action, name, count) == ("2026-01-15", side, "Owner", 1000)


@pytest.mark.parametrize("description", ["", "Grant", "Award", "Exercise", "Gift",
                                          "Repurchase", "Acquisition", "Dispose"])
def test_ambiguous_events_are_excluded(description):
    assert not insider_trades(pd.DataFrame([{"Text": description, "Shares": 1000}]))
