"""Watchlist names that have fallen into a value buy zone.

The zone comes from ``buy_zone`` in portfolio_policy.json. The watchlist comes from the
optional ``watchlist`` list in portfolio_context.json. Nothing here calls E*TRADE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from briefing_formatting import fmt_weight
from market_data import Quote, is_stale
from portfolio_policy import active_policy
from sec_financials import Financials, format_financials

KEY_PREFIX = "buy_zone:"
SEC_PREFIX = "sec_history:"
TICKER = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.-][A-Z0-9]{1,2})?$")
MAX_NOTE = 80


@dataclass(frozen=True)
class WatchEntry:
    symbol: str
    note: str = ""


@dataclass(frozen=True)
class ZoneResult:
    in_zone: tuple[tuple[WatchEntry, Quote], ...]
    missing: tuple[str, ...]

    def keys(self) -> list[str]:
        return [KEY_PREFIX + entry.symbol for entry, _quote in self.in_zone]


def parse_watchlist(context: dict | None) -> list[WatchEntry]:
    """Entries from context['watchlist']: uppercased, deduplicated, invalid ones dropped."""
    raw = (context or {}).get("watchlist")
    if not isinstance(raw, list):
        return []
    entries: dict[str, WatchEntry] = {}
    for item in raw:
        note = ""
        if isinstance(item, dict):
            ticker, note = item.get("ticker"), item.get("note")
        else:
            ticker = item
        if not isinstance(ticker, str):
            continue
        ticker = ticker.strip().upper()
        if not TICKER.match(ticker) or ticker in entries:
            continue
        note = " ".join(note.split())[:MAX_NOTE] if isinstance(note, str) else ""
        entries[ticker] = WatchEntry(ticker, note)
    return list(entries.values())


def in_buy_zone(quote: Quote, today: date) -> bool:
    zone = active_policy().buy_zone
    return not is_stale(quote, today) and quote.from_52w_high <= -zone.min_drop_from_high_pct


def evaluate_watchlist(
    entries: list[WatchEntry], quotes: dict[str, Quote], today: date
) -> ZoneResult:
    found, missing = [], []
    for entry in entries:
        quote = quotes.get(entry.symbol)
        if quote is None or is_stale(quote, today):
            missing.append(entry.symbol)
        elif in_buy_zone(quote, today):
            found.append((entry, quote))
    found.sort(key=lambda row: (row[1].from_52w_high, row[0].symbol))
    return ZoneResult(tuple(found), tuple(missing))


def format_watchlist(
    result: ZoneResult,
    holdings: list[dict],
    first_seen: dict[str, str],
    today: date,
    financials: dict[str, Financials | None] | None = None,
    financial_problems=(),
) -> str:
    """Section body, or an empty string when nothing is in the zone or missing."""
    if not result.in_zone and not result.missing:
        return ""
    policy = active_policy()
    weights = {h["symbol"]: h["weight"] for h in holdings}
    ai_cycle = set(policy.sleeves["broad_ai_cycle"])
    lines = [f"Zone: at least {policy.buy_zone.min_drop_from_high_pct:g}% below the 52-week high."]
    for entry, quote in result.in_zone:
        tags = [entry.note] if entry.note else []
        if entry.symbol in weights:
            tags.append(f"held, {fmt_weight(weights[entry.symbol])}")
        if entry.symbol in ai_cycle:
            tags.append("AI-cycle")
        high = f"${quote.high52:,.2f}"
        if quote.high52_date:
            high += f" on {quote.high52_date.isoformat()}"
        parts = [f"{quote.from_52w_high:+.0f}% from its 52-week high ({high})"]
        if quote.low52 is not None:
            parts.append(f"52-week low ${quote.low52:,.2f}")
        if quote.pe is not None:
            parts.append(f"P/E {quote.pe:.1f}")
        parts.append(f"last ${quote.last:,.2f} ({quote.as_of.date().isoformat()})")
        seen = first_seen.get(KEY_PREFIX + entry.symbol, today.isoformat())
        status = "NEW." if seen >= today.isoformat() else f"In the zone since {seen}."
        label = f" ({', '.join(tags)})" if tags else ""
        lines.append(f"- **{entry.symbol}**{label}: {', '.join(parts)}. {status}")
        if history := (financials or {}).get(entry.symbol):
            lines += format_financials(history)
    if financial_problems:
        lines.append(f"- No SEC history: {'; '.join(financial_problems)}.")
    if result.missing:
        lines.append(f"- No price data: {', '.join(result.missing)}.")
    return "\n".join(lines)
