from datetime import datetime, timezone
from html import escape

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import calc
import data

NA = "not available"
FAILED_MSG = "Yahoo did not answer. Try again in a minute."
EMPTY_INSIDERS_MSG = "Yahoo lists no insider trades for this stock. Common for companies outside the US."

STYLE = """
<style>
.stApp { background:#101b2d; color:#e6edf6; }
.stMainBlockContainer { max-width:760px; padding:3rem 1rem 4rem; }
[data-testid="stHeader"] { background:transparent; }
[data-testid="stTextInput"] label p { color:#c1d1e5; }
.hud { font:16px/1.45 'Segoe UI',sans-serif; font-variant-numeric:tabular-nums;
       overflow-wrap:anywhere; color:#e6edf6; }
.hud section { background:#16253a; padding:14px; border:1px solid #2b415e; border-radius:12px; margin-bottom:10px; }
.hud h1, .hud h2 { color:#f3f7fc; padding:0; letter-spacing:-.02em; margin:0; }
.hud h1 { font-size:1.6rem; }
.hud h2 { font-size:1.13rem; }
.hud small { color:#b1c4dc; font-size:.87rem; display:block; margin:4px 0; }
.hud .price { font-size:1.85rem; font-weight:650; line-height:1.3; margin:6px 0; }
.hud .row { display:flex; justify-content:space-between; gap:10px; padding:8px 0;
            border-top:1px solid #2b415e; align-items:baseline; }
.hud .row > * { min-width:0; }
.hud .row > :first-child { flex-shrink:0; max-width:58%; }
.hud .row > a:first-child { max-width:100%; }
.hud .row > :last-child:not(:first-child) { text-align:right; }
.hud b { color:#eff5ff; font-weight:600; }
.hud .up { color:#7cdaca; }
.hud .down { color:#f8ae9e; }
.hud .warn { color:#f2c585; }
.hud a { color:#a9d4ff; text-decoration:underline; text-underline-offset:3px; }
.hud .nw { white-space:nowrap; }
.hud .market { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:5px; }
.hud .market > div { background:#1b304c; border-radius:8px; padding:8px; min-width:0; }
.hud .market small { font-size:.8rem; }
.hud .grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:4px;
             text-align:right; font-size:.92rem; padding:7px 0; border-top:1px solid #2b415e; }
.hud .grid > :first-child { text-align:left; }
.hud .grid small { margin:0; }
@media (max-width: 480px) {
  .stMainBlockContainer { padding:1.5rem 0.65rem 3rem; }
  .hud .grid { font-size:.84rem; gap:2px; }
  .hud .row { gap:6px; }
}
</style>
"""


def _now_utc():
    return datetime.now(timezone.utc)


def show(html):
    st.markdown(f'<div class="hud">{html}</div>', unsafe_allow_html=True)


def na(reason: str) -> str:
    return f"{NA} ({reason})"


def text(value, reason: str = "not reported by Yahoo"):
    return escape(str(value)) if value is not None else na(reason)


def fmt(value, spec=",.2f", reason: str = "not reported by Yahoo"):
    value = calc.number(value)
    return format(value, spec) if value is not None else na(reason)


def signed(value, reason: str = "no prior close"):
    if value is None:
        return na(reason)
    color = "up" if value > 0 else "down" if value < 0 else ""
    return f'<b class="{color}">{value:+.2%}</b>'


def row(name, value):
    return f'<div class="row"><span>{name}</span><span>{value}</span></div>'


def card(title, note, body, source="Yahoo Finance", *, warning: str = ""):
    warn_html = f'<small class="warn">{escape(warning)}</small>' if warning else ""
    show(f"<section><h2>{title}</h2><small>{note}</small>{warn_html}{body or na('no data from Yahoo')}"
         f"<small>{source}</small></section>")


