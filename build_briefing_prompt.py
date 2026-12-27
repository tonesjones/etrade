#!/usr/bin/env python3
"""
Build the daily packet for the Duet stocks channel from LIVE E*TRADE portfolio values,
or print the standing instructions that the packet relies on.

The script does the arithmetic and decides what needs attention (alerts.py); the model
in the channel researches and judges only that. Wording lives in templates/.
"""

from __future__ import annotations

import json
import re
import sys
from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from alerts import (
    AlertSet,
    compute_alerts,
    format_sell_line,
    load_alert_state,
    save_alert_state,
    sell_legs,
    track_first_seen,
)
from band_bx import (
    EMPTY_STATE,
    BandState,
    format_band_bx,
    format_status_changes,
    load_band_state,
    next_state,
    read_symbol,
    save_band_state,
)
from briefing_formatting import fmt_money, fmt_qty, fmt_weight
from briefing_snapshots import (  # noqa: F401 - re-exported for callers and tests
    load_prior_observation,
    load_prior_snapshot,
    observation_snapshot_dict,
    observed_changes,
    parse_snapshot_from_prompt,
    save_observation_snapshot,
    save_weights_snapshot,
    snapshot_dict,
)
from get_portfolio import (
    AuthExpiredError,
    PortfolioDataError,
    account_tail,
    atomic_write_text,
    copy_to_clipboard,
    days_to_long_term,
    fetch_portfolio_block,
    fetch_snps_quote,
    fmt_signed_money,
    fmt_signed_pct,
    is_cash_symbol,
    long_term_date,
    lot_term_conflict,
    lot_term_split,
    save_portfolio_block,
    term_from_lot,
)
from market_calendar import last_completed_session, last_trading_day
from market_data import MARKET_SYMBOLS, MAX_QUOTE_AGE_DAYS, Quote, fetch_quotes, is_stale
from portfolio_policy import active_policy, load_policy, set_active_policy
from price_history import fetch_history, fetch_sectors
from sec_financials import EMAIL_KEY, contact_email, fetch_financials
from setup_lots import load_setup_lots
from trim_rules import load_snapshot_history, portfolio_signal
from watchlist import (
    KEY_PREFIX,
    SEC_PREFIX,
    evaluate_watchlist,
    format_watchlist,
    parse_watchlist,
)

PROJECT_ROOT = Path(__file__).resolve().parent
OUT_DIR = PROJECT_ROOT / "prompts"
BRIEFINGS_DIR = PROJECT_ROOT / "briefings"
CONTEXT_PATH = PROJECT_ROOT / "portfolio_context.json"
MANUAL_HOLDINGS_PATH = PROJECT_ROOT / "docs" / "manual-stock-plan-holdings.md"
PACKET_TEMPLATE_PATH = PROJECT_ROOT / "templates" / "daily_packet.md"
INSTRUCTIONS_TEMPLATE_PATH = PROJECT_ROOT / "templates" / "channel_instructions.md"
ALERT_STATE_NAME = "alert_state.json"
SETUP_LOTS_PATH = PROJECT_ROOT / "setup_lots.json"
BAND_STATE_NAME = "band_bx_state.json"
COPY_FAILED = 3  # exit code: the output was written, but not copied
FULL_SEPARATOR = "\n\n---\n\n"


@dataclass(frozen=True)
class BriefingBuildResult:
    packet: str
    weights_snapshot: dict
    observation_snapshot: dict
    first_seen: dict
    band_state: BandState = EMPTY_STATE
    incomplete: bool = False


class ContextFileError(PortfolioDataError):
    """portfolio_context.json exists but can't be used."""


