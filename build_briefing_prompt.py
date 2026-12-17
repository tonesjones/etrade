#!/usr/bin/env python3
"""
Build a ready-to-paste Daily Portfolio Action Briefing prompt
with LIVE E*TRADE portfolio values already filled in (no static placeholders).

The instruction layer is a portfolio decision engine (constraints → factor
budget → thesis/valuation → tax/lot → opportunity cost), not a stock checklist.
"""

from __future__ import annotations

import json
import re
import sys
from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import dataclass, is_dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from briefing_formatting import fmt_money, fmt_qty, fmt_weight
from briefing_snapshots import (  # noqa: F401 - re-exported for callers and tests
    _changed_observation_symbols,
    _changed_weight_symbols,
    _snapshot_coverage,
    format_daily_delta,
    format_observed_delta,
    load_prior_observation,
    load_prior_snapshot,
    observation_snapshot_dict,
    parse_snapshot_from_prompt,
    save_observation_snapshot,
    save_weights_snapshot,
    snapshot_dict,
)
from execution_tracking import execution_detail, reconcile_context_file
from get_portfolio import (
    PORTABLE_BEGIN,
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
    format_portable_portfolio_text,
    get_accounts_api,
    is_cash_symbol,
    long_term_date,
    lot_term_conflict,
    lot_term_split,
    now_et,
    save_portfolio_block,
    term_from_lot,
)
from market_data import load_technicals
from portfolio_policy import active_policy, combine_share_classes, load_policy, set_active_policy
from trim_rules import (
    TrimReview,
    format_risk_signals,
    format_rule_triggers,
    load_snapshot_history,
)
from trim_rules import review as review_trim_rules

PROJECT_ROOT = Path(__file__).resolve().parent
OUT_DIR = PROJECT_ROOT / "prompts"
BRIEFINGS_DIR = PROJECT_ROOT / "briefings"
CONTEXT_PATH = PROJECT_ROOT / "portfolio_context.json"
MANUAL_HOLDINGS_PATH = PROJECT_ROOT / "docs" / "manual-stock-plan-holdings.md"


@dataclass(frozen=True)
class BriefingBuildResult:
    prompt: str
    weights_snapshot: dict
    observation_snapshot: dict
    # What import_response.py needs to tie a model reply back to this prompt.
    meta: dict | None = None


def make_briefing_id(as_of: datetime, weights_snapshot: dict, identity: dict | None = None) -> str:
    """Date plus a short hash of the data, so a reply can be matched to its prompt."""
    payload = identity if identity is not None else weights_snapshot
    digest = sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return f"{as_of:%Y-%m-%d}-{digest[:8]}"


def _canonical_identity(value):
    if is_dataclass(value) and not isinstance(value, type):
        return _canonical_identity(vars(value))
    if isinstance(value, dict):
        return {key: _canonical_identity(item) for key, item in sorted(value.items())}
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical_identity(item) for item in value)
    if isinstance(value, (tuple, list)):
        return [_canonical_identity(item) for item in value]
    return value


@dataclass(frozen=True)
class BriefingOutputPolicy:
    mode: str
    material_symbols: tuple[str, ...]
    refresh_candidates: bool
    # Why each material symbol is in focus, and the sized names that are only monitored.
    focus_reasons: tuple[tuple[str, tuple[str, ...]], ...] = ()
    monitor_symbols: tuple[str, ...] = ()
    deferred_focus_reasons: tuple[tuple[str, tuple[str, ...]], ...] = ()

# User-editable decision policy (portfolio_policy.json).


