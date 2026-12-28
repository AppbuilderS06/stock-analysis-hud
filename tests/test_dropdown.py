import pytest

import calc
from conftest import rendered


@pytest.mark.parametrize("value", ["AEM", "RY.TO", "ABC.V", "BHP.AX", "BRK-B", "^GSPC", "ES=F",
                                   "123456789012345", "0700.HK"])
def test_symbol(value):
    assert calc.ticker(value.lower()) == value


@pytest.mark.parametrize("value", ["", "a" * 16, "A/B", "<script>", " AEM", "ß", "AEM\n", "X?T"])
def test_bad_symbol(value):
    assert calc.ticker(value) is None


@pytest.mark.parametrize(("symbol", "expected"), [("AAPL", "USD"), ("BRK-B", "USD"),
                                                    ("RY.TO", "CAD"), ("ABC.V", "CAD"),
                                                    ("BHP.AX", "AUD"), ("0700.HK", "HKD"),
                                                    ("VOW.DE", "EUR"), ("VGRO.CN", "CAD")])
def test_currency(symbol, expected):
    assert calc.currency(symbol, None) == expected
    assert calc.currency(symbol, "EUR") == "EUR"


def test_link_and_search(screen, offline):
    screen.query_params["t"] = "aem"
    assert "AEM" in rendered(screen.run())
    assert screen.query_params["t"] == "AEM"
    assert "AEM" in offline.calls
    page = rendered(screen.text_input[0].input("RY.TO").run())
    assert "Royal Bank" in page and screen.query_params["t"] == "RY.TO"
    screen.query_params["t"] = "PLTR"
    assert "Palantir" in rendered(screen.run())
    assert screen.text_input[0].value == "PLTR"


def test_bad_link_never_fetches(screen, offline):
    screen.query_params["t"] = "<bad>"
    rendered(screen.run())
    assert len(screen.info) == 1 and not offline.calls
    assert "AAPL" in rendered(screen.text_input[0].input("AAPL").run())
    rendered(screen.text_input[0].input("1234567890123456").run())
    assert len(screen.info) == 1
    assert "1234567890123456" not in offline.calls
