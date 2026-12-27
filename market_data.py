"""Quotes from E*TRADE's read-only market API, for the packet's price context.

One batched ``get_quote`` call covers every held ticker, SPY, QQQ, SMH and the watchlist.
Nothing here writes to disk or places an order.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime

from get_portfolio import (
    _quote_datetime,
    _quote_value,
    _retry_read,
    get_market_api,
    is_cash_symbol,
    parse_etrade_date,
)

MARKET_SYMBOLS = ("SPY", "QQQ", "SMH")
BATCH_SIZE = 25  # E*TRADE's limit per get_quote call
# Covers a weekend plus a market holiday; an older quote is stale.
MAX_QUOTE_AGE_DAYS = 4


@dataclass(frozen=True)
class Quote:
    symbol: str
    last: float
    change_pct: float | None
    high52: float
    high52_date: date | None
    low52: float | None
    pe: float | None
    as_of: datetime
    next_earnings: date | None = None

    @property
    def from_52w_high(self) -> float:
        """Percent above (positive) or below (negative) the 52-week high."""
        return (self.last / self.high52 - 1) * 100

    @property
    def high52_text(self) -> str:
        day = f" on {self.high52_date.isoformat()}" if self.high52_date else ""
        return f"${self.high52:,.2f}{day}"


def is_stale(quote: Quote, today: date) -> bool:
    """True when the quote is too old to trigger a review today."""
    return (today - quote.as_of.date()).days > MAX_QUOTE_AGE_DAYS


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _day(value) -> date | None:
    try:
        parsed = parse_etrade_date(value)
    except (OverflowError, OSError, ValueError):  # a number too large to be a date
        return None
    return parsed.date() if parsed else None


def _earnings_day(value) -> date | None:
    """E*TRADE documents mm/dd/yyyy. Its other dates are epoch numbers, so accept both.

    An epoch at midnight UTC stands for that UTC day, which is still the day before in ET.
    """
    try:
        return datetime.strptime(str(value).strip(), "%m/%d/%Y").date()
    except ValueError:
        pass
    number = _positive(value)
    if number and number > 1e11:  # milliseconds
        number /= 1000
    if number and number % 86_400 == 0:
        value = number + 43_200  # noon UTC is the same day in ET
    return _day(value)


def _parse_item(item: dict) -> Quote | None:
    product = _quote_value(item, "Product")
    symbol = str(_quote_value(product, "symbol") or "").strip().upper()
    detail = _quote_value(item, "All")
    last = _positive(_quote_value(detail, "lastTrade"))
    high52 = _positive(_quote_value(detail, "high52"))
    as_of = _quote_datetime(_quote_value(item, "dateTimeUTC")) or _quote_datetime(
        _quote_value(item, "dateTime")
    )
    if not symbol or last is None or high52 is None or as_of is None:
        return None
    return Quote(
        symbol=symbol,
        last=last,
        change_pct=_number(_quote_value(detail, "changeClosePercentage")),
        high52=high52,
        high52_date=_day(_quote_value(detail, "week52HiDate")),
        low52=_positive(_quote_value(detail, "low52")),
        pe=_positive(_quote_value(detail, "pe")),
        as_of=as_of,
        next_earnings=_earnings_day(_quote_value(detail, "nextEarningDate")),
    )


def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def parse_quotes(response: dict, requested: list[str]) -> tuple[dict[str, Quote], list[str]]:
    """Quotes and problem lines from one get_quote response."""
    body = _quote_value(response, "QuoteResponse")
    quotes: dict[str, Quote] = {}
    for item in _as_list(_quote_value(body, "QuoteData")):
        if isinstance(item, dict) and (quote := _parse_item(item)) is not None:
            quotes[quote.symbol] = quote
    problems = []
    messages = _quote_value(_quote_value(body, "Messages"), "Message")
    texts = [
        " ".join(str(_quote_value(m, "description") or "").split())
        for m in _as_list(messages)
        if isinstance(m, dict)
    ]
    problems.extend(f"E*TRADE: {text}" for text in texts if text)
    mentioned = " ".join(texts).upper()
    problems.extend(
        f"{symbol}: no quote" for symbol in requested
        if symbol not in quotes and symbol not in mentioned
    )
    return quotes, problems


def _why(exc: Exception) -> str:
    """Exception type and HTTP status only, so no credential text reaches the packet."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(exc).__name__ + (f" HTTP {status}" if status else "")


def fetch_quotes(symbols, market_api=None) -> tuple[dict[str, Quote], list[str]]:
    """Quotes per symbol, plus a line for each problem. Never raises."""
    wanted = sorted({
        s.strip().upper() for s in symbols if s and " " not in s.strip() and not is_cash_symbol(s)
    })
    if not wanted:
        return {}, []
    if market_api is None:
        try:
            market_api = get_market_api()
        except Exception as exc:
            return {}, [f"quote client: {_why(exc)}"]
    quotes: dict[str, Quote] = {}
    problems: list[str] = []
    for start in range(0, len(wanted), BATCH_SIZE):
        batch = wanted[start:start + BATCH_SIZE]
        try:
            response = _retry_read(
                lambda batch=batch: market_api.get_quote(
                    batch, detail_flag="all", require_earnings_date=True,
                    resp_format="json",
                )
            )
        except Exception as exc:
            problems.append(f"{batch[0]} to {batch[-1]}: {_why(exc)}")
            continue
        found, notes = parse_quotes(response, batch)
        quotes.update(found)
        problems.extend(notes)
    return quotes, problems