def load_portfolio_context(path: Path = CONTEXT_PATH) -> tuple[dict, str]:
    """Load optional, user-maintained research and decision continuity data."""
    if not path.exists():
        return {}, "_No portfolio_context.json found; use the example file to add research continuity._"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, f"_portfolio_context.json was not usable: {exc}. Treat context as unavailable._"
    if not isinstance(data, dict):
        return {}, "_portfolio_context.json must contain a JSON object; treat context as unavailable._"
    return data, f"_Loaded local portfolio context updated {data.get('updated_at', 'date not recorded')}._"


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
) -> tuple[str, dict]:
    """Render manual lots separately from API totals and return identity data."""
    if not manual:
        return (
            "**Manual stock-plan supplement:** unavailable. Combined exposure is incomplete.",
            {"coverage": "missing", "lots": [], "price": None, "price_as_of": None},
        )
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
            "**Manual stock-plan supplement:** the "
            f"{fmt_qty(manual['total_shares'])} SNPS shares appear already covered by "
            "an API holding with the same total quantity, so they are not added again. Broker "
            "reconciliation remains limited to API-covered accounts.",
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
    rows = [
        "| Symbol | Acquired | Type | Shares | Estimated basis/share |",
        "|---|---|---|---:|---:|",
    ]
    rows.extend(
        f"| SNPS | {lot['acquired']} | {lot['benefit_type']} | {fmt_qty(lot['shares'])} | "
        f"${lot['estimated_basis_per_share']:,.2f} unverified |"
        for lot in manual["lots"]
    )
    quote_failure_reason = None
    if quote_error is not None:
        detail = " ".join(str(quote_error).split())
        detail = re.sub(
            r"(?i)\b(consumer[_ -]?(?:key|secret)|access[_ -]?token(?:[_ -]?secret)?|oauth[_ -]?token)\b\s*[:=]\s*[^,;\s]+",
            r"\1=[redacted]",
            detail,
        )
        detail = detail[:180]
        quote_failure_reason = f"{type(quote_error).__name__}: {detail}" if detail else type(quote_error).__name__
    lines = [
        "**Manual SNPS stock-plan supplement** (outside API-covered accounts; not trade funding):",
        *rows,
        f"- Manual shares: **{fmt_qty(manual['total_shares'])} SNPS** across "
        f"{len(manual['lots'])} owner-maintained lots. Estimated basis is unverified.",
    ]
    if price is None:
        lines.append(
            "- **Combined valuation/exposure incomplete:** no current SNPS price is present in "
            "the API-covered holdings. Obtain a current quote with a date before drawing combined-portfolio "
            "conclusions. The historical reference quote in the supplement is not used."
        )
        if quote_error is not None:
            lines.append(f"- Quote lookup unavailable: {quote_failure_reason}.")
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
            f"- Price: **${price:,.2f}**, timestamped {price_as_of:%Y-%m-%d %H:%M %Z}. "
            f"Manual value **{fmt_money(manual_value)}**."
        )
        lines.append(
            f"- API-covered total **{fmt_money(api_total)}**; combined total including the manual "
            f"shares **{fmt_money(combined_total)}**; combined SNPS exposure "
            f"**{fmt_money(combined_snps)} ({combined_snps / combined_total * 100:.1f}%)**."
        )
    lines.append(
        "- Keep broker reconciliation, account cash, and trade funding confined to API-covered accounts."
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
    return "\n".join(
        f"- **{label}:** {profile.get(key) or 'UNKNOWN'}" for label, key in fields
    )


def format_research_records(context: dict) -> str:
    records = context.get("research")
    if not isinstance(records, dict) or not records:
        return "_No maintained research records supplied. Do not label a holding KEEP because its thesis is presumed intact._"
    rows = []
    for ticker, record in sorted(records.items()):
        if not isinstance(record, dict):
            continue
        rows.append(
            "| {ticker} | {reviewed} | {view} | {basis} | {valuation} | {sources} | {trigger} | {missing} |".format(
                ticker=ticker.upper(),
                reviewed=record.get("reviewed_at") or "UNKNOWN",
                view=record.get("fundamental_view") or "UNKNOWN",
                basis=record.get("decision_basis") or "UNKNOWN",
                valuation=record.get("valuation_or_entry") or "UNKNOWN",
                sources="; ".join(record.get("sources", [])) or "UNKNOWN",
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


def format_decision_history(context: dict) -> str:
    history = context.get("decision_history")
    if not isinstance(history, list) or not history:
        return "_No prior analytical proposal was captured. Use NOT CAPTURED; do not infer it from broker changes._"
    rows = []
    for item in history[-12:]:
        if not isinstance(item, dict):
            continue
        approval = item.get("approval_state") or "NOT RECORDED"
        detail = execution_detail(item)
        if detail:
            approval = f"{approval}: {detail}"
        rows.append(
            "| {date} | {scope} | {action} | {basis} | {rationale} | {trigger} | {approval} |".format(
                date=item.get("as_of") or "UNKNOWN",
                scope=item.get("scope") or "UNKNOWN",
                action=item.get("portfolio_action") or "UNKNOWN",
                basis=item.get("decision_basis") or "UNKNOWN",
                rationale=item.get("rationale") or "UNKNOWN",
                trigger=item.get("decision_trigger") or "UNKNOWN",
                approval=approval,
            )
        )
    if not rows:
        return "_No usable prior analytical proposal was captured._"
    return (
        "| As of | Scope | Proposal | Decision basis | Rationale | Trigger | Approval state |\n"
        "|---|---|---|---|---|---|---|\n"
        + "\n".join(rows)
    )


def format_context_block(context: dict) -> str:
    """Owner profile always; research notes and decision history only when supplied."""
    profile = context.get("owner_profile")
    filled = isinstance(profile, dict) and any(
        str(value).strip().upper() not in ("", "UNKNOWN") for value in profile.values()
    )
    if filled:
        parts = ["**Owner profile** (user-maintained; treat blanks as UNKNOWN):\n" + format_owner_profile(context)]
    else:
        parts = [
            "**Owner profile:** not supplied. Treat horizon, tax rate, liquidity needs, and hard "
            "limits as UNKNOWN; flag one only where it would change a REDUCE, REPLACE, or DEPLOY."
        ]
    if isinstance(context.get("research"), dict) and context["research"]:
        parts.append(
            f"**Your research notes** (updated {context.get('updated_at', 'date not recorded')}; "
            "start from these and refresh anything dated before the last snapshot):\n"
            + format_research_records(context)
        )
    if has_decision_history(context):
        parts.append(
            "**Decision history** (earlier analytical proposals, not trade authority):\n"
            + format_decision_history(context)
        )
    return "\n\n".join(parts)


def has_decision_history(context: dict) -> bool:
    history = context.get("decision_history")
    return isinstance(history, list) and any(isinstance(item, dict) for item in history)


def sleeve_member_text(symbols: tuple[str, ...]) -> str:
    return " ".join(symbols)


def broad_ai_sleeve_label() -> str:
    extras = [s for s in active_policy().sleeves["broad_ai_cycle"] if s not in active_policy().sleeves["direct_ai_semi"]]
    if extras:
        return "direct + " + " ".join(extras)
    return "direct"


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
    """Unrealized taxable lot gain per symbol by term, plus value whose term is unknown.

    Lot gains are marked separately from the position, so LT + ST can differ slightly
    from the position P/L; that timing gap is not reported as an unknown term.
    """
    out: dict[str, dict[str, float]] = defaultdict(lambda: {"LT": 0.0, "ST": 0.0, "unk_mv": 0.0})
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


def format_holdings_table(holdings: list[dict], results, as_of: datetime) -> str:
    """One row per ticker: weight, value, P/L, account split, and taxable gain by term."""
    gains = taxable_gain_by_term(results, as_of)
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
            taxable = " · ".join(parts) or "≈ $0"
        rows.append(
            f"| {symbol}{alias} | {fmt_weight(h['weight'])} | {fmt_money(h['market_value'])} | "
            f"${h['price']:,.2f} | {pl} | {_held_in(h)} | {taxable} |"
        )
    if not rows:
        return "_No non-cash holdings._"
    return (
        "| Ticker | Weight | Value | Price | Unrealized P/L | Held in | Taxable gain by term |\n"
        "|---|---:|---:|---:|---:|---|---|\n" + "\n".join(rows)
    )


def format_focus_lots(results, symbols, as_of: datetime) -> str:
    """Taxable lots for focus names, so a proposed sale can name the exact lot."""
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
                        "total_gain": h.get("total_gain") or 0.0,
                        "acquired": h["date_acquired"],
                    }
                ]
            for lot in lots:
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
                        f"{fmt_signed_money(lot.get('total_gain') or 0.0)} | "
                        f"{term} | {to_lt} |",
                    )
                )
    if not rows:
        return ""
    rows.sort(key=lambda row: (row[0], row[1]))
    return (
        "**Taxable lots for focus names** (identify a lot by account and acquired date):\n\n"
        "| Ticker | Acct | Acquired | Qty | Cost/share | Unrealized | Term | Turns LT in |\n"
        "|---|---|---|---:|---:|---:|---|---|\n" + "\n".join(row[2] for row in rows) + "\n"
    )


