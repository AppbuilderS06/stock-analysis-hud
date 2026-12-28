from html import escape

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import calc
import data

NA = "not available"
STYLE = """
<style>
.stApp { background:#101b2d; color:#e6edf6; }
.stMainBlockContainer { max-width:760px; padding:3rem 1rem 4rem; }
[data-testid="stHeader"] { background:transparent; }
[data-testid="stTextInput"] label p { color:#c1d1e5; }
.hud { font:16px/1.45 'Segoe UI',sans-serif; font-variant-numeric:tabular-nums;
       overflow-wrap:anywhere; color:#e6edf6; }
.hud section { background:#16253a; padding:14px; border:1px solid #2b415e; border-radius:12px; }
.hud h1, .hud h2 { color:#f3f7fc; padding:0; letter-spacing:-.02em; margin:0; }
.hud h1 { font-size:1.6rem; }
.hud h2 { font-size:1.13rem; }
.hud small { color:#b1c4dc; font-size:.87rem; display:block; margin:4px 0; }
.hud .price { font-size:1.85rem; font-weight:650; line-height:1.3; margin:6px 0; }
.hud .row { display:flex; justify-content:space-between; gap:10px; padding:8px 0;
            border-top:1px solid #2b415e; align-items:baseline; }
.hud .row > * { min-width:0; }
.hud .row > :first-child { flex-shrink:0; max-width:60%; }
.hud .row > a:first-child { max-width:100%; }
.hud .row > :last-child { text-align:right; }
.hud b { color:#eff5ff; font-weight:600; }
.hud .up { color:#7cdaca; }
.hud .down { color:#f8ae9e; }
.hud a { color:#a9d4ff; text-decoration:underline; text-underline-offset:3px; }
.hud .market { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:5px; }
.hud .market > div { background:#1b304c; border-radius:8px; padding:8px; }
.hud .market small { font-size:.8rem; }
.hud .grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:4px;
             text-align:right; font-size:.94rem; padding:7px 0; border-top:1px solid #2b415e; }
.hud .grid > :first-child { text-align:left; }
.hud .grid small { margin:0; }
</style>
"""


def show(html):
    st.markdown(f'<div class="hud">{html}</div>', unsafe_allow_html=True)


def text(value):
    return escape(str(value)) if value is not None else NA


def fmt(value, spec=",.2f"):
    value = calc.number(value)
    return format(value, spec) if value is not None else NA


def signed(value):
    if value is None:
        return NA
    color = "up" if value > 0 else "down" if value < 0 else ""
    return f'<b class="{color}">{value:+.2%}</b>'


def row(name, value):
    return f'<div class="row"><span>{name}</span><span>{value}</span></div>'


def card(title, note, body, source="Yahoo Finance"):
    show(f"<section><h2>{title}</h2><small>{note}</small>{body or NA}"
         f"<small>{source}</small></section>")


def market(funds):
    tiles = ""
    for name in ("SPY", "QQQ", "DIA"):
        series = funds[name]
        price = fmt(series.iloc[-1]) if len(series) else NA
        pct = calc.change(series.iloc[-1], series.iloc[-2])[1] if len(series) > 1 else None
        tiles += f"<div><b>{name}</b><br>{price}<br>{signed(pct)}</div>"
    show(f'<small>US market · day change · USD · Yahoo Finance</small><div class="market">{tiles}</div>')


def quote(symbol, stock, frame):
    info = stock["info"]
    name = calc.label(info.get("longName")) or calc.label(info.get("shortName"))
    currency = text(stock["currency"])
    price = frame.Close.iloc[-1] if len(frame) else info.get("regularMarketPrice")
    previous = frame.Close.iloc[-2] if len(frame) > 1 else info.get("regularMarketPreviousClose")
    amount, pct = calc.change(price, previous)
    date = f" · {frame.index[-1].date()}" if len(frame) else ""
    show(f"<h1>{symbol}</h1><small>{text(name)}</small>"
         f'<div class="price">{fmt(price)} {currency}</div>'
         f"Day change &nbsp; {fmt(amount, '+,.2f')} &nbsp; {signed(pct)}"
         f"<small>{stock['quote_source']}{date} · Updated {stock['updated']}</small>")


def chart(frame, currency):
    if frame.empty:
        show(f"<h2>Daily price</h2>{NA}")
        return
    visible = frame.loc[frame.index[-1] - pd.DateOffset(years=1):]
    show(f"<h2>Daily price · 1 year</h2>{calc.trend(frame.iloc[-1])}"
         f"<small>Lines show closing prices and their averages · {currency} · Yahoo Finance</small>")
    fig = go.Figure()
    for key, name, color in (("Close", "Close", "#7cdaca"), ("MA50", "50 days", "#f2c585"),
                             ("MA200", "200 days", "#97bafa")):
        values = visible[key]
        if values.notna().any():
            fig.add_scatter(x=visible.index, y=values, name=name, line=dict(color=color, width=2),
                            mode="lines" if len(values.dropna()) > 1 else "markers",
                            hovertemplate="%{y:,.2f}<extra>%{fullData.name}</extra>")
    fig.update_layout(height=300, margin=dict(l=0, r=4, t=8, b=0), hovermode="x unified",
                      paper_bgcolor="#101b2d", plot_bgcolor="#101b2d", font_color="#c1d1e5",
                      legend=dict(orientation="h", y=-.16, font_size=12), dragmode=False,
                      xaxis=dict(nticks=4, showgrid=False, fixedrange=True),
                      yaxis=dict(gridcolor="#263952", fixedrange=True, automargin=True))
    st.plotly_chart(fig, theme=None, config={"displayModeBar": False, "scrollZoom": False})
    show(row("50-day average", fmt(frame.MA50.iloc[-1])) +
         row("200-day average", fmt(frame.MA200.iloc[-1])))


