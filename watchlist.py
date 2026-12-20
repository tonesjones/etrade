"""Watchlist names that have fallen into a value buy zone.

The zone comes from ``buy_zone`` in portfolio_policy.json. The watchlist comes from the
optional ``watchlist`` list in portfolio_context.json. Nothing here calls Tiingo or E*TRADE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from briefing_formatting import fmt_weight
from market_data import Technicals, is_stale
from portfolio_policy import active_policy

KEY_PREFIX = "buy_zone:"
TICKER = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.-][A-Z0-9]{1,2})?$")
MAX_NOTE = 80


@dataclass(frozen=True)
class WatchEntry:
    symbol: str
    note: str = ""


@dataclass(frozen=True)
class ZoneResult:
    in_zone: tuple[tuple[WatchEntry, Technicals], ...]
    missing: tuple[str, ...]

    def keys(self) -> list[str]:
        return [KEY_PREFIX + entry.symbol for entry, _tech in self.in_zone]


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


def in_buy_zone(tech: Technicals, today: date) -> bool:
    zone = active_policy().buy_zone
    if is_stale(tech, today) or tech.from_52w_high > -zone.min_drop_from_high_pct:
        return False
    if zone.require_below_sma200:
        return tech.vs_sma200 is not None and tech.vs_sma200 < 0
    return True


def evaluate_watchlist(
    entries: list[WatchEntry], technicals: dict[str, Technicals], today: date
) -> ZoneResult:
    found, missing = [], []
    for entry in entries:
        tech = technicals.get(entry.symbol)
        if tech is None or is_stale(tech, today):
            missing.append(entry.symbol)
        elif in_buy_zone(tech, today):
            found.append((entry, tech))
    found.sort(key=lambda row: (row[1].from_52w_high, row[0].symbol))
    return ZoneResult(tuple(found), tuple(missing))


def format_watchlist(
    result: ZoneResult, holdings: list[dict], first_seen: dict[str, str], today: date
) -> str:
    """Section body, or an empty string when nothing is in the zone or missing."""
    if not result.in_zone and not result.missing:
        return ""
    policy = active_policy()
    zone = policy.buy_zone
    rule = f"at least {zone.min_drop_from_high_pct:g}% below the 52-week high"
    if zone.require_below_sma200:
        rule += " and below the 200-day average"
    weights = {h["symbol"]: h["weight"] for h in holdings}
    ai_cycle = set(policy.sleeves["broad_ai_cycle"])
    lines = [f"Zone: {rule}."]
    for entry, tech in result.in_zone:
        tags = [entry.note] if entry.note else []
        if entry.symbol in weights:
            tags.append(f"held, {fmt_weight(weights[entry.symbol])}")
        if entry.symbol in ai_cycle:
            tags.append("AI-cycle")
        parts = [f"{tech.from_52w_high:+.0f}% from high"]
        if tech.vs_sma200 is not None:
            parts.append(f"{tech.vs_sma200:+.0f}% vs 200d")
        if tech.rsi14 is not None:
            oversold = " (oversold)" if tech.rsi14 <= zone.rsi_oversold else ""
            parts.append(f"RSI {tech.rsi14:.0f}{oversold}")
        if tech.ret_3m is not None:
            parts.append(f"3m {tech.ret_3m:+.0f}%")
        parts.append(f"close ${tech.last_close:,.2f} ({tech.last_date})")
        seen = first_seen.get(KEY_PREFIX + entry.symbol, today.isoformat())
        status = "NEW." if seen >= today.isoformat() else f"In the zone since {seen}."
        label = f" ({', '.join(tags)})" if tags else ""
        lines.append(f"- **{entry.symbol}**{label}: {', '.join(parts)}. {status}")
    if result.missing:
        lines.append(f"- No price data: {', '.join(result.missing)}.")
    return "\n".join(lines)