def sleeve_stats(holdings: list[dict], symbols: tuple[str, ...], total: float):
    members = [h for h in holdings if h["symbol"] in symbols]
    mv = sum(h["market_value"] for h in members)
    w = (mv / total * 100) if total else 0.0
    return mv, w, [h["symbol"] for h in members]


def review_size(holding: dict) -> float:
    """Dollar size for review floors: the larger of market value and cost basis.

    Using market value alone meant a position that kept falling eventually dropped
    below the floor and out of review: the worse the loss, the less visible it was.
    """
    return max(holding.get("market_value") or 0.0, holding.get("total_cost") or 0.0)


def top5_noncash_weight(values: dict[str, float], total: float) -> float:
    """Top-5 concentration over non-cash positions (cash is not concentration risk)."""
    if total <= 0:
        return 0.0
    ranked = sorted((v for s, v in values.items() if not is_cash_symbol(s)), reverse=True)
    return sum(ranked[:5]) / total * 100


def _loss_lots(holding: dict, as_of: datetime) -> list[dict]:
    """Lots individually below the harvest threshold, worst first."""
    threshold = active_policy().harvest_loss_dollars
    out = []
    for lot in holding.get("lots") or []:
        gain = lot.get("total_gain")
        if gain is None or gain >= threshold:
            continue
        acquired = lot.get("acquired")
        out.append(
            {
                "acquired": acquired.strftime("%Y-%m-%d") if acquired else None,
                "qty": lot.get("qty") or 0.0,
                "total_gain": gain,
                "term": term_from_lot(lot, as_of),
            }
        )
    out.sort(key=lambda row: row["total_gain"])
    return out


def taxable_harvest_reviews(results, as_of: datetime | None = None) -> list[dict]:
    """Return account-level taxable-loss reviews from the source positions.

    This deliberately avoids consolidated ticker P/L: an IRA gain in the same
    ticker must not hide a taxable loss that still requires review. A position
    is flagged when its net P/L or any single lot is below the harvest threshold,
    since a net-gain position can still hold a losing lot worth harvesting.
    """
    as_of = as_of or now_et()
    reviews = []
    seen: set[tuple[str, str]] = set()
    for result in results or []:
        if result.get("error") or result.get("tax_bucket") != "taxable":
            continue
        label = result.get("label") or "Taxable account"
        account = account_tail(label) or label
        for holding in result.get("holdings") or []:
            symbol = holding.get("symbol") or ""
            if not symbol or is_cash_symbol(symbol):
                continue
            if review_size(holding) < active_policy().analyze_market_value_floor:
                continue
            total_gain = holding.get("total_gain")
            loss_lots = _loss_lots(holding, as_of)
            position_loss = total_gain is not None and total_gain < active_policy().harvest_loss_dollars
            if not (position_loss or loss_lots) or (account, symbol) in seen:
                continue
            seen.add((account, symbol))
            reviews.append(
                {
                    "symbol": symbol,
                    "account": account,
                    "quantity": holding.get("quantity") or 0.0,
                    "market_value": holding.get("market_value") or 0.0,
                    "total_gain": total_gain,
                    "loss_lots": loss_lots,
                }
            )
    return reviews


def format_observable_reviews(harvest_reviews: list[dict], breaches: list[dict]) -> str:
    """Format deterministic review flags. These are never approvals or orders."""
    lines = []
    for row in harvest_reviews:
        total_gain = row.get("total_gain")
        if total_gain is not None and total_gain < active_policy().harvest_loss_dollars:
            pnl = f"unrealized loss -{fmt_money(abs(total_gain))}"
        else:
            pnl = f"position P/L {fmt_signed_money(total_gain or 0.0)}"
        lots = row.get("loss_lots") or []
        lot_text = ""
        if lots:
            parts = [
                f"{lot['acquired'] or 'date unknown'} qty {fmt_qty(lot['qty'])} "
                f"{fmt_signed_money(lot['total_gain'])} {lot['term']}"
                for lot in lots
            ]
            lot_text = "; losing lots: " + "; ".join(parts)
        lines.append(
            f"- **{row['symbol']} / {row['account']} — taxable loss review:** "
            f"qty {fmt_qty(row['quantity'])}; value {fmt_money(row['market_value'])}; "
            f"{pnl}{lot_text}."
        )
    for holding in breaches:
        lines.append(
            f"- **{'+'.join(holding['symbols'])} — concentration review:** "
            f"{fmt_weight(holding['weight'])} exceeds the "
            f"{active_policy().single_name_cap_pct:g}% soft maximum."
        )
    if not lines:
        return "- No automated TLH or single-name concentration review flags."
    return "\n".join(lines)


def must_analyze_holdings(
    holdings: list[dict], required_harvest_symbols: set[str] | None = None
) -> list[dict]:
    """Names that must appear in the briefing position table.

    Harvest and material-loss names stay in even when they sit under the weight floor.
    """
    out = []
    for h in holdings:
        sym = h.get("symbol") or ""
        if is_cash_symbol(sym):
            continue
        reasons: list[str] = []
        if (h.get("weight") or 0.0) >= active_policy().analyze_weight_floor_pct:
            reasons.append("weight")
        tg = h.get("total_gain")
        tgp = h.get("total_gain_pct")
        sized = review_size(h) >= active_policy().analyze_market_value_floor
        if required_harvest_symbols is not None:
            harvest_required = sym in required_harvest_symbols
        else:
            taxable_mv = h.get("taxable_mv") or 0.0
            harvest_required = (
                sized and taxable_mv > 0 and tg is not None and tg < active_policy().harvest_loss_dollars
            )
        if harvest_required:
            reasons.append("harvest")
        if (
            sized
            and tg is not None
            and (tg <= active_policy().material_loss_dollars or (tgp is not None and tgp <= active_policy().material_loss_pct))
        ):
            reasons.append("loss")
        if reasons:
            row = dict(h)
            row["analyze_reasons"] = reasons
            out.append(row)
    return out


