"""Validate a model's briefing reply against the exact portfolio data and save it.

The reply must end with the fenced ``json`` block described in section 6 of
templates/briefing_prompt.md. Every number (proceeds, realized gain, post-trade
weights) is computed here from the saved portfolio payload; nothing the model
states is trusted. Read-only: no orders are ever placed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from argparse import ArgumentParser
from datetime import date, datetime
from pathlib import Path

from build_briefing_prompt import (
    consolidate,
    load_portfolio_context,
    sleeve_stats,
    top5_noncash_weight,
)
from get_portfolio import (
    LOT_QUANTITY_TOLERANCE,
    PortfolioDataError,
    account_tail,
    atomic_write_text,
    days_to_long_term,
    is_cash_symbol,
    long_term_date,
    now_et,
    parse_portable_portfolio_text,
    read_clipboard_text,
    term_from_lot,
    to_et,
)
from portfolio_policy import active_policy, load_policy, set_active_policy
from trim_rules import approved_exceptions
from vault_notes import check_vault_dir, write_vault_note

PROJECT_ROOT = Path(__file__).resolve().parent
BRIEFINGS_DIR = PROJECT_ROOT / "briefings"
RESPONSES_DIR = PROJECT_ROOT / "responses"
CONTEXT_PATH = PROJECT_ROOT / "portfolio_context.json"

ENGINES = ("codex", "claude", "chatgpt", "grok", "other")
VIEWS = frozenset({"ATTRACTIVE", "NEUTRAL", "UNATTRACTIVE", "INSUFFICIENT_EVIDENCE"})
ACTIONS = frozenset({"KEEP", "REDUCE", "REPLACE", "DEPLOY", "NO_ACTION"})
SIDES = frozenset({"SELL", "BUY"})
SCHEMA_VERSION = 1
LT_SOON_DAYS = 60
WASH_WINDOW_DAYS = 30

_JSON_FENCE = re.compile(r"```[ \t]*json[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_newlines(text: str) -> str:
    """Use one stable representation for file, clipboard, save, and hash paths."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def reply_hash(reply: str) -> str:
    return hashlib.sha256(normalize_newlines(reply).encode("utf-8")).hexdigest()


class Checks:
    """Ordered list of ERROR/WARN findings."""

    def __init__(self) -> None:
        self.items: list[dict] = []

    def error(self, code: str, message: str) -> None:
        self.items.append({"level": "ERROR", "code": code, "message": message})

    def warn(self, code: str, message: str) -> None:
        self.items.append({"level": "WARN", "code": code, "message": message})

    @property
    def has_error(self) -> bool:
        return any(c["level"] == "ERROR" for c in self.items)


def extract_json_block(reply: str) -> str | None:
    """Return the body of the LAST fenced json block, or None."""
    blocks = _JSON_FENCE.findall(reply or "")
    if blocks:
        return blocks[-1]
    return _find_bare_json_object(reply or "")


def _find_bare_json_object(reply: str) -> str | None:
    """Fallback for copies that dropped the fences: the LAST JSON object with a briefing_id."""
    decoder = json.JSONDecoder()
    found = None
    pos = reply.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(reply, pos)
        except json.JSONDecodeError:
            pos = reply.find("{", pos + 1)
            continue
        if isinstance(obj, dict) and "briefing_id" in obj:
            found = reply[pos:end]
        pos = reply.find("{", end)
    return found


def _valid_date(value) -> date | None:
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _money(x: float | None) -> str:
    if x is None:
        return "n/a"
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.2f}"


def _digits(text) -> str:
    return re.sub(r"\D", "", str(text or ""))


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _lots_of(holding: dict) -> list[dict]:
    if holding.get("lots"):
        return holding["lots"]
    if holding.get("date_acquired"):
        return [{
            "qty": holding.get("quantity") or 0.0,
            "total_cost": holding.get("total_cost") or 0.0,
            "acquired": holding["date_acquired"],
            "term_code": None,
        }]
    return []


def find_account(results: list[dict], raw_account) -> tuple[dict | None, str | None]:
    """Match an account by last-4 digits; returns (account, problem)."""
    wanted = _digits(raw_account)[-4:]
    if len(wanted) < 4:
        return None, f"account {raw_account!r} has no 4-digit tail"
    matches = [r for r in results if _digits(account_tail(r["label"]))[-4:] == wanted]
    if not matches:
        return None, f"account {raw_account!r} matches no account in the data"
    if len(matches) > 1:
        return None, f"account {raw_account!r} matches more than one account"
    return matches[0], None


def unit_value(holding: dict) -> float:
    """Dollar value of one unit as held: market value / quantity.

    For an option this includes the contract multiplier (quote price x 100),
    which a bare quote price would miss; for a stock it equals the price.
    """
    qty = holding.get("quantity") or 0.0
    if qty and holding.get("market_value") is not None:
        return holding["market_value"] / qty
    return holding.get("price") or 0.0


def underlying_of(symbol: str, holdings_by_symbol: dict | None = None) -> str:
    """Underlying ticker: the holding's own field, else the first word of an option symbol."""
    held = (holdings_by_symbol or {}).get(symbol)
    if held and held.get("underlying"):
        return str(held["underlying"]).upper()
    return str(symbol or "").split(" ")[0].upper()


def _find_holding(account: dict, ticker: str) -> dict | None:
    for holding in account["holdings"]:
        if holding["symbol"] == ticker:
            return holding
    return None