def load_portfolio_context(path: Path | None = None) -> dict:
    """The owner's profile, watchlist and research. No file means an empty context.

    A broken file raises, because a packet without the watchlist and the accepted names
    looks complete.
    """
    path = path or CONTEXT_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ContextFileError(f"{path.name} isn't readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ContextFileError(f"{path.name} must contain a JSON object")
    return data


def accepted_above_soft_limit(context: dict) -> frozenset[str]:
    """Tickers the owner chose to hold above the soft limit. Anything malformed is ignored."""
    raw = context.get("accept_above_soft_limit")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(s.strip().upper() for s in raw if isinstance(s, str) and s.strip())


def load_manual_holdings(path: Path = MANUAL_HOLDINGS_PATH) -> dict | None:
    """Parse the owner-maintained Markdown table without duplicating its data."""
    if not path.exists():
        return None
    lots = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 6 or cells[0].upper() != "SNPS":
            continue
        try:
            shares = float(cells[3].replace(",", ""))
            basis = float(cells[4].replace("$", "").replace(",", ""))
            datetime.fromisoformat(cells[1])
        except ValueError as exc:
            raise PortfolioDataError(f"Invalid manual stock-plan row: {line}") from exc
        lots.append({
            "symbol": "SNPS",
            "acquired": cells[1],
            "benefit_type": cells[2],
            "shares": shares,
            "estimated_basis_per_share": basis,
            "capital_gains_status": cells[5],
        })
    if not lots:
        raise PortfolioDataError(f"No SNPS lots found in {path}")
    return {
        "source": str(path),
        "lots": lots,
        "total_shares": sum(lot["shares"] for lot in lots),
    }


def _manual_is_api_covered(manual: dict, results: list[dict] | None) -> bool:
    expected = manual["total_shares"]
    expected_lots = sorted((lot["acquired"], lot["shares"]) for lot in manual["lots"])
    for result in results or []:
        for holding in result.get("holdings") or []:
            if (holding.get("symbol") or "").upper() != "SNPS":
                continue
            if abs((holding.get("quantity") or 0.0) - expected) > 1e-6:
                continue
            api_lots = []
            for lot in holding.get("lots") or []:
                acquired = lot.get("acquired")
                if isinstance(acquired, datetime):
                    acquired = acquired.date().isoformat()
                elif acquired:
                    acquired = str(acquired)[:10]
                api_lots.append((acquired or "", lot.get("qty") or 0.0))
            if sorted(api_lots) == expected_lots:
                return True
    return False
def format_manual_supplement(
    manual: dict | None,
    results: list[dict] | None,
    api_total: float,
    as_of: datetime,
    quote: tuple[float, datetime] | None = None,
    quote_error: Exception | None = None,
    with_lots: bool = False,
) -> tuple[str, dict]:
    """Compact SNPS stock-plan lines (outside the API accounts) and the identity data.

    The lot table is added only when ``with_lots`` is set, which the build does when
    SNPS has an alert. Returns empty text when no manual file is configured.
    """
    if not manual:
        return "", {"coverage": "missing", "lots": [], "price": None, "price_as_of": None}
    identity = {
        "coverage": "manual",
        "lots": manual["lots"],
        "total_shares": manual["total_shares"],
        "price": None,
        "price_as_of": None,
        "quote_price": None,
        "quote_timestamp": None,
    }
    if _manual_is_api_covered(manual, results):
        identity["coverage"] = "api"
        return (
            f"- The {fmt_qty(manual['total_shares'])} stock-plan SNPS shares are already "
            "covered by an API holding with the same quantity, so they are not added again.",
            identity,
        )

    api_snps = [
        holding
        for result in results or []
        for holding in result.get("holdings") or []
        if (holding.get("symbol") or "").upper() == "SNPS" and (holding.get("price") or 0) > 0
    ]
    price = float(api_snps[0]["price"]) if api_snps else None
    price_as_of = as_of if price is not None else None
    quote_price = quote_timestamp = None
    if price is None and quote is not None:
        quote_price, quote_timestamp = quote
        if quote_price > 0 and isinstance(quote_timestamp, datetime):
            price = float(quote_price)
            price_as_of = quote_timestamp
        else:
            quote_price = quote_timestamp = None
    lines = [
        f"- **{fmt_qty(manual['total_shares'])} SNPS** in {len(manual['lots'])} owner-maintained "
        "stock-plan lots, outside the API accounts. Estimated basis is unverified."
    ]
    if price is None:
        if quote_error is not None:
            detail = " ".join(str(quote_error).split())
            detail = re.sub(
                r"(?i)\b(consumer[_ -]?(?:key|secret)|access[_ -]?token(?:[_ -]?secret)?|oauth[_ -]?token)\b\s*[:=]\s*[^,;\s]+",
                r"\1=[redacted]",
                detail,
            )[:180]
            reason = f"{type(quote_error).__name__}: {detail}" if detail else type(quote_error).__name__
            lines.append(f"- Quote failed: combined exposure incomplete ({reason}).")
        else:
            lines.append("- No current SNPS price: combined exposure incomplete.")
    else:
        manual_value = manual["total_shares"] * price
        api_snps_value = sum(h.get("market_value") or 0.0 for h in api_snps)
        combined_total = api_total + manual_value
        combined_snps = api_snps_value + manual_value
        identity.update({
            "price": price,
            "price_as_of": price_as_of.isoformat(),
            "quote_price": quote_price,
            "quote_timestamp": quote_timestamp.isoformat() if quote_timestamp else None,
        })
        lines.append(
            f"- ${price:,.2f} at {price_as_of:%Y-%m-%d %H:%M %Z}: stock-plan value "
            f"{fmt_money(manual_value)}. Combined total {fmt_money(combined_total)}; combined "
            f"SNPS exposure {fmt_money(combined_snps)} ({combined_snps / combined_total * 100:.1f}%)."
        )
    if with_lots:
        lines += [
            "",
            "| Acquired | Type | Shares | Estimated basis/share |",
            "|---|---|---:|---:|",
        ]
        lines.extend(
            f"| {lot['acquired']} | {lot['benefit_type']} | {fmt_qty(lot['shares'])} | "
            f"${lot['estimated_basis_per_share']:,.2f} unverified |"
            for lot in manual["lots"]
        )
    return "\n".join(lines), identity


def format_owner_profile(context: dict) -> str:
    profile = context.get("owner_profile")
    if not isinstance(profile, dict):
        return "_Not supplied. Treat horizon, liquidity reserve, withdrawals, tax rate, external balance sheet, and hard limits as UNKNOWN._"
    fields = [
        ("Horizon", "horizon"),
        ("Liquidity reserve", "liquidity_reserve"),
        ("Planned withdrawals", "planned_withdrawals"),
        ("Marginal tax rate", "marginal_tax_rate"),
        ("External assets / liabilities", "external_assets_liabilities"),
        ("Hard loss limit", "hard_loss_limit"),
        ("Hard position limit", "hard_position_limit"),
        ("Wash-sale scope", "wash_sale_scope"),
    ]
    lines = [f"- **{label}:** {profile.get(key) or 'UNKNOWN'}" for label, key in fields]
    preferences = profile.get("preferences")
    if isinstance(preferences, list) and preferences:
        lines.append("- **Preferences:**")
        lines.extend(f"  - {item}" for item in preferences)
    return "\n".join(lines)


def format_research_records(context: dict) -> str:
    records = context.get("research")
    if not isinstance(records, dict) or not records:
        return "_No maintained research records supplied. Do not label a holding KEEP because its thesis is presumed intact._"
    rows = []
    for ticker, record in sorted(records.items()):
        if not isinstance(record, dict):
            continue
        sources = record.get("sources") or []
        if not isinstance(sources, list):
            sources = [sources]
        rows.append(
            "| {ticker} | {reviewed} | {view} | {basis} | {valuation} | {sources} | {trigger} | {missing} |".format(
                ticker=ticker.upper(),
                reviewed=record.get("reviewed_at") or "UNKNOWN",
                view=record.get("fundamental_view") or "UNKNOWN",
                basis=record.get("decision_basis") or "UNKNOWN",
                valuation=record.get("valuation_or_entry") or "UNKNOWN",
                sources="; ".join(map(str, sources)) or "UNKNOWN",
                trigger=record.get("decision_trigger") or "UNKNOWN",
                missing=record.get("missing_information") or "none recorded",
            )
        )
    if not rows:
        return "_No usable research records supplied._"
    return (
        "| Ticker | Reviewed | Fundamental view | Decision basis | Valuation / entry | Sources | Decision trigger | Missing information |\n"
        "|---|---|---|---|---|---|---|---|\n"
        + "\n".join(rows)
    )


def format_context_block(context: dict) -> str:
    """Owner profile always; research notes only when supplied."""
    profile = context.get("owner_profile")
    filled = isinstance(profile, dict) and any(
        str(value).strip().upper() not in ("", "UNKNOWN", "[]") for value in profile.values()
    )
    if filled:
        parts = ["**Owner profile** (user-maintained; treat blanks as UNKNOWN):\n" + format_owner_profile(context)]
    else:
        parts = [
            "**Owner profile:** not supplied. Treat horizon, tax rate, liquidity needs, and hard "
            "limits as UNKNOWN; flag one only where it would change a sale or a purchase."
        ]
    if isinstance(context.get("research"), dict) and context["research"]:
        parts.append(
            f"**My research notes** (updated {context.get('updated_at', 'date not recorded')}; "
            "start from these and refresh anything dated before the last packet):\n"
            + format_research_records(context)
        )
    return "\n\n".join(parts)


def consolidate(results, grand_total: float):
    by_sym: dict[str, dict] = defaultdict(
        lambda: {
            "market_value": 0.0,
            "price": 0.0,
            "qty": 0.0,
            "total_cost": 0.0,
            "total_gain": 0.0,
            "cost_known": False,
            "gain_known": False,
            "cost_complete": True,
            "gain_complete": True,
            "price_paid_num": 0.0,
            "price_paid_den": 0.0,
            "lots": [],
            "tax_buckets": set(),
            "taxable_mv": 0.0,
            "ira_mv": 0.0,
            "roth_mv": 0.0,
        }
    )
    accounts = []
    for r in results:
        if r.get("error"):
            continue
        bucket = r.get("tax_bucket") or "taxable"
        accounts.append(
            {
                "label": r["label"],
                "total": r["total_value"],
                "tax_bucket": bucket,
            }
        )
        for h in r["holdings"]:
            s = h["symbol"]
            d = by_sym[s]
            d["market_value"] += h["market_value"]
            d["price"] = h["price"]
            qty = h.get("quantity") or 0.0
            d["qty"] += qty
            if h.get("total_cost"):
                d["total_cost"] += h["total_cost"]
                d["cost_known"] = True
            else:
                d["cost_complete"] = False
            if h.get("total_gain") is not None:
                d["total_gain"] += h["total_gain"]
                d["gain_known"] = True
            else:
                d["gain_complete"] = False
            paid = h.get("price_paid")
            if paid and qty:
                d["price_paid_num"] += paid * qty
                d["price_paid_den"] += qty
            if h.get("lots"):
                d["lots"].extend(h["lots"])
            elif h.get("date_acquired"):
                d["lots"].append(
                    {
                        "qty": qty,
                        "total_cost": h.get("total_cost") or 0.0,
                        "total_gain": h.get("total_gain") or 0.0,
                        "market_value": h.get("market_value") or 0.0,
                        "acquired": h["date_acquired"],
                    }
                )
            d["tax_buckets"].add(bucket)
            if bucket == "taxable":
                d["taxable_mv"] += h["market_value"]
            elif bucket == "roth":
                d["roth_mv"] += h["market_value"]
            else:
                d["ira_mv"] += h["market_value"]

    holdings = []
    for sym, d in sorted(by_sym.items(), key=lambda x: -x[1]["market_value"]):
        mv = d["market_value"]
        w = (mv / grand_total * 100) if grand_total else 0
        qty = d["qty"]
        cost_complete = d["cost_known"] and d["cost_complete"]
        gain_complete = d["gain_known"] and d["gain_complete"]
        cps = (d["total_cost"] / qty) if qty and cost_complete else None
        paid = d["price_paid_num"] / d["price_paid_den"] if d["price_paid_den"] else None
        tgp = (
            100.0 * d["total_gain"] / d["total_cost"]
            if cost_complete and gain_complete and d["total_cost"]
            else None
        )
        holdings.append(
            {
                "symbol": sym,
                "market_value": mv,
                "weight": w,
                "price": d["price"],
                "alias": active_policy().aliases.get(sym),
                "quantity": qty,
                "cost_per_share": cps,
                "price_paid": paid,
                "total_cost": d["total_cost"] if cost_complete else None,
                "total_gain": d["total_gain"] if gain_complete else None,
                "total_gain_pct": tgp,
                "lots": d["lots"],
                "tax_buckets": d["tax_buckets"],
                "taxable_mv": d["taxable_mv"],
                "ira_mv": d["ira_mv"],
                "roth_mv": d["roth_mv"],
            }
        )
    return holdings, accounts


def taxable_gain_by_term(results, as_of: datetime) -> dict[str, dict[str, float]]:
    """Unrealized taxable lot gain per symbol by term, plus value whose term or gain is unknown.

    Lot gains are marked separately from the position, so LT + ST can differ slightly
    from the position P/L; that timing gap is not reported as an unknown term.
    """
    out: dict[str, dict[str, float]] = defaultdict(
        lambda: dict.fromkeys(("LT", "ST", "unk_mv", "unk_gain_mv"), 0.0)
    )
    for result in results or []:
        if result.get("error") or (result.get("tax_bucket") or "taxable") != "taxable":
            continue
        for h in result.get("holdings") or []:
            symbol = h.get("symbol") or ""
            if not symbol or is_cash_symbol(symbol):
                continue
            split = lot_term_split(h, as_of)
            row = out[symbol]
            row["LT"] += split["lt_gain"]
            row["ST"] += split["st_gain"]
            row["unk_mv"] += split["unk_mv"]
            row["unk_gain_mv"] += split["unk_gain_mv"]
    return out


def _held_in(h: dict) -> str:
    parts = [
        (name, h.get(key) or 0.0)
        for name, key in (("taxable", "taxable_mv"), ("IRA", "ira_mv"), ("Roth", "roth_mv"))
        if h.get(key)
    ]
    if len(parts) == 1:
        return parts[0][0]
    return " · ".join(f"{name} {fmt_money(mv)}" for name, mv in parts)


def _quote_cells(quote: Quote | None, today) -> tuple[str, str]:
    """Day change and distance from the 52-week high; a dash when missing or stale."""
    if quote is None or is_stale(quote, today):
        return "—", "—"
    day = "—" if quote.change_pct is None else f"{quote.change_pct:+.1f}%"
    return day, f"{quote.from_52w_high:+.0f}%"


def format_holdings_table(
    holdings: list[dict],
    results,
    as_of: datetime,
    quotes: dict[str, Quote] | None = None,
) -> str:
    """One row per ticker: weight, value, P/L, account split, taxable gain by term, quote."""
    gains = taxable_gain_by_term(results, as_of)
    quotes = quotes or {}
    rows = []
    for h in holdings:
        symbol = h["symbol"]
        # abs(): a short option has negative value and must still be shown.
        if is_cash_symbol(symbol) or abs(h["market_value"]) < 50:
            continue
        alias = f" ({h['alias']})" if h.get("alias") else ""
        tg, tgp = h.get("total_gain"), h.get("total_gain_pct")
        pl = "—"
        if tg is not None:
            pl = fmt_signed_money(tg) + (f" ({fmt_signed_pct(tgp)})" if tgp is not None else "")
        term = gains.get(symbol)
        taxable = "—"
        if term:
            parts = [
                f"{key} {fmt_signed_money(term[key])}" for key in ("LT", "ST") if abs(term[key]) >= 1
            ]
            if term["unk_mv"] >= 1:
                parts.append(f"term unknown on {fmt_money(term['unk_mv'])} of value")
            if term["unk_gain_mv"] >= 1:
                parts.append(f"gain unknown on {fmt_money(term['unk_gain_mv'])} of value")
            taxable = " · ".join(parts) or "≈ $0"
        day, from_high = _quote_cells(quotes.get(symbol), as_of.date())
        rows.append(
            f"| {symbol}{alias} | {fmt_weight(h['weight'])} | {fmt_money(h['market_value'])} | "
            f"{pl} | {_held_in(h)} | {taxable} | {day} | {from_high} |"
        )
    if not rows:
        return "_No non-cash holdings._"
    return (
        "| Ticker | Weight | Value | P/L | Held in | Taxable gain by term | Day | From high |\n"
        "|---|---:|---:|---:|---|---|---:|---:|\n" + "\n".join(rows)
    )


def format_focus_lots(results, symbols, as_of: datetime) -> str:
    """Taxable lots for the named symbols, so a proposed sale can name the exact lot."""
    wanted = set(symbols)
    rows = []
    for result in results or []:
        if result.get("error") or (result.get("tax_bucket") or "taxable") != "taxable":
            continue
        acct = account_tail(result.get("label") or "")
        for h in result.get("holdings") or []:
            if h.get("symbol") not in wanted:
                continue
            lots = h.get("lots") or []
            if not lots and h.get("date_acquired"):
                lots = [
                    {
                        "qty": h.get("quantity") or 0.0,
                        "total_cost": h.get("total_cost") or 0.0,
                        "total_gain": h.get("total_gain"),
                        "acquired": h["date_acquired"],
                    }
                ]
            for lot in lots:
                gain = lot.get("total_gain")
                qty = lot.get("qty") or 0.0
                cost = lot.get("total_cost") or 0.0
                per_share = lot.get("price") or (cost / qty if qty else None)
                acquired = lot.get("acquired")
                term = term_from_lot(lot, as_of)
                if lot_term_conflict(lot, as_of):
                    term += " ⚠ E*TRADE term code disagrees; verify before selling"
                days = days_to_long_term(lot, as_of)
                to_lt = (
                    f"{days}d ({long_term_date(acquired).date().isoformat()})"
                    if days is not None
                    else ("—" if term.startswith("LT") else "unknown")
                )
                rows.append(
                    (
                        h["symbol"],
                        acquired.date().isoformat() if acquired else "",
                        f"| {h['symbol']} | {acct} | "
                        f"{acquired.strftime('%Y-%m-%d') if acquired else '—'} | {fmt_qty(qty)} | "
                        f"{f'${per_share:,.2f}' if per_share else '—'} | "
                        f"{'—' if gain is None else fmt_signed_money(gain)} | "
                        f"{term} | {to_lt} |",
                    )
                )
    if not rows:
        return ""
    rows.sort(key=lambda row: (row[0], row[1]))
    return (
        "| Ticker | Acct | Acquired | Qty | Cost/share | Unrealized | Term | Turns LT in |\n"
        "|---|---|---|---:|---:|---:|---|---|\n" + "\n".join(row[2] for row in rows)
    )


def sleeve_stats(holdings: list[dict], symbols: tuple[str, ...], total: float):
    members = [h for h in holdings if h["symbol"] in symbols]
    mv = sum(h["market_value"] for h in members)
    w = (mv / total * 100) if total else 0.0
    return mv, w, [h["symbol"] for h in members]


def top5_noncash_weight(values: dict[str, float], total: float) -> float:
    """Top-5 concentration over non-cash positions (cash is not concentration risk)."""
    if total <= 0:
        return 0.0
    ranked = sorted((v for s, v in values.items() if not is_cash_symbol(s)), reverse=True)
    return sum(ranked[:5]) / total * 100


def _render(path: Path, **fields) -> str:
    """Fill a template's ``{placeholders}``; collapse the blank lines empty sections leave."""
    text = path.read_text(encoding="utf-8").format(**fields)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def render_instructions(context: dict) -> str:
    """Standing channel instructions from policy limits and the owner's private context."""
    policy = active_policy()
    rules = policy.trim_rules
    accepted = ", ".join(sorted(accepted_above_soft_limit(context))) if rules else ""
    return _render(
        INSTRUCTIONS_TEMPLATE_PATH,
        single_name_cap=policy.single_name_cap_pct,
        hard_cap=rules.single_name_hard_cap_pct if rules else 100.0,
        cluster_no_add=policy.cluster_do_not_increase_pct,
        cluster_soft_cap=policy.cluster_soft_cap_pct,
        risk_off_glide=policy.risk_off_glide_pct,
        direct_members=", ".join(policy.sleeves["direct_ai_semi"]),
        broad_members=", ".join(policy.sleeves["broad_ai_cycle"]),
        accepted_names=(
            f" I accept {accepted} above the soft limit for now, so don't bring up that weight "
            "until it reaches the hard cap, unless you suggest buying more." if accepted else ""
        ),
        owner_profile=format_context_block(context),
    )


def _section(heading: str, body: str) -> str:
    return f"## {heading}\n\n{body}" if body else ""


def format_act_today(found: AlertSet, first_seen: dict, results, as_of: datetime) -> str:
    today = as_of.date().isoformat()
    new_lines: list[str] = []
    old_lines: list[str] = []
    for alert in found.alerts:
        seen = first_seen.get(alert.key, today)
        if seen >= today or alert.deadline_near:
            label = "NEW"
            if alert.deadline_near:
                label += f" · {alert.deadline_label}"
            new_lines.append(f"- **{label} · {alert.symbol}:** {alert.text}")
            if alert.sell_candidate:
                sell = format_sell_line(
                    sell_legs(alert, results, as_of), name_symbols=len(alert.symbols) > 1
                )
                if sell:
                    new_lines.append(sell)
        else:
            old_lines.append(f"- ongoing since {seen} · {alert.symbol}: {alert.text}")
    return "\n".join([*new_lines, *old_lines]) or "_No alerts today._"


def format_ongoing(found: AlertSet, first_seen: dict, today: str) -> str:
    return "\n".join(
        f"- {condition.text} (since {first_seen.get(condition.key, today)})."
        for condition in found.conditions
    )


def format_cash_by_account(results) -> str:
    lines = []
    for result in results or []:
        if result.get("error"):
            continue
        cash: dict[str, float] = defaultdict(float)
        for holding in result.get("holdings") or []:
            symbol = holding.get("symbol") or ""
            if is_cash_symbol(symbol):
                cash[symbol] += holding.get("market_value") or 0.0
        if not any(value >= 1 for value in cash.values()):
            continue
        label = result.get("label") or ""
        name = label.split(" / ")[0].split(" (")[0]
        tail = account_tail(label)
        shown = f"{name} {tail}" if tail and tail not in name else name
        kind = {"traditional": "IRA", "roth": "Roth"}.get(result.get("tax_bucket"), "taxable")
        ordered = sorted(cash, key=lambda s: (s != "CASH", s))
        amounts = " · ".join(f"{symbol} {fmt_money(cash[symbol])}" for symbol in ordered)
        lines.append(f"- {shown} ({kind}): {amounts}")
    return "\n".join(lines) or "_No cash or cash equivalents in the API accounts._"


EARNINGS_WINDOW_DAYS = 14


def format_earnings(quotes: dict[str, Quote], held: set[str], watched: set[str], today) -> str:
    """Names that report soon, by date. One warning line when E*TRADE gave no dates at all."""
    names = sorted(held | watched)
    dates = {
        s: day for s in names
        if s in quotes and (day := quotes[s].next_earnings) and day >= today
    }
    if names and not dates:
        return "- E*TRADE returned no coming earnings dates."
    by_day: dict = defaultdict(list)
    for symbol, day in dates.items():
        if (day - today).days <= EARNINGS_WINDOW_DAYS:
            by_day[day].append(f"{symbol} ({'held' if symbol in held else 'watchlist'})")
    lines = []
    for day in sorted(by_day):
        days = (day - today).days
        when = "today" if days == 0 else f"in {days} day{'s' if days > 1 else ''}"
        lines.append(f"- {day.isoformat()} ({when}): {', '.join(by_day[day])}")
    return "\n".join(lines)


MAX_PROBLEMS_SHOWN = 4


def format_market(quotes: dict[str, Quote], problems, history, as_of: datetime) -> str:
    lines = []
    for symbol in MARKET_SYMBOLS:
        quote = quotes.get(symbol)
        if quote is None:
            continue
        parts = [f"${quote.last:,.2f}"]
        if quote.change_pct is not None:
            parts.append(f"{quote.change_pct:+.1f}% on the day")
        high = f"${quote.high52:,.2f}"
        if quote.high52_date:
            high += f" on {quote.high52_date.isoformat()}"
        parts.append(f"{quote.from_52w_high:+.1f}% from its 52-week high ({high})")
        stale = f" Stale: the quote is more than {MAX_QUOTE_AGE_DAYS} days old." if is_stale(
            quote, as_of.date()
        ) else ""
        lines.append(f"- **{symbol}:** {', '.join(parts)}.{stale}")
    if not lines or problems:
        shown = list(problems[:MAX_PROBLEMS_SHOWN])
        if len(problems) > MAX_PROBLEMS_SHOWN:
            shown.append(f"{len(problems) - MAX_PROBLEMS_SHOWN} more")
        lines.append("- Quotes unavailable: " + ("; ".join(shown) if shown else "none loaded") + ".")
    signal = portfolio_signal(history)
    if signal is not None:
        lines.append(
            f"- **Portfolio:** {signal.drawdown_pct:.1f}% from its tracked peak of "
            f"{fmt_money(signal.peak)} on {signal.peak_date} (now {fmt_money(signal.total)}; "
            "totals include deposits and withdrawals)."
        )
    return "\n".join(lines)


def build_briefing(
    holdings: list[dict],
    accounts: list[dict],
    grand_total: float,
    as_of: datetime,
    portfolio_block: str,
    results=None,
    live_build: bool = False,
    quotes: dict[str, Quote] | None = None,
    quote_problems=(),
) -> BriefingBuildResult:
    policy = active_policy()
    failed = [r.get("label") or "an account" for r in results or [] if r.get("error")]
    manual = load_manual_holdings()
    quote = None
    quote_error = None
    has_api_snps_price = any(
        (holding.get("symbol") or "").upper() == "SNPS"
        and (holding.get("price") or 0) > 0
        for result in results or []
        for holding in result.get("holdings") or []
    )
    if (live_build and manual and not _manual_is_api_covered(manual, results)
            and not has_api_snps_price):
        try:
            quote = fetch_snps_quote()
        except Exception as exc:
            quote_error = exc

    cluster_mv, cluster_w, _ = sleeve_stats(holdings, policy.sleeves["direct_ai_semi"], grand_total)
    _broad_mv, broad_w, _ = sleeve_stats(holdings, policy.sleeves["broad_ai_cycle"], grand_total)
    cash_mv = sum(h["market_value"] for h in holdings if is_cash_symbol(h["symbol"]))
    cash_w = (cash_mv / grand_total * 100) if grand_total else 0.0
    top5_w = top5_noncash_weight({h["symbol"]: h["market_value"] for h in holdings}, grand_total)
    if cluster_w >= policy.cluster_soft_cap_pct:
        cluster_status = f"above the {policy.cluster_soft_cap_pct:g}% ceiling"
    elif cluster_w >= policy.cluster_do_not_increase_pct:
        cluster_status = f"at the {policy.cluster_do_not_increase_pct:g}% no-add level"
    else:
        cluster_status = "within ceiling"

    today_snap = snapshot_dict(
        holdings,
        {
            "grand_total": grand_total,
            "cluster_w": cluster_w,
            "broad_w": broad_w,
            "cash_w": cash_w,
            "top5_w": top5_w,
        },
        as_of,
    )
    prior_snap, _prior_label = load_prior_snapshot(as_of, BRIEFINGS_DIR, OUT_DIR)
    today_observation = observation_snapshot_dict(results, as_of)
    prior_observation, _ = load_prior_observation(as_of, BRIEFINGS_DIR)
    if failed:
        prior_observation = None  # a missing account would look like sold positions
    context = load_portfolio_context()
    watch_entries = parse_watchlist(context)
    watched = {entry.symbol for entry in watch_entries}
    held = {
        h["symbol"] for h in holdings
        if not is_cash_symbol(h["symbol"]) and " " not in h["symbol"]
        and abs(h["market_value"]) >= 50
    }
    if manual:
        held.add("SNPS")
    quote_problems = list(quote_problems)
    if quotes is None:
        quotes = {}
        if live_build:
            quotes, quote_problems = fetch_quotes(
                [h["symbol"] for h in holdings]
                + list(MARKET_SYMBOLS)
                + [entry.symbol for entry in watch_entries]
                + sorted(held)
            )
    history = load_snapshot_history(BRIEFINGS_DIR, today_snap)
    found = compute_alerts(
        holdings, results, as_of, history, prior_snap, today_observation,
        prior_observation, quotes, accepted_above_soft_limit(context),
    )
    saved_state = load_alert_state(BRIEFINGS_DIR / ALERT_STATE_NAME)
    first_seen = track_first_seen(found, saved_state, as_of.date())
    zone = evaluate_watchlist(watch_entries, quotes, as_of.date())
    for key in zone.keys():
        first_seen[key] = saved_state.get(key, as_of.date().isoformat())
    # A day without a quote doesn't end a stay in the zone.
    for key in (prefix + s for s in zone.missing for prefix in (KEY_PREFIX, SEC_PREFIX)):
        if key in saved_state:
            first_seen[key] = saved_state[key]

    saved_band = load_band_state(OUT_DIR / BAND_STATE_NAME)
    sectors = saved_band.sectors
    histories, history_problems = {}, []
    if live_build:
        histories, history_problems = fetch_history(
            held | watched, as_of, quotes
        )
        sectors = fetch_sectors(histories, sectors)
    today = as_of.date()
    financials, financial_problems = {}, []
    if live_build:
        # Shown once per stay in the zone, because the channel keeps earlier packets.
        # A name shown today is asked for again, so a same-day rebuild carries it too.
        in_zone = [entry.symbol for entry, _quote in zone.in_zone]
        shown = {
            symbol: day for symbol in in_zone
            if (day := saved_state.get(SEC_PREFIX + symbol, "")) and day < today.isoformat()
        }
        financials, financial_problems = fetch_financials(
            [symbol for symbol in in_zone if symbol not in shown], today
        )
        shown |= dict.fromkeys(financials, today.isoformat())
        first_seen |= {SEC_PREFIX + symbol: day for symbol, day in shown.items()}
    readings = [read_symbol(symbol, series, today) for symbol, series in histories.items()]
    band_state = next_state(saved_band, readings, sectors, held, today)
    setup_lots, lot_problems = load_setup_lots(SETUP_LOTS_PATH)
    lot_problems += [
        f"{ticker} is tagged but isn't a current holding"
        for ticker in sorted({lot.ticker for lot in setup_lots} - held)
    ]
    setup_lots = [lot for lot in setup_lots if lot.ticker in held]

    prior_date = str((prior_snap or {}).get("date") or (prior_snap or {}).get("as_of") or "")[:10]
    coverage_note = (
        f"Compared with the packet from {prior_date}." if prior_date
        else "First packet: nothing to compare with."
    )
    incomplete_note = (
        f"**INCOMPLETE DATA: do not size trades from this packet.** Not loaded: "
        f"{', '.join(failed)}. Totals, weights, drawdown and alerts leave out "
        f"{'that account' if len(failed) == 1 else 'those accounts'}, and position changes "
        "aren't checked." if failed else ""
    )
    totals_line = (
        f"**Totals:** E*TRADE {fmt_money(grand_total)} · cash and equivalents "
        f"{fmt_money(cash_mv)} ({fmt_weight(cash_w)}) · direct AI/semi {fmt_weight(cluster_w)} "
        f"({cluster_status}) · broad AI-cycle {fmt_weight(broad_w)} · top-5 {fmt_weight(top5_w)}"
    )
    lot_symbols = sorted(found.symbols_needing_lots())
    lots_table = format_focus_lots(results, lot_symbols, as_of) if lot_symbols else ""
    stock_plan, _identity = format_manual_supplement(
        manual, results, grand_total, as_of, quote=quote, quote_error=quote_error,
        with_lots=any(alert.symbol == "SNPS" for alert in found.alerts),
    )
    packet = _render(
        PACKET_TEMPLATE_PATH,
        incomplete_note=incomplete_note,
        as_of_str=as_of.strftime("%Y-%m-%d %H:%M"),
        as_of_tz=as_of.tzname() or "ET",
        coverage_note=coverage_note,
        totals_line=totals_line,
        act_today_section=_section(
            "Act today", format_act_today(found, first_seen, results, as_of)
        ),
        status_section=_section(
            "Breakdowns and recoveries (info only)",
            format_status_changes(readings, band_state, today),
        ),
        ongoing_section=_section(
            "Ongoing", format_ongoing(found, first_seen, as_of.date().isoformat())
        ),
        holdings_section=_section(
            "Holdings", format_holdings_table(holdings, results, as_of, quotes)
        ),
        alert_lots_section=_section(
            "Lots behind today's alerts",
            ("Identify a lot by account and acquired date.\n\n" + lots_table) if lots_table else "",
        ),
        cash_section=_section("Cash to deploy", format_cash_by_account(results)),
        watchlist_section=_section(
            "Watchlist in a buy zone",
            format_watchlist(
                zone, holdings, first_seen, today, financials, financial_problems
            ),
        ),
        earnings_section=_section(
            f"Earnings in the next {EARNINGS_WINDOW_DAYS} days",
            format_earnings(quotes, held, watched, today),
        ),
        market_section=_section(
            "Market", format_market(quotes, quote_problems, history, as_of)
        ),
        stock_plan_section=_section("Stock plan (outside the API accounts)", stock_plan),
        band_bx_section=_section(
            "Band + BX pullback check (estimates)",
            format_band_bx(
                readings, history_problems, band_state, today, last_trading_day(as_of),
                last_completed_session(as_of), setup_lots, lot_problems,
            ),
        ),
    )
    return BriefingBuildResult(
        packet=packet,
        weights_snapshot=today_snap,
        observation_snapshot=today_observation,
        first_seen=first_seen,
        band_state=band_state,
        incomplete=bool(failed),
    )


def build_packet(
    holdings: list[dict],
    accounts: list[dict],
    grand_total: float,
    as_of: datetime,
    portfolio_block: str,
    results=None,
) -> str:
    """Packet text only, for callers that don't need the snapshots."""
    return build_briefing(
        holdings, accounts, grand_total, as_of, portfolio_block, results=results
    ).packet


def save_briefing_result(
    result: BriefingBuildResult, portfolio_block: str, as_of: datetime
) -> tuple[Path, Path | None]:
    """Persist a fully built packet. Snapshot and alert-state writes happen last.

    An incomplete packet gets its own file and nothing else, so the next complete build
    doesn't compare with it.
    """
    OUT_DIR.mkdir(exist_ok=True)
    date_str = as_of.strftime("%Y-%m-%d")
    if result.incomplete:
        partial = OUT_DIR / f"daily_packet_partial_{date_str}.md"
        atomic_write_text(partial, result.packet)
        return partial, None
    save_portfolio_block(portfolio_block, as_of=as_of)
    dated = OUT_DIR / f"daily_packet_{date_str}.md"
    latest = OUT_DIR / "daily_packet_latest.md"
    atomic_write_text(dated, result.packet)
    atomic_write_text(latest, result.packet)
    save_weights_snapshot(result.weights_snapshot, as_of, BRIEFINGS_DIR)
    save_observation_snapshot(result.observation_snapshot, as_of, BRIEFINGS_DIR)
    save_alert_state(BRIEFINGS_DIR / ALERT_STATE_NAME, result.first_seen)
    if result.band_state.states:
        save_band_state(OUT_DIR / BAND_STATE_NAME, result.band_state)
    return dated, latest


def main(argv=None) -> int:
    parser = ArgumentParser(description="Build the daily packet or the standing instructions.")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Generate an unsafe marked packet when an account fails.",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        help="Use this decision-policy JSON instead of portfolio_policy.json.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--instructions",
        action="store_true",
        help="Print the standing channel instructions. Makes no E*TRADE call.",
    )
    mode.add_argument(
        "--full",
        action="store_true",
        help="Copy the standing instructions followed by the daily packet.",
    )
    args = parser.parse_args(argv)
    if args.policy:
        set_active_policy(load_policy(args.policy))
    try:
        if args.instructions:
            return _run_instructions()
        return _run(args)
    except AuthExpiredError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 2
    except ContextFileError as exc:
        print(f"\n{exc}. Fix the file, then run this again.", file=sys.stderr)
        return 1