NEAR_LIMIT_PP = 1.0


def _loss_reason_text(row: dict) -> str:
    tgp, tg = row.get("total_gain_pct"), row.get("total_gain")
    return f"material loss ({tgp:+.0f}%)" if tgp is not None else f"material loss ({fmt_money(tg)})"


def format_focus_block(output_policy: BriefingOutputPolicy) -> str:
    """One focus list with the reason each name is in it, plus monitor-only names."""
    lines = [
        f"- **{symbol}** — {'; '.join(reasons)}"
        for symbol, reasons in output_policy.focus_reasons
    ] or ["- None today. Scan the monitor names only."]
    if output_policy.monitor_symbols:
        deferred = dict(output_policy.deferred_focus_reasons)
        monitor = [symbol for symbol in output_policy.monitor_symbols if symbol not in deferred]
        parts = [", ".join(monitor)] if monitor else []
        if deferred:
            parts.append("deferred from focus today: " + ", ".join(
                f"{symbol} ({'; '.join(reasons)})" for symbol, reasons in deferred.items()
            ))
        lines.append(
            "\n**Monitor only** (no write-up unless research finds a material, "
            "company-specific event): " + "; ".join(parts)
        )
    return "\n".join(lines)


def briefing_output_policy(
    holdings: list[dict],
    harvest_reviews: list[dict],
    breaches: list[dict],
    today_snap: dict,
    prior_snap: dict | None,
    today_observation: dict,
    prior_observation: dict | None,
    as_of: datetime,
    context: dict | None = None,
    trim: TrimReview | None = None,
) -> BriefingOutputPolicy:
    """Choose compact daily output or expanded decision-day output."""
    weight_changes = _changed_weight_symbols(today_snap, prior_snap)
    observation_changes = _changed_observation_symbols(today_observation, prior_observation)

    first_run = prior_snap is None and prior_observation is None
    decision_day = first_run or bool(weight_changes or observation_changes)
    if prior_snap:
        prior_breaches = set(prior_snap.get("breaches") or [])
        current_breaches = {row["symbol"] for row in breaches}
        decision_day = decision_day or prior_breaches != current_breaches

    requested_dates = []
    state_path = BRIEFINGS_DIR / "candidate_refresh_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        raw_date = state.get("last_requested") if isinstance(state, dict) else None
        if raw_date:
            requested_dates.append(datetime.fromisoformat(str(raw_date)).date())
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    if context is not None:
        completed_dates = []
        for record in context.get("candidate_review_history") or []:
            if not isinstance(record, dict):
                continue
            raw_date = record.get("completed_at") or record.get("as_of")
            try:
                completed_dates.append(datetime.fromisoformat(str(raw_date)).date())
            except (TypeError, ValueError):
                continue
        requested_dates.extend(completed_dates)
    last_requested = max(requested_dates) if requested_dates else None
    days_since_request = (as_of.date() - last_requested).days if last_requested else None
    # Keep same-day rebuilds useful: each saved briefing that requests a refresh
    # still carries the request, while its date remains the cadence anchor.
    weekly_due = last_requested is None or days_since_request == 0 or days_since_request >= 7
    refresh_candidates = first_run or weekly_due
    required = must_analyze_holdings(
        holdings, {row["symbol"] for row in harvest_reviews}
    )
    reasons: dict[str, list[str]] = defaultdict(list)
    priorities: dict[str, int] = {}

    def add_reason(symbol: str, reason: str, priority: int) -> None:
        if reason not in reasons[symbol]:
            reasons[symbol].append(reason)
        priorities[symbol] = min(priorities.get(symbol, priority), priority)

    if trim is not None:
        for trigger in trim.triggers:
            if trigger.kind == "SLEEVE":
                for leg in trim.plans.get(trigger.rule_id) or ():
                    add_reason(leg.symbol, f"in the {trigger.rule_id} sell plan", 0)
            else:
                add_reason(trigger.scope, f"{trigger.rule_id} {trigger.kind}", 0)
    cap = active_policy().single_name_cap_pct
    for row in breaches:
        add_reason(row["symbol"], f"above {cap:g}% single-name limit", 1)
    for row in harvest_reviews:
        add_reason(row["symbol"], "taxable loss review", 3)
    for symbol in sorted(weight_changes):
        add_reason(symbol, "weight moved ≥ 0.5 pp since last snapshot", 6)
    for symbol in sorted(observation_changes):
        add_reason(symbol, "quantity or lot change since last snapshot", 5)
    for h in combine_share_classes(holdings):
        if not is_cash_symbol(h["symbol"]) and cap - NEAR_LIMIT_PP <= h["weight"] <= cap:
            add_reason(h["symbol"], f"within {NEAR_LIMIT_PP:g} pp of {cap:g}% single-name limit", 2)
    # Losses qualify every day; size alone qualifies only on a decision day.
    floor = active_policy().analyze_weight_floor_pct
    for row in required:
        if "loss" in row["analyze_reasons"]:
            add_reason(row["symbol"], _loss_reason_text(row), 4)
        if decision_day and "weight" in row["analyze_reasons"]:
            add_reason(row["symbol"], f"weight ≥ {floor:g}%", 7)
    order = {h["symbol"]: -(h.get("market_value") or 0.0) for h in holdings}
    ranked = sorted(reasons, key=lambda s: (priorities[s], order.get(s, 0.0), s))
    focus = sorted(ranked[:active_policy().max_focus_names], key=lambda s: (order.get(s, 0.0), s))
    deferred = ranked[active_policy().max_focus_names:]
    monitor = [row["symbol"] for row in required if row["symbol"] not in reasons] + deferred
    return BriefingOutputPolicy(
        mode="DECISION DAY" if decision_day else "ROUTINE DAY",
        material_symbols=tuple(sorted(focus)),
        refresh_candidates=refresh_candidates,
        focus_reasons=tuple((s, tuple(reasons[s])) for s in focus),
        monitor_symbols=tuple(monitor),
        deferred_focus_reasons=tuple((s, tuple(reasons[s])) for s in deferred),
    )