def _check_names(checks: Checks, parsed: dict, meta: dict, as_of_date: date) -> None:
    names = parsed.get("names")
    if names is None:
        names = []
    if not isinstance(names, list):
        checks.error("names_not_list", "\"names\" must be a list")
        names = []
    seen: dict[str, dict] = {}
    for entry in names:
        if not isinstance(entry, dict) or not str(entry.get("ticker") or "").strip():
            checks.error("name_bad_entry", f"names entry without a ticker: {entry!r}")
            continue
        seen[str(entry["ticker"]).upper().strip()] = entry
    for symbol in meta.get("focus_symbols") or []:
        entry = seen.get(str(symbol).upper())
        if entry is None:
            checks.error("missing_focus_name", f"focus name {symbol} has no entry in names")
            continue
        view, action = entry.get("view"), entry.get("action")
        if not isinstance(view, str) or view not in VIEWS:
            checks.error("invalid_view", f"{symbol}: view {view!r} is not one of {sorted(VIEWS)}")
        if not isinstance(action, str) or action not in ACTIONS:
            checks.error(
                "invalid_action", f"{symbol}: action {action!r} is not one of {sorted(ACTIONS)}"
            )
        sources = entry.get("sources")
        sources = [s for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
        dated = [_valid_date(s.get("date")) for s in sources]
        if action == "KEEP" and not any(d is not None for d in dated):
            checks.warn(
                "keep_without_dated_source",
                f"{symbol}: KEEP has no source with a valid YYYY-MM-DD date",
            )
        for d in dated:
            if d is not None and d > as_of_date:
                checks.warn(
                    "source_after_as_of",
                    f"{symbol}: source dated {d.isoformat()} is after the data date "
                    f"{as_of_date.isoformat()}",
                )


BINDING_RESPONSES = frozenset({"COMPLY", "EXCEPTION"})
REVIEW_RESPONSES = frozenset({"TRIM", "HOLD"})
REGIMES = frozenset({"RISK_ON", "NEUTRAL", "RISK_OFF"})
# Whole-share trades can land a few cents under a dollar minimum.
RULE_ROUNDING_DOLLARS = 1.0
MIN_REASON_CHARS = 20


def _evidence_problems(item: dict, as_of_date: date) -> list[str]:
    """What a cited explanation lacks: a reason, and a source with a URL and a real date."""
    problems = []
    if len(str(item.get("reason") or "").strip()) < MIN_REASON_CHARS:
        problems.append(f"a reason of at least {MIN_REASON_CHARS} characters")
    sources = item.get("sources")
    sources = [s for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
    cited = [
        s for s in sources
        if str(s.get("url") or "").startswith(("https://", "http://"))
        and (when := _valid_date(s.get("date"))) is not None
        and when <= as_of_date
    ]
    if not cited:
        problems.append(
            "a source with an http(s) URL and a real YYYY-MM-DD date on or before the data date"
        )
    return problems


def _net_sold(symbols: set[str], sells: list[dict], buys: list[dict]) -> float:
    """Dollar reduction in the symbols after every proposed trade: sales minus buys."""
    def total(trades):
        return sum(
            trade["record"].get("amount") or 0.0 for trade in trades
            if trade["ticker"] in symbols and not trade["record"].get("cash_symbol")
        )
    return total(sells) - total(buys)


def _check_regime(checks, parsed, sells, buys, policy, as_of_date) -> None:
    regime = parsed.get("market_regime")
    value = str(regime.get("regime") or "").upper() if isinstance(regime, dict) else ""
    if value not in REGIMES:
        checks.error(
            "market_regime_missing",
            f"market_regime.regime must be one of {sorted(REGIMES)}",
        )
        return
    problems = _evidence_problems(regime, as_of_date)
    if problems:
        checks.error("market_regime_unsupported", "market_regime needs " + " and ".join(problems))
    sleeve = set(policy.sleeves["direct_ai_semi"])
    if value == "RISK_OFF" and _net_sold(sleeve, sells, buys) <= 0:
        checks.warn(
            "risk_off_without_sleeve_sale",
            "RISK_OFF but the proposal does not reduce the direct AI/semi sleeve",
        )


def _check_rule_responses(checks, parsed, meta, sells, buys, as_of_date) -> list[dict]:
    """Binding limits need COMPLY or an EXCEPTION request; reviews need TRIM or HOLD.

    COMPLY and TRIM are checked on net exposure after all trades, so selling and
    buying back the same name does not count. An EXCEPTION leaves the limit
    unresolved until the owner approves it. Returns the answers that passed, which
    are the only ones the decision history (and so the review cooldown) records.
    """
    valid: list[dict] = []
    fired = [row for row in meta.get("rule_triggers") or [] if isinstance(row, dict)]
    raw = parsed.get("rule_responses")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        checks.error("rule_responses_not_list", "\"rule_responses\" must be a list")
        raw = []
    responses = {
        str(item.get("rule") or "").upper().strip(): item
        for item in raw if isinstance(item, dict)
    }
    known = {str(row.get("rule_id")) for row in fired}
    for rule_id in sorted(set(responses) - known):
        checks.warn("rule_response_unknown", f"{rule_id}: no such rule fired in this briefing")
    for row in fired:
        rule_id = str(row.get("rule_id"))
        label = f"{rule_id} {row.get('kind')} ({row.get('scope')})"
        item = responses.get(rule_id)
        if item is None:
            checks.error("rule_response_missing", f"{label}: fired but has no rule_responses entry")
            continue
        allowed = BINDING_RESPONSES if row.get("binding", True) else REVIEW_RESPONSES
        response = str(item.get("response") or "").upper().strip()
        if response not in allowed:
            checks.error(
                "rule_response_invalid",
                f"{label}: response {item.get('response')!r} is not "
                f"{' or '.join(sorted(allowed))}",
            )
            continue
        answer = {
            "rule": rule_id, "kind": row.get("kind"), "scope": row.get("scope"),
            "response": response, "reason": str(item.get("reason") or "").strip(),
        }
        if response in {"EXCEPTION", "HOLD"}:
            problems = _evidence_problems(item, as_of_date)
            if problems:
                checks.error(
                    "rule_reason_incomplete", f"{label}: {response} needs " + " and ".join(problems)
                )
                continue
            if response == "EXCEPTION":
                checks.warn(
                    "binding_limit_unresolved",
                    f"{label}: the model requests an exception; the limit stays unresolved "
                    "until the owner approves it in portfolio_context.json limit_exceptions",
                )
            valid.append(answer)
            continue
        symbols = {str(s).upper() for s in row.get("symbols") or []}
        net = _net_sold(symbols, sells, buys)
        minimum = float(row.get("min_sell") or 0.0)
        if net <= 0 or net < minimum - RULE_ROUNDING_DOLLARS:
            checks.error(
                "rule_trim_too_small",
                f"{label}: {response} needs a net reduction of at least {_money(minimum)} in "
                f"{', '.join(sorted(symbols))} after all trades; the proposal reduces it by "
                f"{_money(net)}",
            )
            continue
        valid.append(answer)
    return valid


def _check_hard_cap_after_buys(checks, buys, weights, policy, context, as_of_date) -> None:
    """A purchase may not leave a name above the hard cap without an owner-approved exception."""
    rules = policy.trim_rules
    if rules is None:
        return
    approved = approved_exceptions(context, as_of_date.isoformat())
    index_funds = set(policy.sleeves["broad_index"])
    for ticker in sorted({buy["ticker"] for buy in buys} - index_funds):
        issuer = policy.issuer_of(ticker)
        after = weights["issuers_after"].get(issuer, 0.0)
        if after <= rules.single_name_hard_cap_pct:
            continue
        exception = approved.get(("HARD_CAP", issuer)) or approved.get(("HARD_CAP", ticker))
        if exception:
            checks.warn(
                "hard_cap_exception_used",
                f"{ticker} would be {after:.2f}% after the trades; the owner approved a "
                f"hard-cap exception until {exception['approved_until']}",
            )
            continue
        checks.error(
            "hard_cap_exceeded_by_buy",
            f"buying {ticker} leaves {issuer} at {after:.2f}% after the trades, above the "
            f"{rules.single_name_hard_cap_pct:g}% hard cap",
        )


def _lot_label(lot: dict) -> str:
    return to_et(lot["acquired"]).date().isoformat() if lot.get("acquired") else "unknown date"


def _check_sell(checks, trade, account, holding, as_of, sells_by_holding, lot_used):
    tid, ticker, qty = trade["id"], trade["ticker"], trade["quantity"]
    rec = trade["record"]
    key = (account["label"], ticker)
    sold_so_far = sells_by_holding.get(key, 0.0) + qty
    if holding is None:
        checks.error("sell_not_held", f"{tid}: {ticker} is not held in {account['label']}")
        return
    if sold_so_far > holding["quantity"] + LOT_QUANTITY_TOLERANCE:
        checks.error(
            "sell_exceeds_holding",
            f"{tid}: selling {qty:g} {ticker} (total {sold_so_far:g}) but "
            f"{account['label']} holds {holding['quantity']:g}",
        )
        return
    sells_by_holding[key] = sold_so_far
    price = unit_value(holding)
    rec["price"] = price
    rec["amount"] = qty * price
    rec["valid"] = True
    taxable = account.get("tax_bucket") == "taxable"
    if is_cash_symbol(ticker):
        rec["tax_note"] = "cash-equivalent, no gain computed"
        rec["cash_symbol"] = True
        return
    if not taxable:
        rec["tax_note"] = "no CG tax"
        return

    acquired_text = trade.get("lot_acquired")
    wanted = _valid_date(acquired_text)
    if wanted is None:
        checks.error(
            "lot_acquired_required",
            f"{tid}: taxable SELL of {ticker} needs lot_acquired as YYYY-MM-DD "
            f"(got {acquired_text!r})",
        )
        return
    lots = _lots_of(holding)
    candidates = [
        (i, lot) for i, lot in enumerate(lots)
        if lot.get("acquired") is not None and to_et(lot["acquired"]).date() == wanted
    ]
    if not candidates:
        checks.error(
            "lot_not_found",
            f"{tid}: no {ticker} lot acquired {wanted.isoformat()} in {account['label']}",
        )
        return
    chosen = None
    for i, lot in candidates:
        used = lot_used.get((account["label"], ticker, i), 0.0)
        if used + qty <= lot["qty"] + LOT_QUANTITY_TOLERANCE:
            chosen = (i, lot, used)
            break
    if chosen is None:
        capacity = sum(lot["qty"] for _i, lot in candidates)
        checks.error(
            "sell_exceeds_lot",
            f"{tid}: selling {qty:g} {ticker} from the {wanted.isoformat()} lot exceeds its "
            f"remaining quantity (lot {capacity:g}, already sold in this proposal "
            f"{sum(lot_used.get((account['label'], ticker, i), 0.0) for i, _l in candidates):g})",
        )
        return
    i, lot, used = chosen
    lot_used[(account["label"], ticker, i)] = used + qty
    if not lot.get("total_cost") or lot["total_cost"] <= 0:
        rec.update({"lot_acquired": wanted.isoformat(), "tax_note": "cost basis unknown",
                    "lot_index": i})
        checks.warn(
            "basis_unknown",
            f"{tid}: {ticker} lot {wanted.isoformat()} has no cost basis in the data; "
            "realized gain not computed. Check the basis in E*TRADE before selling.",
        )
        return
    basis_per_share = lot["total_cost"] / lot["qty"]
    gain = qty * (price - basis_per_share)
    term = term_from_lot(lot, as_of)
    dtl = days_to_long_term(lot, as_of)
    rec.update({
        "lot_acquired": wanted.isoformat(),
        "basis_per_share": basis_per_share,
        "realized_gain": gain,
        "term": term,
        "days_to_long_term": dtl,
        "tax_note": "taxable",
        "lot_index": i,
    })
    if gain > 0 and term == "ST" and dtl is not None and dtl <= LT_SOON_DAYS:
        lt_date = long_term_date(lot["acquired"]).date().isoformat()
        rec["lt_date"] = lt_date
        checks.warn(
            "st_gain_turns_lt_soon",
            f"{tid}: {ticker} lot {wanted.isoformat()} sells at a short-term gain of "
            f"{_money(gain)}; it turns long-term in {dtl} days (on {lt_date})",
        )


def _check_buy(checks, trade, holdings_by_symbol):
    tid, ticker, qty = trade["id"], trade["ticker"], trade["quantity"]
    rec = trade["record"]
    held = holdings_by_symbol.get(ticker)
    price = unit_value(held) if held else None
    if price is None and _is_number(trade.get("est_price")) and trade["est_price"] > 0:
        price = float(trade["est_price"])
    rec["valid"] = True
    if price is None:
        checks.warn(
            "cost_not_checked",
            f"{tid}: BUY {ticker} is not held and has no est_price; cost not checked",
        )
        return
    rec["price"] = price
    rec["amount"] = qty * price


def _funding_checks(checks, buys, by_id, cash_available):
    cash_remaining = dict(cash_available)
    source_used: dict[str, float] = {}
    for trade in buys:
        tid = trade["id"]
        amount = trade["record"].get("amount")
        if amount is None:
            continue
        label = trade["account_label"]
        funded = trade.get("funded_by")
        if not isinstance(funded, str) or not funded.strip():
            checks.error("funded_by_missing", f"{tid}: BUY has no funded_by")
            continue
        funded = funded.strip()
        if funded.upper() == "CASH":
            if amount > cash_remaining.get(label, 0.0) + 0.005:
                checks.error(
                    "insufficient_cash",
                    f"{tid}: BUY costs {_money(amount)} but only "
                    f"{_money(cash_remaining.get(label, 0.0))} of actual CASH is available "
                    f"in {label}; name a same-account SELL trade as funded_by",
                )
            else:
                cash_remaining[label] = cash_remaining.get(label, 0.0) - amount
            continue
        if funded.upper() in active_policy().cash_symbols:
            if amount <= cash_remaining.get(label, 0.0) + 0.005:
                cash_remaining[label] = cash_remaining.get(label, 0.0) - amount
                checks.warn(
                    "cash_equivalent_label_ignored",
                    f"{tid}: funded_by {funded!r} is not funding evidence; actual CASH "
                    "covers this BUY",
                )
            else:
                checks.error(
                    "funding_sale_required",
                    f"{tid}: funded_by {funded!r} is only a label. Sell the funding security "
                    "explicitly in the same account and reference that SELL trade id.",
                )
            continue
        source = by_id.get(funded)
        if source is None:
            checks.error("funded_by_unknown", f"{tid}: funded_by {funded!r} is not a trade id")
        elif source["side"] != "SELL":
            checks.error("funded_by_not_sell", f"{tid}: funded_by {funded!r} is not a SELL")
        elif source.get("account_label") != trade.get("account_label"):
            checks.error(
                "funded_by_other_account",
                f"{tid}: funded by {funded} in {source.get('account_label')}, but cash cannot "
                f"move between accounts (this BUY is in {trade.get('account_label')})",
            )
        elif not source["record"].get("valid") or source["record"].get("amount") is None:
            checks.error(
                "funding_source_invalid", f"{tid}: funding SELL {funded} did not validate"
            )
        else:
            proceeds = source["record"]["amount"]
            used = source_used.get(funded, 0.0)
            source_part = min(amount, max(0.0, proceeds - used))
            cash_part = amount - source_part
            if cash_part > cash_remaining.get(label, 0.0) + 0.005:
                code = "funding_overallocated" if used > 0 else "funding_insufficient"
                checks.error(
                    code,
                    f"{tid}: BUY costs {_money(amount)}, but {funded} has only "
                    f"{_money(max(0.0, proceeds - used))} unallocated and the account has "
                    f"only {_money(cash_remaining.get(label, 0.0))} remaining CASH",
                )
            else:
                source_used[funded] = used + source_part
                cash_remaining[label] = cash_remaining.get(label, 0.0) - cash_part


def _check_trades(checks, parsed, results, as_of, holdings_by_symbol):
    raw_trades = parsed.get("trades")
    if raw_trades is None:
        raw_trades = []
    if not isinstance(raw_trades, list):
        checks.error("trades_not_list", "\"trades\" must be a list")
        raw_trades = []

    trades: list[dict] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_trades, start=1):
        if not isinstance(raw, dict):
            checks.error("trade_bad_entry", f"trade #{index} is not an object")
            continue
        tid = str(raw.get("id") or f"#{index}")
        if tid in seen_ids:
            checks.error("duplicate_trade_id", f"trade id {tid} is used more than once")
        seen_ids.add(tid)
        trade = dict(raw)
        trade["id"] = tid
        trade["side"] = raw.get("side")
        trade["ticker"] = str(raw.get("ticker") or "").upper().strip()
        trade["record"] = {"valid": False}
        trades.append(trade)

    sells_by_holding: dict[tuple[str, str], float] = {}
    lot_used: dict[tuple[str, str, int], float] = {}
    by_id = {t["id"]: t for t in trades}
    structurally_ok: list[dict] = []
    for trade in trades:
        tid = trade["id"]
        if not isinstance(trade["side"], str) or trade["side"] not in SIDES:
            checks.error("invalid_side", f"{tid}: side {trade['side']!r} is not SELL or BUY")
            continue
        if not trade["ticker"]:
            checks.error("trade_missing_ticker", f"{tid}: no ticker")
            continue
        account, problem = find_account(results, trade.get("account"))
        if account is None:
            checks.error("account_not_found", f"{tid}: {problem}")
            continue
        trade["account_label"] = account["label"]
        qty = trade.get("quantity")
        if not _is_number(qty) or not qty > 0:
            checks.error("invalid_quantity", f"{tid}: quantity {qty!r} must be a number > 0")
            continue
        trade["quantity"] = float(qty)
        trade["_account"] = account
        structurally_ok.append(trade)

    for trade in structurally_ok:
        if trade["side"] == "SELL":
            account = trade["_account"]
            holding = _find_holding(account, trade["ticker"])
            _check_sell(checks, trade, account, holding, as_of, sells_by_holding, lot_used)
        else:
            _check_buy(checks, trade, holdings_by_symbol)

    sells = [t for t in structurally_ok if t["side"] == "SELL" and t["record"]["valid"]]
    buys = [t for t in structurally_ok if t["side"] == "BUY"]

    # Actual CASH is distinct from securities the policy treats as cash equivalents.
    cash_available: dict[str, float] = {}
    economic_available: dict[str, float] = {}
    for account in results:
        cash_available[account["label"]] = sum(
            h["market_value"] for h in account["holdings"]
            if (h.get("symbol") or "").upper() == "CASH"
        )
        economic_available[account["label"]] = cash_available[account["label"]]
    for sell in sells:
        economic_available[sell["account_label"]] += sell["record"]["amount"]
    _funding_checks(checks, buys, by_id, cash_available)

    _check_wash_sales(checks, sells, buys, results, as_of)
    return trades, sells, buys, economic_available


def _check_wash_sales(checks, sells, buys, results, as_of) -> None:
    as_of_date = to_et(as_of).date()
    by_symbol = {
        h["symbol"]: h for account in results for h in account["holdings"]
    }
    issuer_of = active_policy().issuer_of
    for sell in sells:
        rec = sell["record"]
        gain = rec.get("realized_gain")
        if gain is None or gain >= 0 or sell["_account"].get("tax_bucket") != "taxable":
            continue
        tid, ticker = sell["id"], sell["ticker"]
        underlying = underlying_of(ticker, by_symbol)
        for buy in buys:
            bought = underlying_of(buy["ticker"], by_symbol)
            if bought == underlying:
                checks.error(
                    "wash_sale_buy_in_proposal",
                    f"{tid}: sells {ticker} at a loss of {_money(gain)} while {buy['id']} buys "
                    f"{ticker} in {buy['account_label']}: wash sale",
                )
            elif issuer_of(bought) == issuer_of(underlying):
                checks.warn(
                    "wash_sale_possible",
                    f"{tid}: POSSIBLE wash sale: sells {ticker} at a loss of {_money(gain)} while "
                    f"{buy['id']} buys {buy['ticker']}, another share class of the same company, "
                    f"in {buy['account_label']}",
                )
        recent = []
        for account in results:
            for holding in account["holdings"]:
                held = underlying_of(holding["symbol"], by_symbol)
                if issuer_of(held) != issuer_of(underlying):
                    continue
                for i, lot in enumerate(_lots_of(holding)):
                    if lot.get("acquired") is None:
                        continue
                    if (
                        account["label"] == sell["account_label"]
                        and holding["symbol"] == ticker
                        and i == rec.get("lot_index")
                    ):
                        continue  # the lot being sold is not its own replacement
                    age = (as_of_date - to_et(lot["acquired"]).date()).days
                    if 0 <= age <= WASH_WINDOW_DAYS:
                        recent.append(
                            f"{account['label']} {holding['symbol']} lot {_lot_label(lot)}"
                        )
        if recent:
            checks.warn(
                "wash_sale_possible",
                f"{tid}: POSSIBLE wash sale: {ticker}, or a security treated as "
                "possibly identical, was bought within 30 days before "
                f"the data date ({'; '.join(recent)})",
            )
        checks.warn(
            "wash_sale_verify",
            f"{tid}: loss sale of {ticker} ({_money(gain)}). Owner must verify: {ticker} "
            "(any share class) purchases in the 30 days after the sale, spouse accounts, "
            "dividend reinvestment, and other brokers",
        )


def _weights(holdings, total, symbols, policy):
    direct = policy.sleeves["direct_ai_semi"]
    broad = policy.sleeves["broad_ai_cycle"]
    pseudo = [{"symbol": s, "market_value": v} for s, v in holdings.items()]
    return {
        "direct_ai_semi": sleeve_stats(pseudo, direct, total)[1],
        "broad_ai_cycle": sleeve_stats(pseudo, broad, total)[1],
        "top5_noncash": top5_noncash_weight(holdings, total),
        "tickers": {
            s: (holdings.get(s, 0.0) / total * 100 if total else 0.0) for s in symbols
        },
    }


def _check_weights(checks, sells, buys, grand_total, policy, results):
    # Non-cash market value per symbol across accounts, before and after.
    before: dict[str, float] = {}
    cash_before = 0.0
    for account in results:
        for holding in account["holdings"]:
            if is_cash_symbol(holding["symbol"]):
                cash_before += holding["market_value"]
            else:
                symbol = holding["symbol"]
                before[symbol] = before.get(symbol, 0.0) + holding["market_value"]
    after = dict(before)
    cash_after = cash_before
    for trade in sells + buys:
        rec = trade["record"]
        amount = rec.get("amount")
        if amount is None or rec.get("cash_symbol"):
            continue
        if trade["side"] == "SELL":
            after[trade["ticker"]] = after.get(trade["ticker"], 0.0) - amount
            cash_after += amount
        else:
            after[trade["ticker"]] = after.get(trade["ticker"], 0.0) + amount
            cash_after -= amount

    traded = sorted({t["ticker"] for t in sells + buys if not is_cash_symbol(t["ticker"])})
    w_before = _weights(before, grand_total, traded, policy)
    w_after = _weights(after, grand_total, traded, policy)
    limit = policy.cluster_do_not_increase_pct
    direct = set(policy.sleeves["direct_ai_semi"])
    for buy in buys:
        if buy["ticker"] in direct and (
            w_before["direct_ai_semi"] >= limit or w_after["direct_ai_semi"] >= limit
        ):
            checks.error(
                "direct_sleeve_no_add",
                f"{buy['id']}: BUY {buy['ticker']} adds to the direct AI/semi sleeve, which is "
                f"{w_before['direct_ai_semi']:.2f}% before and {w_after['direct_ai_semi']:.2f}% "
                f"after (no-add limit {limit:g}%)",
            )

    def pct(value: float) -> float:
        return value / grand_total * 100 if grand_total else 0.0

    cap = policy.single_name_cap_pct
    issuers_after: dict[str, float] = {}
    for symbol, value in after.items():
        issuer = policy.issuer_of(symbol)
        issuers_after[issuer] = issuers_after.get(issuer, 0.0) + pct(value)
    for ticker in sorted({b["ticker"] for b in buys}):
        weight = issuers_after.get(policy.issuer_of(ticker), 0.0)
        if weight > cap:
            checks.warn(
                "single_name_cap_exceeded",
                f"{ticker} would be {weight:.2f}% after the trades (single-name cap {cap:g}%)",
            )

    return {
        "total_value": grand_total,
        "tickers": {
            t: {"before": w_before["tickers"][t], "after": w_after["tickers"][t]} for t in traded
        },
        "issuers_after": issuers_after,
        "sleeves": {
            name: {"before": w_before[name], "after": w_after[name]}
            for name in ("direct_ai_semi", "broad_ai_cycle")
        },
        "top5_noncash": {"before": w_before["top5_noncash"], "after": w_after["top5_noncash"]},
        "cash": {"before": pct(cash_before), "after": pct(cash_after)},
    }


def _tax_summary(sells) -> dict:
    st_gain = lt_gain = losses = 0.0
    for sell in sells:
        gain = sell["record"].get("realized_gain")
        if gain is None:
            continue
        if gain < 0:
            losses += gain
        elif sell["record"].get("term") == "LT":
            lt_gain += gain
        else:
            st_gain += gain  # an unknown term is treated as short-term
    return {
        "taxable_st_gain": st_gain,
        "taxable_lt_gain": lt_gain,
        "taxable_losses": losses,
        "taxable_net": st_gain + lt_gain + losses,
    }


def validate_reply(
    reply: str, meta: dict, results: list[dict], grand_total: float, as_of: datetime,
    context: dict | None = None,
):
    """Return (checks, parsed, computed). Never raises on bad model output."""
    checks = Checks()
    computed: dict = {
        "rule_answers": [],
        "trades": [],
        "weights": None,
        "tax_summary": None,
        "funding_status": "STRUCTURAL_CHECKS_PENDING_SETTLEMENT_UNKNOWN",
    }
    block = extract_json_block(reply)
    if block is None:
        checks.error(
            "no_json_block",
            "no ```json block (or bare JSON object with a briefing_id) found in the reply",
        )
        return checks, None, computed
    try:
        parsed = json.loads(block)
    except json.JSONDecodeError as exc:
        checks.error("invalid_json", f"the final json block is not valid JSON: {exc}")
        return checks, None, computed
    if not isinstance(parsed, dict):
        checks.error("json_not_object", "the final json block must be a JSON object")
        return checks, None, computed

    policy = active_policy()
    as_of_date = to_et(as_of).date()
    if parsed.get("briefing_id") != meta.get("briefing_id"):
        checks.error(
            "briefing_id_mismatch",
            f"briefing_id {parsed.get('briefing_id')!r} does not match "
            f"{meta.get('briefing_id')!r}: "
            "the reply is for a different prompt or data",
        )
    if parsed.get("web_research") is not True:
        checks.warn("web_research_not_confirmed", "web_research is not true; claims are unsourced")
        if parsed.get("trades"):
            checks.error(
                "web_research_required_for_trades",
                "trades were proposed without web_research: true",
            )
        names = parsed.get("names") if isinstance(parsed.get("names"), list) else []
        unsupported = sorted(
            str(n.get("ticker"))
            for n in names
            if isinstance(n, dict)
            and (n.get("view") != "INSUFFICIENT_EVIDENCE" or n.get("action") != "NO_ACTION")
        )
        if unsupported:
            checks.error(
                "views_without_research",
                "without web research every name must be INSUFFICIENT_EVIDENCE / NO_ACTION; "
                f"got other views or actions for {', '.join(unsupported)}",
            )

    _check_names(checks, parsed, meta, as_of_date)
    holdings, _accounts = consolidate(results, grand_total)
    holdings_by_symbol = {h["symbol"]: h for h in holdings}
    trades, sells, buys, available = _check_trades(
        checks, parsed, results, as_of, holdings_by_symbol
    )
    computed["weights"] = _check_weights(
        checks, sells, buys, grand_total, policy, results
    )
    _check_hard_cap_after_buys(checks, buys, computed["weights"], policy, context, as_of_date)
    if parsed.get("web_research") is True:
        computed["rule_answers"] = _check_rule_responses(
            checks, parsed, meta, sells, buys, as_of_date
        )
        if meta.get("regime_required"):
            _check_regime(checks, parsed, sells, buys, policy, as_of_date)
    elif meta.get("rule_triggers"):
        checks.warn(
            "rule_responses_deferred",
            "rules fired but the reply did no web research; rerun with search to answer them",
        )
    computed["tax_summary"] = _tax_summary(sells)
    computed["cash_available_by_account"] = available
    for trade in trades:
        rec = {k: v for k, v in trade["record"].items() if k != "lot_index"}
        rec.update({
            "id": trade["id"],
            "side": trade["side"],
            "ticker": trade["ticker"],
            "account": trade.get("account_label") or trade.get("account"),
            "quantity": trade.get("quantity"),
        })
        computed["trades"].append(rec)
    computed["funding_status"] = (
        "STRUCTURAL_ERRORS_SETTLEMENT_UNKNOWN"
        if checks.has_error
        else "STRUCTURAL_CHECKS_PASSED_SETTLEMENT_UNKNOWN"
    )
    return checks, parsed, computed


def status_of(checks: Checks) -> str:
    return "REJECTED" if checks.has_error else "ACCEPTED"


def _unique_stem(directory: Path, stem: str) -> str:
    candidate, n = stem, 1
    while (directory / f"{candidate}.md").exists() or (directory / f"{candidate}.json").exists():
        n += 1
        candidate = f"{stem}_{n}"
    return candidate


def save_response(
    reply, meta, engine, status, parsed, checks, computed, date_str
) -> tuple[Path, Path]:
    RESPONSES_DIR.mkdir(parents=True, exist_ok=True)
    reply = normalize_newlines(reply)
    stem = _unique_stem(RESPONSES_DIR, f"{date_str}_{engine}")
    md_path = RESPONSES_DIR / f"{stem}.md"
    json_path = RESPONSES_DIR / f"{stem}.json"
    payload = {
        "schema_version": SCHEMA_VERSION,
        "briefing_id": meta.get("briefing_id"),
        "engine": engine,
        "imported_at": now_et().isoformat(),
        "status": status,
        "reply_sha256": reply_hash(reply),
        "parsed": parsed,
        "checks": checks.items,
        "computed": computed,
    }
    atomic_write_text(md_path, reply)
    atomic_write_text(json_path, json.dumps(payload, indent=2, ensure_ascii=False))
    return md_path, json_path


def record_accepted_response(
    path: Path,
    parsed: dict,
    meta: dict,
    engine: str,
    response_sha256: str,
    rule_answers: list[dict] | None = None,
) -> None:
    """Append validated model provenance without changing owner-maintained research.

    ``rule_answers`` must be the answers validate_reply accepted; they start the
    review cooldown, so unvalidated ones would silence a review nobody completed.
    """
    context = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(context, dict):
        raise PortfolioDataError(f"{path} must contain a JSON object")
    record_key = f"{meta.get('briefing_id')}:{engine}:{response_sha256}"
    history = context.setdefault("decision_history", [])
    if not isinstance(history, list):
        raise PortfolioDataError("portfolio_context.json decision_history must be a list")
    if not any(isinstance(item, dict) and item.get("record_id") == record_key for item in history):
        names = [item for item in parsed.get("names") or [] if isinstance(item, dict)]
        actions = [
            f"{item.get('ticker', 'UNKNOWN')} {item.get('action', 'UNKNOWN')}"
            for item in names
        ]
        triggers = [
            f"{item.get('ticker', 'UNKNOWN')}: {item['trigger']}"
            for item in names if item.get("trigger")
        ]
        rule_answers = list(rule_answers or [])
        explanations = []
        for answer in rule_answers:
            rule_id, response = answer["rule"], answer["response"]
            if response == "EXCEPTION":
                actions.append(f"{rule_id} EXCEPTION REQUESTED (limit unresolved)")
            else:
                actions.append(f"{rule_id} {response}")
            if response in {"EXCEPTION", "HOLD"}:
                explanations.append(f"{rule_id} {response}: {answer['reason']}")
        regime = parsed.get("market_regime")
        if isinstance(regime, dict) and regime.get("regime"):
            actions.append(f"regime {regime['regime']}")
        history.append({
            "record_id": record_key,
            "source_briefing_id": meta.get("briefing_id"),
            "source_reply_sha256": response_sha256,
            "as_of": str(meta.get("as_of") or "")[:10],
            "engine": engine,
            "scope": ", ".join(str(item.get("ticker") or "UNKNOWN") for item in names)
            or "portfolio",
            "portfolio_action": "; ".join(actions) or "NO_ACTION",
            "decision_basis": "MODEL RECOMMENDATION — STRUCTURE VALIDATED ONLY",
            **({"rationale": "; ".join(explanations)} if explanations else {}),
            "decision_trigger": "; ".join(triggers) or "UNKNOWN",
            "approval_state": "NOT APPROVED / NOT EXECUTED",
            "proposed_trades": parsed.get("trades") or [],
            **({"rule_answers": [
                {k: a[k] for k in ("rule", "kind", "scope", "response")} for a in rule_answers
            ]} if rule_answers else {}),
        })
    if (
        meta.get("candidate_refresh_requested")
        and parsed.get("candidate_review_completed") is True
        and parsed.get("web_research") is True
    ):
        reviews = context.setdefault("candidate_review_history", [])
        if not isinstance(reviews, list):
            raise PortfolioDataError(
                "portfolio_context.json candidate_review_history must be a list"
            )
        if not any(
            isinstance(item, dict) and item.get("record_id") == record_key for item in reviews
        ):
            reviews.append({
                "record_id": record_key,
                "source_briefing_id": meta.get("briefing_id"),
                "engine": engine,
                "completed_at": now_et().date().isoformat(),
            })
    atomic_write_text(path, json.dumps(context, indent=2, ensure_ascii=False) + "\n")


def format_report(status, checks, computed, engine, date_str) -> str:
    lines = [f"Import of {engine} reply for {date_str}: {status}", ""]
    for level in ("ERROR", "WARN"):
        items = [c for c in checks.items if c["level"] == level]
        lines.append(f"{level}S ({len(items)})")
        lines.extend(f"  [{c['code']}] {c['message']}" for c in items)
        if not items:
            lines.append("  none")
        lines.append("")
    trades = computed.get("trades") or []
    if trades:
        lines.append(
            f"FUNDING: {computed.get('funding_status')}. Settlement and broker buying capacity "
            "remain UNKNOWN and require broker confirmation."
        )
        lines.append("")
        lines.append("COMPUTED TRADES")
        for t in trades:
            amount = _money(t.get("amount"))
            row = (
                f"  {t['id']}: {t['side']} {t.get('quantity'):g} {t['ticker']} in {t['account']}"
                f" @ {_money(t.get('price'))} = {amount}"
                if t.get("quantity") is not None
                else f"  {t['id']}: {t['side']} {t['ticker']} (not computed)"
            )
            if t.get("realized_gain") is not None:
                row += (
                    f" | lot {t.get('lot_acquired')}, realized {_money(t['realized_gain'])} "
                    f"{t.get('term')}"
                )
                if t.get("days_to_long_term") is not None:
                    row += f", LT in {t['days_to_long_term']}d"
            elif t.get("tax_note"):
                row += f" | {t['tax_note']}"
            lines.append(row)
        lines.append("")
    summary = computed.get("tax_summary")
    if summary and trades:
        lines.append("TAXABLE REALIZED SUMMARY")
        lines.append(f"  ST gain {_money(summary['taxable_st_gain'])}, "
                     f"LT gain {_money(summary['taxable_lt_gain'])}, "
                     f"losses {_money(summary['taxable_losses'])}, "
                     f"net {_money(summary['taxable_net'])}")
        lines.append("")
    weights = computed.get("weights")
    if weights and trades:
        lines.append("WEIGHTS BEFORE -> AFTER")
        for ticker, w in weights["tickers"].items():
            lines.append(f"  {ticker}: {w['before']:.2f}% -> {w['after']:.2f}%")
        for name, w in weights["sleeves"].items():
            lines.append(f"  sleeve {name}: {w['before']:.2f}% -> {w['after']:.2f}%")
        top5 = weights["top5_noncash"]
        lines.append(f"  top-5 non-cash: {top5['before']:.2f}% -> {top5['after']:.2f}%")
        cash = weights["cash"]
        lines.append(f"  cash: {cash['before']:.2f}% -> {cash['after']:.2f}%")
        lines.append("")
    return "\n".join(lines)


def _read_reply(args) -> str:
    if args.from_clipboard:
        return normalize_newlines(read_clipboard_text())
    if args.input_file == "-":
        return normalize_newlines(sys.stdin.read())
    raw = Path(args.input_file).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return normalize_newlines(raw.decode("utf-16"))
    return normalize_newlines(raw.decode("utf-8-sig", errors="replace"))


def _load_briefing(
    date_arg: str | None, briefing_id: str | None = None
) -> tuple[dict, str]:
    if briefing_id:
        path = BRIEFINGS_DIR / f"briefing_{briefing_id}.json"
        if not path.exists():
            latest = BRIEFINGS_DIR / "briefing_latest.json"
            if latest.exists():
                latest_meta = json.loads(latest.read_text(encoding="utf-8"))
                if latest_meta.get("briefing_id") == briefing_id:
                    path = latest
    elif date_arg:
        candidates = sorted(BRIEFINGS_DIR.glob(f"briefing_{date_arg}*.json"))
        by_identity = {}
        for candidate in candidates:
            candidate_meta = json.loads(candidate.read_text(encoding="utf-8"))
            identity = candidate_meta.get("briefing_id") or candidate.name
            by_identity.setdefault(identity, candidate)
        if len(by_identity) > 1:
            raise PortfolioDataError(
                f"Multiple briefings exist for {date_arg}; import by exact briefing_id"
            )
        path = (
            next(iter(by_identity.values()))
            if by_identity
            else BRIEFINGS_DIR / f"briefing_{date_arg}.json"
        )
    else:
        path = BRIEFINGS_DIR / "briefing_latest.json"
    if not path.exists():
        raise PortfolioDataError(f"{path} not found; run build_briefing_prompt.py first")
    meta = json.loads(path.read_text(encoding="utf-8"))
    if briefing_id and meta.get("briefing_id") != briefing_id:
        raise PortfolioDataError(f"No saved briefing matches briefing_id {briefing_id}")
    date_str = str(meta.get("as_of") or "")[:10]
    if not _valid_date(date_str):
        raise PortfolioDataError(f"cannot determine the briefing date from {path}")
    return meta, date_str


def main(argv=None) -> int:
    parser = ArgumentParser(
        description="Validate a model's briefing reply against the portfolio data and save it."
    )
    parser.add_argument("--engine", required=True, choices=ENGINES)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--from-clipboard", action="store_true", help="Read the reply from the clipboard."
    )
    source.add_argument("--input-file", help="Read the reply from a file, or '-' for stdin.")
    parser.add_argument("--date", help="Briefing date YYYY-MM-DD (default: briefing_latest.json).")
    parser.add_argument(
        "--briefing-id", help="Exact saved briefing identity (normally read from reply)."
    )
    parser.add_argument(
        "--policy", type=Path, help="Use this policy JSON instead of portfolio_policy.json."
    )
    parser.add_argument(
        "--vault-dir", type=Path,
        help="Folder for the reply's Obsidian note (default: ETRADE_VAULT_BRIEFINGS_DIR).",
    )
    args = parser.parse_args(argv)
    if args.date and not _valid_date(args.date):
        parser.error("--date must be YYYY-MM-DD")
    if args.policy:
        set_active_policy(load_policy(args.policy))
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    try:
        reply = _read_reply(args)
        reply_id = None
        block = extract_json_block(reply)
        if block:
            try:
                preliminary = json.loads(block)
                if isinstance(preliminary, dict) and preliminary.get("briefing_id"):
                    reply_id = str(preliminary["briefing_id"])
            except json.JSONDecodeError:
                pass
        selected_id = args.briefing_id or (None if args.date else reply_id)
        meta, date_str = _load_briefing(args.date, selected_id)
        portfolio_path = BRIEFINGS_DIR / str(meta.get("portfolio_file") or "")
        text = portfolio_path.read_text(encoding="utf-8")
        _formatted, grand_total, _n, results, as_of = parse_portable_portfolio_text(text)
    except (PortfolioDataError, OSError, ValueError) as exc:
        print(f"Cannot import: {exc}", file=sys.stderr)
        return 2

    context, _context_status = load_portfolio_context(CONTEXT_PATH)
    checks, parsed, computed = validate_reply(
        reply, meta, results, grand_total, as_of, context
    )
    status = status_of(checks)
    md_path, json_path = save_response(
        reply, meta, args.engine, status, parsed, checks, computed, date_str
    )
    if status == "ACCEPTED" and isinstance(parsed, dict):
        try:
            record_accepted_response(
                CONTEXT_PATH, parsed, meta, args.engine, reply_hash(reply),
                computed["rule_answers"],
            )
        except (OSError, ValueError, PortfolioDataError) as exc:
            print(f"Cannot record accepted response continuity: {exc}", file=sys.stderr)
            return 2
    report = format_report(status, checks, computed, args.engine, date_str)
    print(report)
    print(f"Saved reply:  {md_path}")
    print(f"Saved checks: {json_path}")
    configured = os.environ.get("ETRADE_VAULT_BRIEFINGS_DIR")
    vault_dir = args.vault_dir or (Path(configured) if configured else None)
    if vault_dir is None:
        print("Vault note skipped: set ETRADE_VAULT_BRIEFINGS_DIR in .env")
    else:
        error = check_vault_dir(vault_dir)
        if error:
            print(f"Vault note skipped: {error}", file=sys.stderr)
        else:
            try:
                note = write_vault_note(
                    vault_dir, reply=reply, meta=meta, engine=args.engine, status=status,
                    report=report, date_str=date_str, response_md=md_path,
                )
                print(f"Vault note:   {note}")
            except OSError as exc:
                print(f"Vault note skipped: {exc}", file=sys.stderr)
    return 1 if checks.has_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
