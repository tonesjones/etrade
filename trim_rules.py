"""Owner trim rules: snapshot-history signals, the cheapest-tax sell order, and stretch checks.

Portfolio history comes from the saved ``briefings/weights_YYYY-MM-DD.json`` snapshots.
``alerts.py`` turns these signals into the packet's alerts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from get_portfolio import account_tail, term_from_lot
from market_data import Technicals
from portfolio_policy import TrimRules

_DATED_WEIGHTS = re.compile(r"^weights_(\d{4}-\d{2}-\d{2})\.json$")
# A one-step price move past 60% (or 1/0.6) with market value within 80% (or 1/0.8)
# is a split or reverse split, not a crash or a rally.
SPLIT_PRICE_RATIO = 0.6
SPLIT_VALUE_RATIO = 0.8


@dataclass(frozen=True)
class PortfolioSignal:
    total: float
    peak: float
    peak_date: str
    drawdown_pct: float
    change_5: float | None
    change_20: float | None
    snapshots: int
    first_date: str


@dataclass(frozen=True)
class Leg:
    account: str
    tax_bucket: str
    symbol: str
    lot_acquired: str | None
    quantity: float
    value: float
    gain: float | None
    term: str | None
    tax: float | None


def load_snapshot_history(briefings_dir: Path, today_snap: dict) -> list[dict]:
    """Dated weights snapshots before today's date, oldest first, then today's."""
    today = str(today_snap.get("date") or "")
    found = []
    for path in briefings_dir.glob("weights_20*.json"):
        match = _DATED_WEIGHTS.match(path.name)
        if not match or match.group(1) >= today:
            continue
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(snap, dict):
            found.append((match.group(1), snap))
    return [snap for _date, snap in sorted(found, key=lambda item: item[0])] + [today_snap]


def _change(series: list[float], steps: int) -> float | None:
    if len(series) <= steps or not series[-1 - steps]:
        return None
    return (series[-1] / series[-1 - steps] - 1) * 100


def looks_like_split(before: dict, after: dict) -> bool:
    """Price jumped or fell by the split ratio in one step while market value held."""
    price = after["price"] / before["price"]
    old_value = before.get("market_value") or 0
    value = (after.get("market_value") or 0) / old_value if old_value else 0
    moved = price < SPLIT_PRICE_RATIO or price > 1 / SPLIT_PRICE_RATIO
    held = SPLIT_VALUE_RATIO < value < 1 / SPLIT_VALUE_RATIO
    return moved and held


def price_series(history: list[dict], symbol: str) -> list[tuple[str, float]]:
    """(date, price) for a symbol, restarted after an apparent stock split."""
    series: list[tuple[str, float]] = []
    previous = None
    for snap in history:
        row = next((h for h in snap.get("holdings") or [] if h.get("symbol") == symbol), None)
        if not row or not row.get("price"):
            continue
        if previous and looks_like_split(previous, row):
            series = []
        series.append((str(snap.get("date") or ""), float(row["price"])))
        previous = row
    return series


def portfolio_signal(history: list[dict]) -> PortfolioSignal | None:
    series = [
        (str(snap.get("date") or ""), float(snap["grand_total"]))
        for snap in history
        if snap.get("grand_total")
    ]
    if not series:
        return None
    totals = [total for _date, total in series]
    peak_date, peak = max(series, key=lambda item: item[1])
    return PortfolioSignal(
        total=totals[-1],
        peak=peak,
        peak_date=peak_date,
        drawdown_pct=(totals[-1] / peak - 1) * 100,
        change_5=_change(totals, 5),
        change_20=_change(totals, 20),
        snapshots=len(series),
        first_date=series[0][0],
    )


def sleeve_breach_streak(history: list[dict], cap_pct: float) -> int:
    """Consecutive snapshots, ending today, with the direct sleeve above cap_pct."""
    streak = 0
    for snap in reversed(history):
        weight = snap.get("cluster_w")
        if weight is None or weight <= cap_pct:
            break
        streak += 1
    return streak


def _holding_lots(holding: dict) -> list[dict]:
    if holding.get("lots"):
        return holding["lots"]
    if holding.get("date_acquired"):
        return [{
            "qty": holding.get("quantity") or 0.0,
            "total_cost": holding.get("total_cost") or 0.0,
            "acquired": holding["date_acquired"],
        }]
    return []


def candidate_legs(results, symbols, as_of: datetime, rules: TrimRules) -> list[Leg]:
    """Every sellable piece of the symbols, cheapest tax per dollar first.

    IRA shares come first, then Roth (both untaxed; Roth space is kept for growth),
    then taxable lots ordered by estimated tax per dollar sold, so losses lead.
    Lots without a cost basis go last because their tax is unknown.
    """
    wanted = set(symbols)
    sheltered: list[tuple[int, Leg]] = []
    taxable: list[tuple[float, Leg]] = []
    unknown: list[Leg] = []
    for result in results or []:
        if result.get("error"):
            continue
        bucket = result.get("tax_bucket") or "taxable"
        account = account_tail(result.get("label") or "") or "account"
        for holding in result.get("holdings") or []:
            symbol = holding.get("symbol") or ""
            qty = holding.get("quantity") or 0.0
            value = holding.get("market_value") or 0.0
            if symbol not in wanted or qty <= 0 or value <= 0:
                continue
            unit = value / qty
            if bucket != "taxable":
                sheltered.append((0 if bucket == "traditional" else 1, Leg(
                    account, bucket, symbol, None, qty, value, None, None, 0.0
                )))
                continue
            for lot in _holding_lots(holding):
                lot_qty = lot.get("qty") or 0.0
                if lot_qty <= 0:
                    continue
                acquired = lot.get("acquired")
                acquired_text = acquired.date().isoformat() if acquired else None
                lot_value = lot_qty * unit
                cost = lot.get("total_cost") or 0.0
                if cost <= 0:
                    unknown.append(Leg(
                        account, bucket, symbol, acquired_text, lot_qty, lot_value, None, None, None
                    ))
                    continue
                term = term_from_lot(lot, as_of)
                gain = lot_value - cost
                rate = rules.long_term_tax_rate if term == "LT" else rules.short_term_tax_rate
                leg = Leg(
                    account, bucket, symbol, acquired_text, lot_qty, lot_value,
                    gain, term, gain * rate,
                )
                taxable.append((leg.tax / lot_value, leg))
    sheltered.sort(key=lambda item: (item[0], -item[1].value, item[1].symbol))
    taxable.sort(key=lambda item: (item[0], item[1].symbol, item[1].lot_acquired or ""))
    return [leg for _key, leg in sheltered] + [leg for _key, leg in taxable] + unknown


def stretch_hits(tech: Technicals, rules: TrimRules) -> list[str]:
    hits = []
    if tech.rsi14 is not None and tech.rsi14 >= rules.stretch_rsi:
        hits.append(f"RSI {tech.rsi14:.0f} (≥ {rules.stretch_rsi:g})")
    if tech.vs_sma50 is not None and tech.vs_sma50 >= rules.stretch_above_sma50_pct:
        hits.append(f"{tech.vs_sma50:+.0f}% vs 50-day (≥ {rules.stretch_above_sma50_pct:g}%)")
    if tech.vs_sma200 is not None and tech.vs_sma200 >= rules.stretch_above_sma200_pct:
        hits.append(f"{tech.vs_sma200:+.0f}% vs 200-day (≥ {rules.stretch_above_sma200_pct:g}%)")
    return hits
