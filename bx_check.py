"""Band + BX check for any ticker, with no E*TRADE login.

`python bx_check.py TICKER` prints the listing, the price, and the same pullback grade the
daily packet shows. Prices come from Yahoo Finance, which receives only the ticker. It reads
no holdings and saves nothing.
"""

from __future__ import annotations

import sys
import urllib.parse
from datetime import datetime

import band_bx as bx
import price_history as ph
from market_calendar import ET
from market_data import Quote


def yahoo_quote(symbol: str, meta: dict) -> Quote:
    """Yahoo's latest regular-session price, in the form the daily check takes from E*TRADE."""
    return Quote(
        symbol=symbol,
        last=float(meta["regularMarketPrice"]),
        change_pct=None,
        high52=float(meta["fiftyTwoWeekHigh"]),
        high52_date=None,
        low52=float(meta["fiftyTwoWeekLow"]),
        pe=None,
        as_of=datetime.fromtimestamp(meta["regularMarketTime"], tz=ET),
    )


def _band(band: bx.Band | None) -> str:
    if band is None:
        return bx.TOO_NEW
    since = f" since {band.since.isoformat()}" if band.since else ""
    return (
        f"{band.state or 'not set'}{since}, middle ${band.middle:,.2f}, "
        f"top ${band.top:,.2f}, bottom ${band.bottom:,.2f}"
    )


def report(payload: dict, symbol: str, now: datetime) -> str:
    meta = payload["chart"]["result"][0]["meta"]
    bars, _price = ph.parse_chart(payload, now)
    quote = yahoo_quote(symbol, meta)
    lines = [
        f"{symbol}: {meta.get('longName', 'name not given')}, "
        f"{meta.get('fullExchangeName', 'exchange not given')}, {meta.get('currency', '?')}",
        f"Price: ${quote.last:,.2f} at {quote.as_of:%Y-%m-%d %H:%M} ET. "
        f"52-week range: ${quote.low52:,.2f} to ${quote.high52:,.2f} "
        f"({quote.from_52w_high:+.1f}% from the high).",
    ]
    history = ph.split_session(bars, quote, now)
    if not history.bars:
        return "\n".join([*lines, "Band + BX: no completed daily bars."])
    today = now.astimezone(ET).date()
    if (today - history.bars[-1].day).days > ph.MAX_QUOTE_AGE_DAYS:
        lines.append(f"WARNING: the last close is from {history.bars[-1].day.isoformat()}.")
    r = bx.read_symbol(symbol, history, today)
    weeks, partial = bx.weekly_bars(list(r.bars), today, r.provisional)
    basis = "today's price so far, so colors can change" if r.provisional else "completed close"
    grade, trigger = bx.grade(r)
    week = " (week in progress)" if partial else ""
    lines += [
        f"First daily bar: {bars[0].day.isoformat()}. History: {len(r.bars)} days, "
        f"{len(weeks)} weeks. A reading needs {bx.MIN_BARS} of each.",
        f"Basis: {r.day.isoformat()}, {basis}.",
        f"Grade: {grade}. Next trigger: {trigger}.",
        f"Daily band: {_band(r.band)}.",
        f"Daily BX: {r.daily_bx or bx.TOO_NEW}. Weekly BX: {r.weekly_bx or bx.TOO_NEW}{week}.",
        f"Weekly band (completed weeks): {_band(r.weekly_band)}.",
    ]
    if r.band:
        lines.append(f"From the daily middle: {r.pct_from_middle:+.1f}%.")
    if r.swing_high:
        high = r.swing_high
        lines.append(f"Last swing high: ${high.high:,.2f} ({high.day.isoformat()}).")
    return "\n".join([*lines, bx.FOOTER])


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("Usage: python bx_check.py TICKER", file=sys.stderr)
        return 2
    symbol = argv[0].strip().upper()
    ticker = urllib.parse.quote(ph.yahoo_ticker(symbol), safe="")
    try:
        payload = ph._get_json(ph.CHART_URL.format(ticker=ticker))
        print(report(payload, symbol, datetime.now(ET)))
    except ph.FETCH_ERRORS as exc:
        print(f"{symbol}: no price history ({ph.error_name(exc)})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