def min_cut_to_cap(mv: float, total: float, cap_pct: float) -> float:
    if total <= 0:
        return 0.0
    return max(0.0, mv - total * cap_pct / 100.0)


def format_constraint_math(holdings, grand_total: float, cluster_mv: float) -> str:
    lines = []
    for h in combine_share_classes(holdings):
        if is_cash_symbol(h["symbol"]) or h["weight"] <= active_policy().single_name_cap_pct:
            continue
        cut = min_cut_to_cap(h["market_value"], grand_total, active_policy().single_name_cap_pct)
        new_w = (h["market_value"] - cut) / grand_total * 100 if grand_total else 0
        lines.append(
            f"- **{'+'.join(h['symbols'])}** {fmt_weight(h['weight'])}: "
            f"min **{fmt_money(cut)}** to restore {active_policy().single_name_cap_pct:g}% "
            f"(→ {fmt_weight(new_w)}). Larger is optional."
        )
    c40 = min_cut_to_cap(cluster_mv, grand_total, active_policy().cluster_soft_cap_pct)
    c38 = min_cut_to_cap(cluster_mv, grand_total, active_policy().cluster_do_not_increase_pct)
    if c40 > 0:
        lines.append(
            f"- Direct AI/semi: **{fmt_money(c40)}** to {active_policy().cluster_soft_cap_pct:g}%; "
            f"**{fmt_money(c38)}** to {active_policy().cluster_do_not_increase_pct:g}%. Do not add. "
            "Rule triggers show whether a cut is required and which shares are untaxed."
        )
    if not lines:
        return "- No single-name or cluster cap currently requires a sale."
    return "\n".join(lines)


def format_marginal_10k(
    holdings,
    grand_total: float,
    cluster_mv: float,
    broad_mv: float,
    cash_mv: float,
    results=None,
) -> str:
    """Show an illustrative $10k exchange only when one account can fund it.

    The briefing is consolidated, but cash is not fungible across accounts.
    Account-level source results are required before a purchase is illustrated.
    """
    if grand_total <= 0:
        return "_Total unavailable._"
    amount = 10_000.0
    unit = amount / grand_total * 100
    cluster_ok = cluster_mv / grand_total * 100 < active_policy().cluster_do_not_increase_pct

    def source_from_account(account_results):
        candidates = []
        for result in account_results or []:
            if result.get("error"):
                continue
            for holding in result.get("holdings") or []:
                if is_cash_symbol(holding.get("symbol") or "") and (
                    holding.get("market_value") or 0.0
                ) >= amount:
                    candidates.append((holding, result.get("label") or "account"))
        # Prefer SGOV when it is available, then any eligible cash equivalent.
        return next(
            ((holding, label) for holding, label in candidates if holding["symbol"] == "SGOV"),
            candidates[0] if candidates else None,
        )

    source = source_from_account(results)

    if source is None:
        return (
            f"_No single account has a verified {fmt_money(amount)} cash-equivalent "
            "source. The $10k purchase examples are unavailable: do not combine cash "
            "across accounts or assume unsettled cash can fund a trade._"
        )

    source_holding, source_account = source
    source_symbol = source_holding["symbol"]

    def top5_weight_after(destination_symbol: str | None) -> float:
        values = {h["symbol"]: h["market_value"] for h in holdings}
        values[source_symbol] = values.get(source_symbol, 0.0) - amount
        destination_key = destination_symbol or "__NEW_NON_AI_DIVERSIFIER__"
        values[destination_key] = values.get(destination_key, 0.0) + amount
        return top5_noncash_weight(values, grand_total)

    current_top5_w = top5_noncash_weight(
        {h["symbol"]: h["market_value"] for h in holdings}, grand_total
    )

    def row(label, d_direct, d_broad, d_cash, d_top5, note):
        def fmt(x):
            if abs(x) < 0.05:
                return "0"
            return f"{x:+.2f} pp"

        return (
            f"| {label} | {fmt(d_direct)} | {fmt(d_broad)} | "
            f"{fmt(d_cash)} | {fmt(d_top5)} | {note} |"
        )

    rows = [
        (
            f"| Deploy {fmt_money(amount)} from {source_symbol} into | Δ direct | Δ broad | "
            "Δ cash | Δ top-5 | Note |"
        ),
        "|---|---:|---:|---:|---:|---|",
    ]
    specs = list(active_policy().marginal_examples)
    for label, sym, note in specs:
        d_direct = unit if sym in active_policy().sleeves["direct_ai_semi"] else 0.0
        d_broad = unit if sym in active_policy().sleeves["broad_ai_cycle"] else 0.0
        d_top5 = top5_weight_after(sym) - current_top5_w
        extra = note
        if d_direct and not cluster_ok:
            extra += f" — **do not add** while direct ≥ {active_policy().cluster_do_not_increase_pct:g}%"
        rows.append(row(label, d_direct, d_broad, -unit, d_top5, extra))

    overweight = next(
        (
            h
            for h in combine_share_classes(holdings)
            if not is_cash_symbol(h["symbol"])
            and h["market_value"] / grand_total * 100 > active_policy().single_name_cap_pct
        ),
        None,
    )
    if overweight:
        symbol = overweight["symbol"]
        current_weight = overweight["market_value"] / grand_total * 100
        cut_to_cap = min_cut_to_cap(overweight["market_value"], grand_total, active_policy().single_name_cap_pct)
        direct_delta = -unit if symbol in active_policy().sleeves["direct_ai_semi"] else 0.0
        broad_delta = -unit if symbol in active_policy().sleeves["broad_ai_cycle"] else 0.0
        post_sale_values = {
            h["symbol"]: h["market_value"] - (amount if h["symbol"] == symbol else 0.0)
            for h in holdings
        }
        top5_delta = top5_noncash_weight(post_sale_values, grand_total) - current_top5_w
        rows.extend(
            [
                "",
                (
                    f"Sell $10k **{symbol}** → cash: Δ direct {direct_delta:+.2f} pp, "
                    f"Δ broad {broad_delta:+.2f}, Δ cash {unit:+.2f}, "
                    f"Δ top-5 {top5_delta:+.2f}. {symbol} "
                    f"{fmt_weight(current_weight)} → "
                    f"{fmt_weight(current_weight - unit)}. "
                    f"Minimum to restore {active_policy().single_name_cap_pct:g}% is "
                    f"{fmt_money(cut_to_cap)}."
                ),
            ]
        )
    rows.append(
        f"$10k = **{unit:.2f} pp** of liquid ({fmt_money(grand_total)}). "
        "Top-5 is re-ranked after each exchange. "
        f"Funding account: **{source_account}**."
    )
    return "\n".join(rows)