def market(funds, *, failed_funds: list[str] | None = None, fund_quotes: dict | None = None):
    tiles = ""
    bad = set(failed_funds or [])
    today_ny = data._now_utc().astimezone(data.ET).date()
    quotes = fund_quotes or {}
    for name in ("SPY", "QQQ", "DIA"):
        series = funds.get(name, pd.Series(dtype=float))
        if name in bad and series.empty:
            tiles += f"<div><b>{name}</b><br>{na('Yahoo did not answer')}</div>"
            continue
        price = fmt(series.iloc[-1], reason="no quote") if len(series) else na("no quote")
        if len(series):
            s_frame = pd.DataFrame({"Close": series})
            prev = calc.day_previous(s_frame, quotes.get(name))
            pct = calc.change(series.iloc[-1], prev)[1]
            last_day = series.index[-1].date()
            date_note = f"<small>{last_day}</small>" if last_day != today_ny else ""
        else:
            pct = None
            date_note = ""
        tiles += f"<div><b>{name}</b><br>{price}<br>{signed(pct, 'no prior close')}{date_note}</div>"
    warn = f'<small class="warn">{FAILED_MSG}</small>' if bad else ""
    show(f'<small>US market · day change · USD · Yahoo Finance</small><div class="market">{tiles}</div>{warn}')


def quote(symbol, core, frame):
    info = core["info"]
    if core.get("not_found"):
        show(f"<h1>{escape(symbol)}</h1>"
             f'<small class="warn">Not available — symbol {escape(symbol)} was not found on Yahoo Finance. '
             "Check the ticker and exchange suffix (for example .TO, .AX, .KS).</small>"
             f"<small>{escape(core['quote_source'])} · Updated {escape(core['updated'])}</small>")
        return
    hist_failed = bool(core.get("failures", {}).get("history"))
    info_failed = bool(core.get("failures", {}).get("info"))
    name = calc.label(info.get("longName")) or calc.label(info.get("shortName"))
    cur = escape(str(core["currency"])) if core.get("currency") else na("Yahoo did not answer" if info_failed else "currency unknown")
    price = frame.Close.iloc[-1] if len(frame) else (None if info_failed else info.get("regularMarketPrice"))
    previous = calc.day_previous(frame, core.get("quote"))
    amount, pct = calc.change(price, previous)
    label_txt = core.get("price_label") or (f"latest available: {frame.index[-1].date()}" if len(frame) else "")
    date_part = f' · <span class="nw">{escape(label_txt)}</span>' if label_txt else ""
    frame_saved = core.get("section_times", {}).get("frame")
    info_saved = core.get("section_times", {}).get("info")
    warn = ""
    if hist_failed and info_failed:
        if frame_saved and info_saved and frame_saved == info_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved prices and company details from {escape(frame_saved)}.</small>'
        elif frame_saved and info_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved prices from {escape(frame_saved)} and saved company details from {escape(info_saved)}.</small>'
        elif frame_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved prices from {escape(frame_saved)}.</small>'
        elif info_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved company details from {escape(info_saved)}.</small>'
        else:
            warn = f'<small class="warn">{FAILED_MSG}</small>'
    elif hist_failed:
        if frame_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved prices from {escape(frame_saved)}.</small>'
        else:
            warn = f'<small class="warn">{FAILED_MSG}</small>'
    elif info_failed:
        if info_saved:
            warn = f'<small class="warn">Yahoo did not answer just now; showing saved company details from {escape(info_saved)}.</small>'
        else:
            warn = '<small class="warn">Yahoo did not answer for company details. Try again in a minute.</small>'
    name_html = escape(name) if name else (FAILED_MSG if info_failed else na("name not reported by Yahoo"))
    px_html = (f"{fmt(price, reason='no price from Yahoo')} {cur}" if calc.number(price) is not None
               else (FAILED_MSG if hist_failed else na("no price from Yahoo")))
    show(f"<h1>{escape(symbol)}</h1><small>{name_html}</small>"
         f'<div class="price">{px_html}</div>'
         f"Day change &nbsp; {fmt(amount, '+,.2f', 'no prior close')} &nbsp; {signed(pct, 'no prior close')}"
         f"{warn}"
         f'<small>{escape(core["quote_source"])}{date_part} · <span class="nw">Updated {escape(core["updated"])}</span></small>')