def levels_and_moves(frame, currency):
    atr = calc.number(frame.ATR.iloc[-1]) if len(frame) else None
    below, above = calc.swing_levels(frame, atr)
    body = ""
    for title, levels in (("Support · below", below), ("Resistance · above", above)):
        body += f"<b>{title}</b>"
        for price, dates in levels:
            body += row(fmt(price), " · ".join(map(str, dates)))
        if not levels:
            body += f"<small>{NA}</small>"
    card("Support and resistance", f"Past turning points · nearest first · {currency}. "
         "Dates show when prices turned at or near each level.", body)
    fraction = atr / frame.Close.iloc[-1] if atr is not None and frame.Close.iloc[-1] > 0 else None
    body = row("14-day average true range (ATR)", f"{fmt(atr)} {currency}")
    body += row("Range as a share of price", fmt(fraction, ".2%"))
    for days in (30, 90):
        body += row(f"{days}-day volatility", fmt(calc.volatility(frame.Close, days), ".1%"))
    card("How much it moves", "Range includes overnight gaps. Volatility measures how much daily "
         "returns vary, shown at a yearly rate.", body)


def comparison(close, funds, sector):
    end, rows = calc.strength(close, funds["SPY"], funds.get(sector, pd.Series(dtype=float)))
    body = f'<div class="grid"><b>Period</b><b>Stock</b><b>SPY</b><b>{sector or "Sector"}</b></div>'
    for period, values in rows:
        cells = "".join(f"<span>{fmt(values.get(key), '+.1%')}</span>" for key in ("stock", "spy", "sector"))
        body += f'<div class="grid"><span>{period}</span>{cells}</div>'
    if not sector:
        body += f"<small>Sector fund {NA}</small>"
    card("Relative strength", "Price change in each local currency. Compare with SPY (US market) "
         f"and the US sector fund · through {text(end)}", body if rows else NA)


def company(info):
    fields = (("Revenue growth", "revenueGrowth"), ("Earnings growth", "earningsGrowth"),
              ("Gross margin", "grossMargins"), ("Operating margin", "operatingMargins"),
              ("Net margin", "profitMargins"))
    body = "".join(row(name, fmt(info.get(key), ".1%")) for name, key in fields)
    debt = calc.number(info.get("debtToEquity"))
    body += row("Debt per unit of equity", fmt(debt / 100 if debt is not None else None))
    card("Company finances", "Growth compares with a year ago. Margins show the share of sales "
         "left after production, operations and all costs. Equity is what owners hold.", body)


def results(stock):
    reports, upcoming, basis, source = stock["reports"]
    body = row("Next results · expected", text(upcoming))
    for day, actual, estimate, outcome in reports:
        body += row(f"{day}<small>{fmt(actual)} vs {fmt(estimate)}</small>", text(outcome))
    if not reports:
        body += row("Past results", NA)
    card("Last 4 results", f"{basis} · earnings per share compared with the estimate", body, source)


def people(stock):
    body = ""
    for day, side, name, shares in stock["trades"][:6]:
        body += row(f"{text(name)}<small>{text(day)}</small>",
                    f"{side}<small>{fmt(shares, ',.0f')} shares</small>")
    card("Insider purchases and sales", "Latest reported trades by company insiders", body)

    info = stock["info"]
    targets, source = stock["estimates"]
    rating = calc.number(info.get("recommendationMean"))
    if rating is not None and not 1 <= rating <= 5:
        rating = None
    body = row("Average rating", fmt(rating)) + row("Analysts", fmt(info.get("numberOfAnalystOpinions"), ".0f"))
    for name, value in zip(("Low", "Average", "High"), targets):
        body += row(f"{name} target", fmt(value))
    card("Analysts · information only", "Ratings run from 1 (most positive) to 5 (most negative). "
         f"Targets are price estimates in {text(stock['currency'])}.", body, source)


def search():
    requested = st.query_params.get("t", "")
    if requested != st.session_state.get("address"):
        st.session_state.search = requested
    value = st.text_input("Stock symbol", key="search", placeholder="AEM, RY.TO, BHP.AX")
    symbol = calc.ticker(value)
    if symbol and requested != symbol:
        st.query_params["t"] = symbol
    st.session_state.address = symbol or requested
    if not symbol and (value or "t" in st.query_params):
        st.info("Please enter 1 to 15 letters, digits or these symbols . - = ^")
    return symbol


def main():
    st.set_page_config(page_title="Stock HUD", layout="centered")
    st.markdown(STYLE, unsafe_allow_html=True)
    show("<small>STOCK HUD &nbsp; / &nbsp; Information only</small>")
    symbol = search()
    if not symbol:
        return
    with st.spinner("Loading market data…"):
        stock = data.snapshot(symbol)
        sector = stock["sector"]
        funds = {key: data.fund(key) for key in ("SPY", "QQQ", "DIA", sector) if key}
    frame = calc.indicators(stock["frame"])
    quote(symbol, stock, frame)
    market(funds)
    currency = text(stock["currency"])
    chart(frame, currency)
    levels_and_moves(frame, currency)
    comparison(frame.Close, funds, sector)
    company(stock["info"])
    results(stock)
    people(stock)
    links = "".join(f'<div class="row"><a href="{escape(url)}" target="_blank" '
                    f'rel="noopener noreferrer">{escape(title)}</a></div>' for title, url in stock["news"])
    card("Headlines", "Open the original article", links, stock["news_source"])


if __name__ == "__main__":
    main()