PROMPT_TEMPLATE_PATH = PROJECT_ROOT / "templates" / "briefing_prompt.md"


def render_prompt_template(**fields) -> str:
    """Fill the briefing prompt wording (templates/briefing_prompt.md) with values.

    Edit the Markdown file to change instructions; edit this module only when a
    new computed value is needed. Placeholders use str.format syntax.
    """
    template = PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    # Optional blocks render empty; collapse the blank lines they leave behind.
    return re.sub(r"\n{3,}", "\n\n", template.format(**fields))


def build_briefing(
    holdings: list[dict],
    accounts: list[dict],
    grand_total: float,
    as_of: datetime,
    portfolio_block: str,
    results=None,
    live_build: bool = False,
) -> BriefingBuildResult:
    policy = active_policy()
    context, context_status = load_portfolio_context()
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
    manual_supplement_block, manual_identity = format_manual_supplement(
        manual, results, grand_total, as_of, quote=quote, quote_error=quote_error
    )
    as_of_str = as_of.strftime("%Y-%m-%d %H:%M")
    direct_members = "+".join(policy.sleeves["direct_ai_semi"])
    broad_members = "+".join(policy.sleeves["broad_ai_cycle"])
    broad_sleeve_label = broad_ai_sleeve_label()
    crypto_label = sleeve_member_text(policy.sleeves["crypto"])
    payments_label = sleeve_member_text(policy.sleeves["payments"])
    index_label = sleeve_member_text(policy.sleeves["broad_index"])
    cluster_mv, cluster_w, _ = sleeve_stats(holdings, policy.sleeves["direct_ai_semi"], grand_total)
    broad_mv, broad_w, _ = sleeve_stats(holdings, policy.sleeves["broad_ai_cycle"], grand_total)
    crypto_mv, crypto_w, _ = sleeve_stats(holdings, policy.sleeves["crypto"], grand_total)
    pay_mv, pay_w, _ = sleeve_stats(holdings, policy.sleeves["payments"], grand_total)
    voo_mv, voo_w, _ = sleeve_stats(holdings, policy.sleeves["broad_index"], grand_total)

    cash_mv = sum(h["market_value"] for h in holdings if is_cash_symbol(h["symbol"]))
    cash_w = (cash_mv / grand_total * 100) if grand_total else 0.0
    cash_components = ", ".join(
        f"{h['symbol']} {fmt_money(h['market_value'])}"
        for h in holdings
        if is_cash_symbol(h["symbol"])
    ) or "none"

    top5_w = top5_noncash_weight({h["symbol"]: h["market_value"] for h in holdings}, grand_total)

    breaches = [
        h
        for h in combine_share_classes(holdings)
        if h["weight"] > policy.single_name_cap_pct and not is_cash_symbol(h["symbol"])
    ]

    cash_by_account = {}
    for result in results or []:
        if result.get("error"):
            continue
        cash_by_account[result.get("label")] = sum(
            holding.get("market_value") or 0.0
            for holding in result.get("holdings") or []
            if is_cash_symbol(holding.get("symbol") or "")
        )

    account_bits = []
    for a in accounts:
        if (a.get("total") or 0) < 1:
            continue
        label = a.get("label") or ""
        name = label.split(" / ")[0].split(" (")[0]
        tail = account_tail(label)
        loc = a.get("tax_bucket") or "taxable"
        loc_note = ""
        if loc == "taxable" and "IRA" not in name.upper() and "ROTH" not in name.upper():
            loc_note = " (taxable)"
        elif loc == "traditional" and "IRA" not in name.upper():
            loc_note = " (IRA)"
        elif loc == "roth" and "ROTH" not in name.upper():
            loc_note = " (Roth)"
        shown = f"{name} {tail}" if tail and tail not in name else name
        cash_note = ""
        if label in cash_by_account:
            cash_note = f"; cash equivalents ≈ {fmt_money(cash_by_account[label])}"
        account_bits.append(f"  - {shown}{loc_note}: ≈ {fmt_money(a['total'])}{cash_note}")
    account_lines = "\n".join(account_bits) if account_bits else "  - _No funded accounts._"

    holdings_table = format_holdings_table(holdings, results, as_of)
    option_symbols = sorted(
        {
            h["symbol"]
            for r in results or []
            if not r.get("error")
            for h in r.get("holdings") or []
            if h.get("security_type") == "OPTN"
        }
    )
    options_note = (
        "- **Options held** ("
        + ", ".join(option_symbols)
        + "): shown at market value only. Sleeve weights exclude them and their delta "
        "exposure to the underlying is not computed; account for it before sizing a trade.\n"
        if option_symbols
        else ""
    )
    harvest_reviews = taxable_harvest_reviews(results, as_of)
    observable_review_block = format_observable_reviews(harvest_reviews, breaches)

    if cluster_w >= policy.cluster_soft_cap_pct:
        cluster_status = (
            f"ABOVE {policy.cluster_soft_cap_pct:g}% ceiling — do not add; see Rule triggers"
        )
    elif cluster_w >= policy.cluster_do_not_increase_pct:
        cluster_status = f"at {policy.cluster_do_not_increase_pct:g}% do-not-increase — do not add"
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
            "breaches": [h["symbol"] for h in breaches],
        },
        as_of,
    )
    prior_snap, prior_label = load_prior_snapshot(as_of, BRIEFINGS_DIR, OUT_DIR)
    daily_delta = format_daily_delta(today_snap, prior_snap, prior_label)
    today_observation = observation_snapshot_dict(results, harvest_reviews, breaches, as_of)
    prior_observation, prior_observation_label = load_prior_observation(as_of, BRIEFINGS_DIR)
    observed_delta = format_observed_delta(
        today_observation, prior_observation, prior_observation_label
    )
    technicals, technicals_problems = load_technicals(
        [h["symbol"] for h in holdings], as_of.date(), BRIEFINGS_DIR / "prices", fetch=live_build
    )
    trim = review_trim_rules(
        holdings,
        results,
        grand_total,
        cluster_mv,
        load_snapshot_history(BRIEFINGS_DIR, today_snap),
        as_of,
        context,
        technicals,
        technicals_problems,
    )
    output_policy = briefing_output_policy(
        holdings,
        harvest_reviews,
        breaches,
        today_snap,
        prior_snap,
        today_observation,
        prior_observation,
        as_of,
        context,
        trim,
    )
    if manual_identity["coverage"] == "manual" and "SNPS" not in output_policy.material_symbols:
        output_policy = replace(
            output_policy,
            material_symbols=tuple(sorted((*output_policy.material_symbols, "SNPS"))),
            focus_reasons=(*output_policy.focus_reasons, (
                "SNPS", ("manual stock-plan holding outside API-covered accounts",)
            )),
        )
    snapshot_coverage = _snapshot_coverage(as_of, prior_snap, prior_label)
    constraint_math = format_constraint_math(holdings, grand_total, cluster_mv)
    marginal_10k = format_marginal_10k(
        holdings, grand_total, cluster_mv, broad_mv, cash_mv, results=results
    )
    context_block = format_context_block(context)
    if not context and CONTEXT_PATH.exists():
        # The file exists but could not be used; say so rather than silently ignoring it.
        context_block = f"{context_status}\n\n{context_block}"
    focus_block = format_focus_block(output_policy)
    focus_lots_block = format_focus_lots(results, output_policy.material_symbols, as_of)
    prior_date = str((prior_snap or {}).get("date") or (prior_snap or {}).get("as_of") or "")[:10]
    research_window = (
        f"since the last snapshot ({prior_date})" if prior_date else "from the last 30 days"
    )
    marginal_block = (
        f"\n**Marginal $10k from SGOV:**\n{marginal_10k}\n"
        if output_policy.refresh_candidates
        else ""
    )
    continuity_rule = (
        "**Prior proposals.** For each proposal in the decision history, mark today's as "
        "UNCHANGED / MODIFIED / REVERSED / RESOLVED. MODIFIED or REVERSED needs a dated new fact "
        "that invalidates an earlier assumption, a fired rule trigger, or a price move past an earlier "
        "trigger; a fresh look or a vaguely better outlook is not enough. "
        "Treat a proposal as executed when its approval state is EXECUTED CONFIRMED (an E*TRADE "
        "transaction matched it). EXECUTED (INFERRED FROM POSITIONS) means the shares changed by "
        "the proposed amount with no matching transaction; treat it as likely executed. "
        "PARTIALLY EXECUTED means only part was traded; SUPERSEDED means a newer proposal replaced "
        "it. Anything else was not executed.\n\n"
        if has_decision_history(context)
        else ""
    )
    if output_policy.refresh_candidates:
        candidate_instruction = (
            "Suggest at most two non-held ideas that would improve the portfolio. Don't add "
            "AI-cycle exposure while the direct AI/semi sleeve is at or above its no-add level. "
            "An idea can be worth watching without meeting the bar to buy today."
        )
        candidate_output = (
            "At most two non-held ideas. For each: role in the portfolio, dated evidence, entry "
            "condition, main risk, and the holding or cash it would be funded from."
        )
    else:
        candidate_instruction = "No new ideas today; the focus names come first."
        candidate_output = "Write **No candidate review today**."

    briefing_id = make_briefing_id(
        as_of,
        today_snap,
        {
            "as_of": as_of.isoformat(),
            "portfolio_sha256": sha256(portfolio_block.encode("utf-8")).hexdigest(),
            "policy": _canonical_identity(vars(policy)),
            "context": context,
            "manual_supplement": manual_identity,
            "weights": today_snap,
            "observations": today_observation,
            # Technicals and fired rules decide what the reply is validated against.
            "trim": _canonical_identity(trim),
            "focus": _canonical_identity(output_policy),
        },
    )
    prompt = render_prompt_template(
        briefing_id=briefing_id,
        output_mode=output_policy.mode,
        candidate_refresh="yes" if output_policy.refresh_candidates else "no",
        research_window=research_window,
        focus_block=focus_block,
        focus_lots_block=focus_lots_block,
        context_block=context_block,
        continuity_rule=continuity_rule,
        marginal_block=marginal_block,
        as_of_str=as_of_str,
        as_of_tz=as_of.tzname() or "ET",
        snapshot_coverage=snapshot_coverage,
        grand_total=fmt_money(grand_total),
        top5_weight=fmt_weight(top5_w),
        cash_value=fmt_money(cash_mv),
        cash_weight=fmt_weight(cash_w),
        cash_components=cash_components,
        manual_supplement_block=manual_supplement_block,
        daily_delta=daily_delta,
        observed_delta=observed_delta,
        observable_review_block=observable_review_block,
        direct_members=direct_members,
        direct_weight=fmt_weight(cluster_w),
        direct_value=fmt_money(cluster_mv),
        cluster_status=cluster_status,
        broad_sleeve_label=broad_sleeve_label,
        broad_weight=fmt_weight(broad_w),
        broad_value=fmt_money(broad_mv),
        crypto_label=crypto_label,
        crypto_weight=fmt_weight(crypto_w),
        crypto_value=fmt_money(crypto_mv),
        payments_label=payments_label,
        payments_weight=fmt_weight(pay_w),
        payments_value=fmt_money(pay_mv),
        index_label=index_label,
        index_weight=fmt_weight(voo_w),
        index_value=fmt_money(voo_mv),
        options_note=options_note,
        risk_signal_block=format_risk_signals(trim, holdings),
        rule_trigger_block=format_rule_triggers(trim),
        constraint_math=constraint_math,
        account_lines=account_lines,
        holdings_table=holdings_table,
        single_name_cap=policy.single_name_cap_pct,
        cluster_no_add=policy.cluster_do_not_increase_pct,
        cluster_soft_cap=policy.cluster_soft_cap_pct,
        risk_off_glide=policy.risk_off_glide_pct,
        broad_members=broad_members,
        candidate_instruction=candidate_instruction,
        candidate_output=candidate_output,
    )
    return BriefingBuildResult(
        prompt=prompt.strip() + "\n",
        weights_snapshot=today_snap,
        observation_snapshot=today_observation,
        meta={
            "schema_version": 1,
            "briefing_id": briefing_id,
            "as_of": as_of.isoformat(),
            # A frozen copy written with this sidecar: get_portfolio.py re-runs
            # overwrite portfolio_<date>.txt, and a reply must be checked against
            # the exact data its prompt showed.
            "portfolio_file": f"briefing_{briefing_id}_portfolio.txt",
            "focus_symbols": [symbol for symbol, _reasons in output_policy.focus_reasons],
            "monitor_symbols": list(output_policy.monitor_symbols),
            "candidate_refresh_requested": output_policy.refresh_candidates,
            "manual_supplement": manual_identity,
            "rule_triggers": [trigger.to_meta() for trigger in trim.triggers],
            "regime_required": True,
        },
    )