def chart(frame, currency, *, not_found: bool = False, failed: bool = False, saved_at: str | None = None):
    if frame.empty:
        why = FAILED_MSG if failed else (na("symbol not found on Yahoo") if not_found else na("no price history on Yahoo"))
        card("Daily price", "1-year closing prices and averages.", escape(why))
        return
    visible = frame.loc[frame.index[-1] - pd.DateOffset(years=1):]
    warn = f'<small class="warn">Yahoo did not answer just now; showing saved prices from {escape(saved_at)}. Try again in a minute.</small>' if (failed and saved_at) else ""
    show(f"<h2>Daily price · 1 year</h2>{calc.trend(frame.iloc[-1])}{warn}"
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
    n_sessions = len(frame)
    show(row("50-day average", fmt(frame.MA50.iloc[-1], reason=f"fewer than 50 sessions; {n_sessions} available")) +
         row("200-day average", fmt(frame.MA200.iloc[-1], reason=f"fewer than 200 sessions; {n_sessions} available")))


def levels_and_moves(frame, currency, *, not_found: bool = False, failed: bool = False, saved_at: str | None = None):
    if frame.empty:
        body = FAILED_MSG if failed else na("symbol not found on Yahoo" if not_found else "no price history on Yahoo")
        note = "Past turning points." if (not_found or failed) else f"Past turning points · {currency}."
        card("Support and resistance", note, body)
        card("How much it moves", "Daily range and volatility.", body)
        return
    warn = f"Yahoo did not answer just now; showing saved prices from {saved_at}. Try again in a minute." if (failed and saved_at) else ""
    n_sessions = len(frame)
    atr = calc.number(frame.ATR.iloc[-1])
    below, above = calc.swing_levels(frame, atr)
    pivot_reason = f"fewer than 14 sessions; {n_sessions} available" if n_sessions < 14 else "no confirmed turning points in past year"
    body = ""
    for title, levels in (("Support · below", below), ("Resistance · above", above)):
        body += f"<b>{title}</b>"
        for price, dates in levels:
            body += row(fmt(price), " · ".join(f'<span class="nw">{d}</span>' for d in dates))
        if not levels:
            body += f"<small>{na(pivot_reason)}</small>"
    card("Support and resistance", f"Past turning points · nearest first · {currency}. "
         "Dates show when prices turned at or near each level.", body, warning=warn)

    atr_reason = f"fewer than 14 sessions; {n_sessions} available" if n_sessions < 14 else "missing daily high/low range"
    fraction = atr / frame.Close.iloc[-1] if atr is not None and frame.Close.iloc[-1] > 0 else None
    atr_txt = f"{fmt(atr)} {currency}" if atr is not None else na(atr_reason)
    body = row("14-day average true range (ATR)", atr_txt)
    body += row("Range as a share of price", fmt(fraction, ".2%", atr_reason))
    for days in (30, 90):
        v_reason = f"fewer than {days + 1} sessions; {n_sessions} available"
        body += row(f"{days}-day volatility", fmt(calc.volatility(frame.Close, days), ".1%", v_reason))
    card("How much it moves", "Range includes overnight gaps. Volatility measures how much daily "
         "returns vary, shown at a yearly rate.", body, warning=warn)


def comparison(symbol, close, funds, sector, *, is_fund: bool = False, not_found: bool = False,
               failed: bool = False, saved_at: str | None = None,
               spy_failed: bool = False, sector_failed: bool = False, info_failed: bool = False):
    if close.empty:
        body = FAILED_MSG if failed else na("symbol not found on Yahoo" if not_found else "no price history on Yahoo")
        card("Relative strength", "Price change compared with SPY and the US sector fund.", body)
        return
    warns = []
    if failed and saved_at:
        warns.append(f"Yahoo did not answer just now; showing saved prices from {saved_at}.")
    if spy_failed or sector_failed:
        warns.append(FAILED_MSG)
    end, rows = calc.strength(close, funds.get("SPY", pd.Series(dtype=float)),
                              funds.get(sector, pd.Series(dtype=float)))
    body = f'<div class="grid"><b>Period</b><b>Stock</b><b>SPY</b><b>{sector or "Sector"}</b></div>'
    for period, values in rows:
        cells = []
        for key in ("stock", "spy", "sector"):
            if key == "sector" and not sector:
                cells.append("<span>–</span>")
            else:
                v = calc.number(values.get(key))
                cells.append(f"<span>{format(v, '+.1%') if v is not None else '–'}</span>")
        body += f'<div class="grid"><span>{period}</span>{"".join(cells)}</div>'
    if not sector:
        if symbol == "SPY":
            body += "<small>SPY is the US market fund (no separate sector fund).</small>"
        elif is_fund:
            body += "<small>Funds do not map to a single company sector fund.</small>"
        elif info_failed:
            body += "<small>Sector fund not available (Yahoo did not answer).</small>"
        else:
            body += "<small>Sector fund not available (sector not reported by Yahoo).</small>"
    body += "<small>– means history is shorter than that period or no sector fund applies.</small>"
    end_html = f'<span class="nw">{text(end, "no shared sessions")}</span>'
    card("Relative strength", "Price change in each local currency. Compare with SPY (US market) "
         f"and the US sector fund · through {end_html}", body if rows else na("no shared sessions with SPY"),
         warning=" ".join(warns))


def company(core, details):
    if core.get("not_found"):
        card("Company finances", "Growth, margins, and debt.", na("symbol not found on Yahoo"))
        return
    if core.get("is_fund"):
        card("Company finances", "Growth, margins, and debt.", "Funds do not have company finances.")
        return
    fin = details["finances"]
    failed = bool(details["failures"].get("finances"))
    saved_at = details["section_times"].get("finances")
    if failed and not saved_at:
        card("Company finances", "Growth compares with a year ago. Equity is what owners hold.", FAILED_MSG)
        return
    warn = ""
    if failed and saved_at:
        warn = f"Yahoo did not answer just now; showing saved numbers from {saved_at}. Try again in a minute."
    elif details["failures"].get("balance_sheet"):
        warn = "Balance sheet did not answer; negative equity could not be checked. Try again in a minute."
    unusable = fin.get("unusable") or set()
    fields = (
        ("Revenue growth", "revenueGrowth", "not reported by Yahoo, or no prior-year sales"),
        ("Earnings growth", "earningsGrowth", "not reported by Yahoo, or negative/missing prior earnings"),
        ("Gross margin", "grossMargins", "not reported by Yahoo"),
        ("Operating margin", "operatingMargins", "not reported by Yahoo"),
        ("Net margin", "profitMargins", "not reported by Yahoo"),
    )
    body = ""
    for name, key, why in fields:
        if key in unusable:
            body += row(name, na("Yahoo gives no usable figure"))
        else:
            body += row(name, fmt(fin.get(key), ",.1%", why))
    if fin.get("equity_negative"):
        debt_txt = "owners' equity is negative"
    else:
        ratio = calc.number(fin.get("debt_to_equity"))
        if ratio is not None and 0 < ratio < 0.005:
            debt_txt = "&lt;0.01"
        else:
            debt_txt = fmt(ratio, ",.2f", "not reported by Yahoo")
    body += row("Debt per unit of equity", debt_txt)
    card("Company finances", "Growth compares with a year ago. Margins show the share of sales "
         "left after production, operations and all costs. Equity is what owners hold.", body, warning=warn)


def results_card(core, details):
    if core.get("not_found"):
        card("Last 4 results", "Earnings per share compared with the estimate.", na("symbol not found on Yahoo"))
        return
    if core.get("is_fund"):
        card("Last 4 results", "Quarterly company earnings.", "Funds do not report company earnings.")
        return
    reports, upcoming, basis, source = details["reports"]
    failed = bool(details["failures"].get("results"))
    saved_at = details["section_times"].get("results")
    if failed and not saved_at:
        card("Last 4 results", f"{basis} · earnings per share compared with the estimate", FAILED_MSG, source)
        return
    warn = f"Yahoo did not answer just now; showing saved results from {saved_at}. Try again in a minute." if (failed and saved_at) else ""
    body = row("Next results · expected", text(upcoming, "no upcoming date on Yahoo"))
    for day, actual, estimate, outcome in reports:
        body += row(f"{day}<small>{fmt(actual, reason='missing')} vs {fmt(estimate, reason='no estimate')}</small>",
                    text(outcome, "no estimate to compare"))
    if not reports:
        body += row("Past results", na("no past earnings reported on Yahoo"))
    card("Last 4 results", f"{basis} · earnings per share compared with the estimate", body, source, warning=warn)


def people(core, details):
    if core.get("not_found"):
        card("Insider purchases and sales", "Latest reported trades by company insiders", na("symbol not found on Yahoo"))
        card("Analysts · information only", "Ratings and price targets.", na("symbol not found on Yahoo"))
        return
    if core.get("is_fund"):
        card("Insider purchases and sales", "Latest reported trades by company insiders", "Funds do not have company insider trades.")
        card("Analysts · information only", "Ratings and price targets.", "Funds do not have company analyst ratings or targets.")
        return

    # Insider trades
    ins_failed = bool(details["failures"].get("insiders"))
    ins_saved = details["section_times"].get("insiders")
    trades = details["trades"]
    if ins_failed and not ins_saved:
        card("Insider purchases and sales", "Latest reported trades by company insiders", FAILED_MSG)
    else:
        warn = f"Yahoo did not answer just now; showing saved trades from {ins_saved}. Try again in a minute." if (ins_failed and ins_saved) else ""
        if trades:
            body = "".join(
                row(f"{text(name, 'unnamed insider')}<small>{text(day, 'no date')}</small>",
                    f"{side}<small>{fmt(shares, ',.0f', 'share count missing')} shares</small>")
                for day, side, name, shares in trades[:6]
            )
        else:
            body = EMPTY_INSIDERS_MSG
        card("Insider purchases and sales", "Latest reported trades by company insiders", body, warning=warn)

    # Analysts
    an = details["analysts"]
    an_failed = bool(details["failures"].get("analysts"))
    an_saved = details["section_times"].get("analysts")
    cur = escape(str(core["currency"])) if core.get("currency") else na("currency unknown")
    if an_failed and not an_saved:
        card("Analysts · information only", f"Ratings run from 1 (most positive) to 5 (most negative). Targets in {cur}.",
             FAILED_MSG, an["source"])
    else:
        warn = f"Yahoo did not answer just now; showing saved ratings from {an_saved}. Try again in a minute." if (an_failed and an_saved) else ""
        body = (row("Average rating", fmt(an.get("rating"), ",.2f", "no analyst ratings on Yahoo"))
                + row("Analysts", fmt(an.get("count"), ".0f", "no analyst count on Yahoo")))
        for name, value in zip(("Low", "Average", "High"), an["targets"]):
            body += row(f"{name} target", fmt(value, ",.2f", "no price target on Yahoo"))
        card("Analysts · information only", "Ratings run from 1 (most positive) to 5 (most negative). "
             f"Targets are price estimates in {cur}.", body, an["source"], warning=warn)


def news_card(core, details):
    if core.get("not_found"):
        card("Headlines", "Open the original article", na("symbol not found on Yahoo"), details["news_source"])
        return
    news_failed = bool(details["failures"].get("news"))
    news_saved = details["section_times"].get("news")
    if news_failed and not news_saved:
        card("Headlines", "Open the original article", FAILED_MSG, details["news_source"])
        return
    warn = f"Yahoo did not answer just now; showing saved headlines from {news_saved}. Try again in a minute." if (news_failed and news_saved) else ""
    links = "".join(
        f'<div class="row"><a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(title)}</a></div>'
        for title, url in details["news"]
    )
    card("Headlines", "Open the original article", links or na("no recent news on Yahoo"),
         details["news_source"], warning=warn)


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

    # Stage 1: fetch & render price, market strip, chart, and levels FIRST
    with st.spinner("Loading price and chart…"):
        core = data.fetch_core(symbol, with_funds=True)
    frame = calc.indicators(core["frame"]) if not core["frame"].empty else core["frame"]
    info_failed = bool(core["failures"].get("info"))
    currency = escape(str(core["currency"])) if core.get("currency") else na("Yahoo did not answer" if info_failed else "currency unknown")

    retry_slot = st.empty()
    hist_failed = bool(core["failures"].get("history"))
    hist_saved = core["section_times"].get("frame")
    quote(symbol, core, frame)
    market(core["funds"], failed_funds=core.get("market_failed"), fund_quotes=core.get("fund_quotes"))
    chart(frame, currency, not_found=core["not_found"], failed=hist_failed, saved_at=hist_saved)
    levels_and_moves(frame, currency, not_found=core["not_found"], failed=hist_failed, saved_at=hist_saved)

    # Stage 2: fetch & render company finances, earnings, insiders, analysts, and headlines
    with st.spinner("Loading company details…"):
        details = data.fetch_details(symbol, core, with_sector=True)

    if details["failures"]:
        if retry_slot.button("Try again", key=f"retry_{symbol}"):
            data.clear_symbol(symbol)
            st.rerun()

    comparison(symbol, frame.Close if "Close" in frame else pd.Series(dtype=float),
               details["funds"], core["sector"], is_fund=core["is_fund"], not_found=core["not_found"],
               failed=hist_failed, saved_at=hist_saved,
               spy_failed="SPY" in (core.get("market_failed") or []),
               sector_failed=bool(details["failures"].get("sector_fund")),
               info_failed=info_failed)
    company(core, details)
    results_card(core, details)
    people(core, details)
    news_card(core, details)


if __name__ == "__main__":
    main()
