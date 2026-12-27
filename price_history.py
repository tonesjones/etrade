"""Daily bars and sector names from Yahoo Finance's public endpoints.

E*TRADE's API has no price history, so the Band + BX section reads it here. The requests
need no key and send only a ticker. The endpoints are unofficial and can change or
throttle; a failure becomes a problem line and never stops the build.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime

from get_portfolio import is_cash_symbol
from market_calendar import ET, MARKET_CLOSE, in_session, is_trading_day
from market_data import MAX_QUOTE_AGE_DAYS, Quote

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=2y&interval=1d"
SEARCH_URL = "https://query1.finance.yahoo.com/v1/finance/search?{query}"
TIMEOUT_SECONDS = 10
MAX_FAILURES_IN_A_ROW = 3
# A larger gap from the E*TRADE quote means a different security or an unadjusted split.
MAX_PRICE_GAP_PCT = 10.0
UNCLASSIFIED = "Unclassified"
FETCH_ERRORS = (OSError, http.client.HTTPException, ValueError, LookupError, TypeError)


@dataclass(frozen=True)
class Bar:
    day: date
    high: float
    close: float


@dataclass(frozen=True)
class History:
    """Completed daily bars, plus today's bar while its official close isn't known."""

    bars: list[Bar]
    live: Bar | None = None
    live_at: datetime | None = None


def yahoo_ticker(symbol: str) -> str:
    return symbol.replace(".", "-")


def error_name(exc: Exception) -> str:
    """Exception type and HTTP status only, so no URL or address reaches the packet."""
    status = f" {exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
    return type(exc).__name__ + status


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_chart(payload: dict, now: datetime) -> tuple[list[Bar], float]:
    """Daily bars, oldest first, and Yahoo's latest price. Today's bar may be partial."""
    result = payload["chart"]["result"][0]
    prices = result["indicators"]["quote"][0]
    today = now.astimezone(ET).date()
    bars = {}
    for stamp, high, close in zip(
        result["timestamp"], prices["high"], prices["close"], strict=True
    ):
        day = datetime.fromtimestamp(stamp, tz=ET).date()
        if high is None or close is None or day > today:
            continue
        bars[day] = Bar(day, float(high), float(close))
    return [bars[day] for day in sorted(bars)], float(result["meta"]["regularMarketPrice"])


def split_session(bars: list[Bar], quote: Quote | None, now: datetime) -> History:
    """Separate completed closes from today's bar, and price today's bar from E*TRADE.

    During the session the quote replaces any bar dated today and only today's high is
    kept from it. After the close the history's own bar is the official close. Until it
    is posted, the quote stays a live price, because it may be an after-hours trade.
    """
    now = now.astimezone(ET)
    today = now.date()
    earlier = [bar for bar in bars if bar.day < today]
    todays = next((bar for bar in bars if bar.day == today), None)
    quoted_at = quote.as_of.astimezone(ET) if quote else None
    fresh = quoted_at is not None and quoted_at.date() == today
    if in_session(now):
        if not fresh:
            return History(earlier)
        high = max(todays.high, quote.last) if todays else quote.last
        return History(earlier, Bar(today, high, quote.last), quoted_at)
    if not is_trading_day(today) or now.time() < MARKET_CLOSE:
        return History(earlier)
    if todays is None and fresh:
        return History(earlier, Bar(today, quote.last, quote.last), quoted_at)
    return History(earlier + [todays] if todays else earlier)


def _check(bars: list[Bar], price: float, quote: Quote | None, today: date) -> str:
    """Why this history can't be used, or an empty string."""
    if not bars:
        return "no completed daily bars"
    if (today - bars[-1].day).days > MAX_QUOTE_AGE_DAYS:
        return f"last close is from {bars[-1].day.isoformat()}"
    if quote is not None and abs(price / quote.last - 1) * 100 > MAX_PRICE_GAP_PCT:
        return "price doesn't match the E*TRADE quote"
    return ""


def fetch_history(
    symbols, now: datetime, quotes: dict[str, Quote]
) -> tuple[dict[str, History], list[str]]:
    """History per symbol, plus a line for each problem. Never raises."""
    wanted = sorted({s for s in symbols if s and " " not in s and not is_cash_symbol(s)})
    found: dict[str, History] = {}
    problems: list[str] = []
    failures = 0
    for index, symbol in enumerate(wanted):
        ticker = urllib.parse.quote(yahoo_ticker(symbol), safe="")
        try:
            bars, price = parse_chart(_get_json(CHART_URL.format(ticker=ticker)), now)
        except FETCH_ERRORS as exc:
            problems.append(f"{symbol}: {error_name(exc)}")
            failures += 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                if skipped := len(wanted) - index - 1:
                    problems.append(f"{skipped} more names not tried")
                break
            continue
        failures = 0
        quote = quotes.get(symbol)
        history = split_session(bars, quote, now)
        if problem := _check(history.bars, price, quote, now.astimezone(ET).date()):
            problems.append(f"{symbol}: {problem}")
        else:
            found[symbol] = history
    return found, problems


def parse_sector(payload: dict, symbol: str) -> str | None:
    for item in payload["quotes"]:
        if item.get("symbol") == yahoo_ticker(symbol):
            if item.get("sector"):
                return str(item["sector"])
            return "Funds" if item.get("quoteType") in ("ETF", "MUTUALFUND") else None
    return None


def fetch_sectors(symbols, known: dict[str, str]) -> dict[str, str]:
    """``known`` plus a lookup for each new symbol. Stops at the first failed request."""
    sectors = dict(known)
    for symbol in sorted(set(symbols) - set(known)):
        query = urllib.parse.urlencode(
            {"q": yahoo_ticker(symbol), "quotesCount": 5, "newsCount": 0}
        )
        try:
            sector = parse_sector(_get_json(SEARCH_URL.format(query=query)), symbol)
        except FETCH_ERRORS:
            break
        if sector:
            sectors[symbol] = sector
    return sectors
