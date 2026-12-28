# Stock HUD

A phone-friendly Streamlit page for one stock at a time. Information only.
Quotes can be delayed. Expected results dates and analyst estimates can change.

## Run

Use Python 3.11 or later with the packages in `requirements.txt`. From `hud/`
in this workspace, run the following in PowerShell.

```powershell
..\.hudvenv\Scripts\python.exe -m streamlit run app.py
```

Open [AEM](http://localhost:8501/?t=AEM) or enter a symbol and press Enter.
The address follows the displayed stock. Examples include `RY.TO`, `ABC.V`,
`BHP.AX` and `BRK.B`. Symbols accept up to 15 letters, digits, dots, dashes,
equals signs or carets.

Yahoo Finance supplies daily prices and company data. No key is required.
If the process already has an `FMP_API_KEY` environment variable, Financial
Modeling Prep can fill gaps in company profiles, results, targets and news.
Results are cached for 60 minutes. Updated shows the stock fetch time in
Eastern Time. Session dates follow the exchange.

## Reading the numbers

- The chart shows daily closes for one year. Earlier data warms up the
  50- and 200-session simple averages. Their order relative to price
  describes the trend.
- The last 252 sessions supply turning points. A high must exceed all five
  highs on either side. Lows follow the reverse rule. Starting nearest the
  close, each level absorbs points within half the latest 14-session
  average true range. The displayed price is the nearest actual pivot.
  Dates include every grouped point. Points at the close are excluded.
- True range includes gaps from the previous close. Wilder smoothing starts
  with the first 14 ranges. Volatility uses the standard deviation of daily
  log returns multiplied by the square root of 252.
- Relative strength compares price returns on shared dates in local
  currencies, excluding dividends and exchange-rate changes. Quarter and
  year to date start at the last shared close before the period.
- Earnings compare reported per-share profit with the estimate. Only
  explicitly identified insider purchases and sales appear.

## Offline tests

```powershell
..\.hudvenv\Scripts\python.exe -m pytest tests -q
```

The five captured listings run through Streamlit AppTest. Tests reuse local
prices as stand-ins for missing fund histories. Synthetic cases cover results,
source failures and short histories. Tests make no provider calls.
