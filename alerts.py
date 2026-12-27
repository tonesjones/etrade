"""Alerts and ongoing conditions for the daily packet.

The script decides what deserves attention; the model researches only that.
``compute_alerts`` turns the day's holdings, lots and snapshots into
alerts (things to act on or look at today) and ongoing conditions (known soft
breaches). ``briefings/alert_state.json`` records when each key was first seen so
the packet can mark an alert NEW or ongoing. Nothing here calls E*TRADE.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from briefing_formatting import fmt_money, fmt_qty, fmt_weight
from briefing_snapshots import observed_changes
from get_portfolio import (
    account_tail,
    atomic_write_text,
    days_to_long_term,
    fmt_signed_money,
    is_cash_symbol,
    long_term_date,
)
from market_calendar import ET, is_trading_day, trading_days_after
from market_data import Quote
from portfolio_policy import active_policy, combine_share_classes
from trim_rules import (
    Leg,
    candidate_legs,
    looks_like_split,
    portfolio_signal,
    price_series,
    sleeve_breach_streak,
)

SLEEVE = "direct_ai_semi"
KIND_ORDER = (
    "hard_cap",
    "sleeve_ceiling",
    "drawdown",
    "big_move",
    "position_change",
    "loss_lt_soon",
    "year_end_harvest",
    "gain_lt_soon",
)
# Alerts about a specific tax lot; the packet prints the lot table for their symbols.
LOT_KINDS = frozenset({"loss_lt_soon", "year_end_harvest", "gain_lt_soon"})
# An alert this close to its deadline is NEW in every packet. Long-term dates count calendar
# days, so three covers a weekend. The year-end cutoff counts trading days after today.
DEADLINE_DAYS = 3


@dataclass(frozen=True)
class Alert:
    key: str
    kind: str
    symbol: str
    text: str
    sell_candidate: bool = False
    symbols: tuple[str, ...] = ()
    days_left: int | None = None
    day_unit: str = "day"

    @property
    def deadline_near(self) -> bool:
        return self.days_left is not None and self.days_left <= DEADLINE_DAYS

    @property
    def deadline_label(self) -> str:
        if self.kind == "year_end_harvest" and self.days_left == 0:
            return "last trading day"
        return f"{self.days_left} {self.day_unit}{'' if self.days_left == 1 else 's'} left"


@dataclass(frozen=True)
class AlertSet:
    alerts: tuple[Alert, ...]
    conditions: tuple[Alert, ...]

    def all(self) -> tuple[Alert, ...]:
        return self.alerts + self.conditions

    def symbols_needing_lots(self) -> set[str]:
        return {
            symbol
            for alert in self.alerts
            if alert.sell_candidate or alert.kind in LOT_KINDS
            for symbol in (alert.symbols or (alert.symbol,))
        }


def _lot_date(lot: dict) -> str:
    acquired = lot.get("acquired")
    return acquired.date().isoformat() if isinstance(acquired, datetime) else "unknown"


def _taxable_lots(results):
    """(account tail, symbol, lot) for every lot of a non-cash taxable position."""
    for result in results or []:
        if result.get("error") or (result.get("tax_bucket") or "taxable") != "taxable":
            continue
        tail = account_tail(result.get("label") or "") or "account"
        for holding in result.get("holdings") or []:
            symbol = holding.get("symbol") or ""
            if not symbol or " " in symbol or is_cash_symbol(symbol):
                continue
            lots = holding.get("lots") or []
            if not lots and holding.get("date_acquired"):
                lots = [{
                    "qty": holding.get("quantity") or 0.0,
                    "total_gain": holding.get("total_gain"),
                    "acquired": holding["date_acquired"],
                }]
            for lot in lots:
                yield tail, symbol, lot


def _lot_alerts(results, as_of: datetime) -> list[Alert]:
    policy = active_policy()
    rules = policy.trim_rules
    soon = policy.lt_soon_days
    alerts: list[Alert] = []
    losses: dict[tuple[str, str], list[tuple[str, float]]] = {}
    for tail, symbol, lot in _taxable_lots(results):
        gain = lot.get("total_gain")
        if gain is None:
            continue
        lot_date = _lot_date(lot)
        days = days_to_long_term(lot, as_of)
        is_soon = days is not None and days <= soon
        loss_soon = is_soon and gain <= policy.harvest_loss_dollars
        where = f"{symbol} lot {lot_date} in {tail}"
        if is_soon:
            lt_date = long_term_date(lot["acquired"]).date().isoformat()
            if loss_soon:
                alerts.append(Alert(
                    f"loss_lt_soon:{tail}:{symbol}:{lot_date}", "loss_lt_soon", symbol,
                    f"{where} has a {fmt_signed_money(gain)} unrealized loss and turns "
                    f"long-term on {lt_date} ({days} days). A sale before then books a "
                    "short-term loss.",
                    days_left=days,
                ))
            elif gain >= policy.lt_gain_flag_dollars:
                saving = ""
                if rules is not None:
                    saved = gain * (rules.short_term_tax_rate - rules.long_term_tax_rate)
                    saving = f" Waiting saves about {fmt_money(saved)} in estimated tax."
                alerts.append(Alert(
                    f"gain_lt_soon:{tail}:{symbol}:{lot_date}", "gain_lt_soon", symbol,
                    f"{where} has a {fmt_signed_money(gain)} unrealized gain and turns "
                    f"long-term on {lt_date} ({days} days). Wait until {lt_date} to sell it."
                    f"{saving}",
                    days_left=days,
                ))
        if gain < 0 and not loss_soon:  # a lot alerted above isn't counted again
            losses.setdefault((tail, symbol), []).append((lot_date, gain))

    today = as_of.date()
    days_left = trading_days_after(today, date(as_of.year, 12, 31))
    if as_of.month == 12 and (days_left or is_trading_day(today)):
        if days_left:
            unit = "trading day" if days_left == 1 else "trading days"
            deadline = f"{days_left} {unit} left after today"
        else:
            deadline = "Today is the last trading day"
        for (tail, symbol), rows in sorted(losses.items()):
            total = sum(gain for _date, gain in rows)
            if total <= policy.harvest_loss_dollars:
                lots = ", ".join(f"{d} {fmt_signed_money(g)}" for d, g in sorted(rows))
                alerts.append(Alert(
                    f"year_end_harvest:{tail}:{symbol}:{as_of.year}", "year_end_harvest",
                    symbol,
                    f"{symbol} in {tail} has {fmt_signed_money(total)} of unrealized taxable "
                    f"losses (lots {lots}). {deadline} to book them in {as_of.year}.",
                    days_left=days_left, day_unit="trading day",
                ))
    return alerts


def _companies(holdings):
    """One row per company (share classes combined), minus cash, options and index funds."""
    index = set(active_policy().sleeves["broad_index"])
    rows = [h for h in holdings if not is_cash_symbol(h["symbol"]) and " " not in h["symbol"]]
    return [row for row in combine_share_classes(rows) if not index & set(row["symbols"])]


def _concentration(holdings, history, accepted) -> tuple[list[Alert], list[Alert]]:
    policy = active_policy()
    rules = policy.trim_rules
    hard = rules.single_name_hard_cap_pct if rules else None
    alerts: list[Alert] = []
    conditions: list[Alert] = []
    for row in _companies(holdings):
        name, weight = "+".join(row["symbols"]), row["weight"]
        if hard is not None and weight >= hard:
            alerts.append(Alert(
                f"hard_cap:{row['symbol']}", "hard_cap", row["symbol"],
                f"{name} is {fmt_weight(weight)}, at or above the {hard:g}% hard cap.",
                True, tuple(row["symbols"]),
            ))
        elif weight >= policy.single_name_cap_pct:
            if hard is not None and accepted & set(row["symbols"]):
                continue
            conditions.append(Alert(
                f"soft_cap:{row['symbol']}", "soft_cap", row["symbol"],
                f"{name} {fmt_weight(weight)} is above the {policy.single_name_cap_pct:g}% "
                "soft limit",
            ))
    members = policy.sleeves[SLEEVE]
    weight = sum(h["weight"] for h in holdings if h["symbol"] in members)
    if weight >= policy.cluster_soft_cap_pct:
        streak = max(1, sleeve_breach_streak(history, policy.cluster_soft_cap_pct))
        alerts.append(Alert(
            "sleeve_ceiling", "sleeve_ceiling", SLEEVE,
            f"Direct AI/semi ({'+'.join(members)}) is {fmt_weight(weight)}, at or above the "
            f"{policy.cluster_soft_cap_pct:g}% ceiling ({streak} snapshots in a row).",
            True, tuple(members),
        ))
    elif weight >= policy.cluster_do_not_increase_pct:
        conditions.append(Alert(
            "sleeve_no_add", "sleeve_no_add", SLEEVE,
            f"Direct AI/semi {fmt_weight(weight)} is above the "
            f"{policy.cluster_do_not_increase_pct:g}% no-add level",
        ))
    return alerts, conditions


def _day_change(quote: Quote | None, as_of: datetime) -> str:
    """Today's move since the last close, or nothing when the quote isn't from today."""
    if (
        quote is None or quote.change_pct is None
        or quote.as_of.astimezone(ET).date() != as_of.astimezone(ET).date()
    ):
        return ""
    return f" Today's change from the prior close: {quote.change_pct:+.1f}%."


def _big_moves(holdings, history, prior_snap, as_of: datetime, quotes) -> list[Alert]:
    policy = active_policy()
    prior_rows = {row.get("symbol"): row for row in (prior_snap or {}).get("holdings") or []}
    prior_date = str((prior_snap or {}).get("date") or (prior_snap or {}).get("as_of") or "")[:10]
    alerts = []
    for h in holdings:
        symbol = h["symbol"]
        if (
            is_cash_symbol(symbol)
            or " " in symbol
            or not h.get("price")
            or h["market_value"] < policy.analyze_market_value_floor
        ):
            continue
        before = prior_rows.get(symbol)
        if before and before.get("price"):
            previous, when = float(before["price"]), prior_date
            if looks_like_split(before, h):
                continue
        else:
            series = price_series(history[:-1], symbol)
            if not series:
                continue
            when, previous = series[-1]
        change = (h["price"] / previous - 1) * 100
        if abs(change) >= policy.big_move_pct:
            since = f"since {when}" if when else "since the last packet"
            alerts.append(Alert(
                f"big_move:{symbol}:{as_of.date().isoformat()}", "big_move", symbol,
                f"{symbol} moved {change:+.1f}% {since} (${previous:,.2f} to "
                f"${h['price']:,.2f}).{_day_change(quotes.get(symbol), as_of)}",
            ))
    return alerts


def _drawdown(history) -> list[Alert]:
    signal = portfolio_signal(history)
    if signal is None:
        return []
    depth = -signal.drawdown_pct
    crossed = [step for step in active_policy().drawdown_steps_pct if depth >= step]
    if not crossed:
        return []
    step = max(crossed)
    return [Alert(
        f"drawdown:{step:g}", "drawdown", "PORTFOLIO",
        f"Portfolio is {depth:.1f}% below its tracked peak of {fmt_money(signal.peak)} "
        f"({signal.peak_date}), past the -{step:g}% step. Totals include deposits and "
        "withdrawals.",
    )]


def _position_changes(today_obs, prior_obs, as_of: datetime) -> list[Alert]:
    # The date in the key makes a second change on a later day NEW again.
    day = as_of.date().isoformat()
    return [
        Alert(
            f"position:{event['account']}:{event['symbol']}:{event['change']}:{day}",
            "position_change", event["symbol"],
            f"{event['symbol']} in {event['account']}: {event['detail']}. Possibly a trade, "
            "transfer or split; the data doesn't say which.",
        )
        for event in observed_changes(today_obs or {}, prior_obs)
    ]


def compute_alerts(
    holdings: list[dict],
    results,
    as_of: datetime,
    history: list[dict],
    prior_snap: dict | None,
    today_obs: dict | None,
    prior_obs: dict | None,
    quotes: dict[str, Quote] | None = None,
    accepted: frozenset[str] = frozenset(),
) -> AlertSet:
    """Alerts and ongoing conditions for today. ``history`` ends with today's snapshot.

    ``accepted`` names raise no soft-limit condition. The hard cap still applies to them.
    """
    alerts, conditions = _concentration(holdings, history, accepted)
    alerts += _big_moves(holdings, history, prior_snap, as_of, quotes or {})
    alerts += _drawdown(history)
    alerts += _position_changes(today_obs, prior_obs, as_of)
    alerts += _lot_alerts(results, as_of)

    return AlertSet(
        tuple(sorted(alerts, key=lambda a: (KIND_ORDER.index(a.kind), a.symbol, a.key))),
        tuple(sorted(conditions, key=lambda a: (a.kind, a.symbol, a.key))),
    )


def sell_legs(alert: Alert, results, as_of: datetime, limit: int = 3) -> list[Leg]:
    rules = active_policy().trim_rules
    if rules is None:
        return []
    return candidate_legs(results, alert.symbols or (alert.symbol,), as_of, rules)[:limit]


def format_sell_line(legs: list[Leg], name_symbols: bool = False) -> str:
    """One indented line: the cheapest shares to sell first, with tax as a share of proceeds.

    ``name_symbols`` adds each ticker, for an alert that covers more than one.
    """
    if not legs:
        return ""
    parts = []
    for leg in legs:
        if leg.tax_bucket == "taxable":
            where = f"taxable {leg.account} lot {leg.lot_acquired or 'date unknown'}"
            if leg.tax is None or not leg.value:
                tax = "basis unknown"
            else:
                tax = f"tax {leg.tax / leg.value * 100:.1f}% of proceeds"
        else:
            where = f"{'IRA' if leg.tax_bucket == 'traditional' else 'Roth'} {leg.account}"
            tax = "no tax"
        if name_symbols:
            where = f"{leg.symbol} {where}"
        parts.append(f"{where}, {fmt_qty(leg.quantity)} sh, {tax}")
    return "  Cheapest shares to sell first: " + "; ".join(parts) + "."


def load_alert_state(path: Path) -> dict[str, str]:
    """Key to first-seen date. A missing or broken file means nothing has been seen."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    seen = data.get("first_seen") if isinstance(data, dict) else None
    if not isinstance(seen, dict):
        return {}
    return {str(k): str(v) for k, v in seen.items() if isinstance(v, str)}


def track_first_seen(found: AlertSet, previous: dict[str, str], today: date) -> dict[str, str]:
    """First-seen date per key found today; a key absent today is dropped."""
    return {alert.key: previous.get(alert.key, today.isoformat()) for alert in found.all()}


def save_alert_state(path: Path, first_seen: dict[str, str]) -> None:
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, json.dumps({"first_seen": first_seen}, indent=2, sort_keys=True))