def build_prompt(
    holdings: list[dict],
    accounts: list[dict],
    grand_total: float,
    as_of: datetime,
    portfolio_block: str,
    results=None,
) -> str:
    """Compatibility wrapper for callers that only need prompt text."""
    return build_briefing(
        holdings, accounts, grand_total, as_of, portfolio_block, results=results
    ).prompt


def save_briefing_result(
    result: BriefingBuildResult, portfolio_block: str, as_of: datetime
) -> tuple[Path, Path]:
    """Persist a fully built briefing. Snapshot writes happen last."""
    save_portfolio_block(portfolio_block, as_of=as_of)
    OUT_DIR.mkdir(exist_ok=True)
    date_str = as_of.strftime("%Y-%m-%d")
    briefing_id = (result.meta or {}).get("briefing_id") or date_str
    dated = OUT_DIR / f"daily_briefing_prompt_{briefing_id}.md"
    date_pointer = OUT_DIR / f"daily_briefing_prompt_{date_str}.md"
    latest = OUT_DIR / "daily_briefing_prompt_latest.md"
    atomic_write_text(dated, result.prompt)
    atomic_write_text(date_pointer, result.prompt)
    atomic_write_text(latest, result.prompt)
    if result.meta and PORTABLE_BEGIN in portfolio_block:
        BRIEFINGS_DIR.mkdir(exist_ok=True)
        atomic_write_text(BRIEFINGS_DIR / result.meta["portfolio_file"], portfolio_block + "\n")
        meta_text = json.dumps(result.meta, indent=2)
        atomic_write_text(BRIEFINGS_DIR / f"briefing_{briefing_id}.json", meta_text)
        atomic_write_text(BRIEFINGS_DIR / f"briefing_{date_str}.json", meta_text)
        atomic_write_text(BRIEFINGS_DIR / "briefing_latest.json", meta_text)
    save_weights_snapshot(result.weights_snapshot, as_of, BRIEFINGS_DIR, briefing_id)
    save_observation_snapshot(result.observation_snapshot, as_of, BRIEFINGS_DIR, briefing_id)
    if (result.meta or {}).get("candidate_refresh_requested"):
        BRIEFINGS_DIR.mkdir(exist_ok=True)
        atomic_write_text(
            BRIEFINGS_DIR / "candidate_refresh_state.json",
            json.dumps({"last_requested": date_str, "briefing_id": briefing_id}, indent=2),
        )
    return dated, latest


