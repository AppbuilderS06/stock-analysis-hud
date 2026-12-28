"""Optional manual refresh of offline captures. Never run from tests."""

import json
from pathlib import Path

import data


def capture(symbol):
    stock = data.yf.Ticker(symbol)
    frame = data.history(stock)
    if frame.empty:
        raise ValueError(f"No prices for {symbol}")
    insider = stock.insider_transactions
    if insider.empty:
        raise ValueError(f"No insider rows for {symbol}")
    reports = stock.earnings_history.rename_axis("period").reset_index()
    keys = ("longName", "shortName", "sector", "currency", "revenueGrowth", "earningsGrowth",
            "grossMargins", "operatingMargins", "profitMargins", "debtToEquity", "recommendationMean",
            "numberOfAnalystOpinions", "targetLowPrice", "targetMeanPrice", "targetHighPrice")
    info = stock.info
    meta = {"info": {k: info.get(k) for k in keys}, "calendar": stock.calendar,
            "news": [{"title": t, "link": url} for t, url in data.headlines(stock.news)],
            "earnings": reports.to_dict("records")}
    folder = Path(__file__).parent / "tests" / "fixtures"
    prefix = symbol.replace(".", "_").replace("-", "_")
    frame.to_csv(folder / f"{prefix}_df.csv")
    insider.to_csv(folder / f"{prefix}_insider.csv")
    (folder / f"{prefix}_meta.json").write_text(json.dumps(meta, default=str, indent=2), encoding="utf-8")


if __name__ == "__main__":
    for name in ("AAPL", "BRK-B", "NVDA", "PLTR", "RY.TO"):
        capture(name)