def _run_instructions() -> int:
    text = render_instructions(load_portfolio_context())
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / "channel_instructions.md"
    atomic_write_text(path, text)
    print(f"Standing instructions written: {path}")
    if not copy_to_clipboard(text):
        return _copy_failed(path)
    print("Clipboard:                     STANDING INSTRUCTIONS copied")
    return 0


def _copy_failed(*paths: Path) -> int:
    print(
        "Could not copy to the clipboard. Don't paste what it holds now. "
        f"Copy the text from {' and then '.join(map(str, paths))}.",
        file=sys.stderr,
    )
    return COPY_FAILED


def _run(args) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    context = load_portfolio_context()  # a broken file stops the run before any request
    print("Fetching live E*TRADE portfolio...")
    formatted, grand_total, npos, results, as_of = fetch_portfolio_block(
        verbose=True, allow_partial=args.allow_partial
    )
    holdings, accounts = consolidate(results, grand_total)
    result = build_briefing(
        holdings, accounts, grand_total, as_of, formatted, results=results,
        live_build=True,
    )
    dated, latest = save_briefing_result(result, formatted, as_of)

    text, paths = result.packet, [dated]
    if args.full:
        instructions = render_instructions(context)
        text = instructions + FULL_SEPARATOR + result.packet
        paths.insert(0, OUT_DIR / "channel_instructions.md")
        atomic_write_text(paths[0], instructions)
    clipped = copy_to_clipboard(text)

    print()
    print("=" * 60)
    print(f"Packet written:            {dated}")
    if latest:
        print(f"Also:                      {latest}")
    if result.incomplete:
        print("INCOMPLETE DATA:           an account failed. No snapshot or alert date was saved.")
    print(f"Total liquid:              ${grand_total:,.0f}")
    print(f"Positions:                 {npos}")
    if not contact_email():
        print(f"SEC history:               off ({EMAIL_KEY} isn't set in .env)")
    if clipped:
        print(
            "Clipboard:                 INSTRUCTIONS + PACKET copied" if args.full
            else "Clipboard:                 PACKET copied"
        )
    print("=" * 60)
    return 0 if clipped else _copy_failed(*paths)


if __name__ == "__main__":
    raise SystemExit(main())