def main(argv=None) -> int:
    parser = ArgumentParser(description="Build a portfolio decision-support prompt.")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Generate an unsafe marked prompt when an account fails.",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        help="Use this decision-policy JSON instead of portfolio_policy.json.",
    )
    args = parser.parse_args(argv)
    if args.policy:
        set_active_policy(load_policy(args.policy))
    try:
        return _run(args)
    except AuthExpiredError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 2


def report_executions(results, as_of: datetime) -> None:
    """Mark recorded proposals the owner traded, before the prompt reads the history."""
    accounts_api, _creds = get_accounts_api()
    try:
        lines, problems = reconcile_context_file(
            CONTEXT_PATH, results, as_of, BRIEFINGS_DIR, accounts_api
        )
    except (OSError, ValueError) as exc:
        print(f"Execution check skipped: {exc}", file=sys.stderr)
        return
    for problem in problems:
        print(f"Transactions unavailable, using position changes only: {problem}")
    for line in lines:
        print(f"Proposal update: {line}")


def _run(args) -> int:
    print("Fetching live E*TRADE portfolio...")
    formatted, grand_total, npos, results, as_of = fetch_portfolio_block(
        verbose=True, allow_partial=args.allow_partial
    )
    if not any(result.get("error") for result in results):
        # Keep the structured payload so import_response.py can check a reply
        # against exact accounts and lots.
        formatted = format_portable_portfolio_text(formatted, results, as_of)

    report_executions(results, as_of)
    holdings, accounts = consolidate(results, grand_total)
    result = build_briefing(
        holdings, accounts, grand_total, as_of, formatted, results=results,
        live_build=True,
    )
    dated, latest = save_briefing_result(result, formatted, as_of)

    clipped = copy_to_clipboard(result.prompt)

    print()
    print("=" * 60)
    print(f"Processed prompt written: {dated}")
    print(f"Also:                      {latest}")
    print(f"Total liquid:              ${grand_total:,.0f}")
    print(f"Positions:                 {npos}")
    if clipped:
        print(
            "Clipboard:                 FULL PROMPT copied — paste into your preferred model for analysis"
        )
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
