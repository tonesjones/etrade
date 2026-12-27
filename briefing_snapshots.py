"""Daily snapshots and deltas for the briefing.

Two independent records are kept per ET calendar day under ``briefings/``:

* ``weights_*.json`` — portfolio weights, prices and sleeves, used for the
  price-move and drawdown alerts.
* ``observations_*.json`` — per-account quantities and lot identity, used for
  the position-change alerts.

Directories are passed in by the caller so this module has no hidden paths.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from get_portfolio import account_tail, atomic_write_text, is_cash_symbol
from portfolio_policy import active_policy


def _position_key(row: dict) -> tuple[str, str]:
    return str(row.get("account_ref") or ""), str(row.get("symbol") or "")


def _lot_identity(row: dict) -> list[tuple]:
    return [
        (
            lot.get("acquired"),
            round(float(lot.get("quantity") or 0.0), 8),
            round(float(lot.get("total_cost") or 0.0), 2),
        )
        for lot in row.get("lots") or []
    ]


def _positions_by_key(snap: dict) -> dict[tuple[str, str], dict]:
    """One row per account and symbol. Rows for the same pair are added together."""
    merged: dict[tuple[str, str], dict] = {}
    for row in snap.get("positions") or []:
        key = _position_key(row)
        if key not in merged:
            merged[key] = row
            continue
        first = merged[key]
        merged[key] = first | {
            "quantity": (first.get("quantity") or 0.0) + (row.get("quantity") or 0.0),
            "lots": sorted(
                [*(first.get("lots") or []), *(row.get("lots") or [])], key=_lot_order
            ),
        }
    return merged


def _lot_order(lot: dict) -> tuple:
    return lot.get("acquired") or "", lot.get("quantity") or 0.0, lot.get("total_cost") or 0.0


def _sized_snapshot_symbols(today: dict, prior: dict, rows_key: str) -> set[str]:
    symbols = set()
    for snap in (prior, today):
        values: dict[str, float] = {}
        for row in snap.get(rows_key) or []:
            symbol = row.get("symbol") or ""
            values[symbol] = values.get(symbol, 0.0) + (row.get("market_value") or 0.0)
        symbols.update(
            symbol for symbol, value in values.items()
            if symbol and not is_cash_symbol(symbol)
            and value >= active_policy().analyze_market_value_floor
        )
    return symbols


def _changed_observation_symbols(today: dict, prior: dict | None) -> set[str]:
    if not prior:
        return set()
    previous = _positions_by_key(prior)
    current = _positions_by_key(today)
    changed = set()
    for key in set(previous) | set(current):
        old = previous.get(key)
        new = current.get(key)
        row = new or old or {}
        symbol = row.get("symbol") or ""
        if not symbol or is_cash_symbol(symbol):
            continue
        if old is None or new is None:
            changed.add(symbol)
            continue
        old_qty = float(old.get("quantity") or 0.0)
        new_qty = float(new.get("quantity") or 0.0)
        tolerance = max(1e-6, abs(old_qty) * 1e-8)
        if abs(new_qty - old_qty) > tolerance or _lot_identity(old) != _lot_identity(new):
            changed.add(symbol)
    return changed & _sized_snapshot_symbols(today, prior, "positions")


def snapshot_dict(holdings, metrics: dict, as_of: datetime) -> dict:
    return {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "date": as_of.strftime("%Y-%m-%d"),
        "grand_total": metrics["grand_total"],
        "cluster_w": metrics["cluster_w"],
        "broad_w": metrics["broad_w"],
        "cash_w": metrics["cash_w"],
        "top5_w": metrics["top5_w"],
        "breaches": metrics.get("breaches") or [],
        "holdings": [
            {
                "symbol": h["symbol"],
                "weight": h["weight"],
                "market_value": h["market_value"],
                "price": h["price"],
            }
            for h in holdings
            if h.get("symbol")
        ],
    }


def save_weights_snapshot(snap: dict, as_of: datetime, briefings_dir: Path) -> Path:
    briefings_dir.mkdir(exist_ok=True)
    dated = briefings_dir / f"weights_{as_of.strftime('%Y-%m-%d')}.json"
    latest = briefings_dir / "weights_latest.json"
    text = json.dumps(snap, indent=2)
    atomic_write_text(dated, text)
    atomic_write_text(latest, text)
    return dated


def _account_ref(result: dict) -> str:
    """Stable non-secret account reference for local snapshot comparisons."""
    if result.get("account_ref"):
        return str(result["account_ref"])
    key = str(result.get("account_id_key") or result.get("label") or "unknown")
    return sha256(key.encode("utf-8")).hexdigest()[:12]


def _snapshot_date(value) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if value:
        return str(value)
    return None


def observation_snapshot_dict(results, as_of: datetime) -> dict:
    """Build per-account position state for the next run's position-change check."""
    positions = []
    for result in results or []:
        if result.get("error"):
            continue
        account_ref = _account_ref(result)
        account = account_tail(result.get("label") or "") or "account"
        tax_bucket = result.get("tax_bucket") or "taxable"
        for holding in result.get("holdings") or []:
            symbol = holding.get("symbol") or ""
            if not symbol:
                continue
            lots = []
            for lot in holding.get("lots") or []:
                lots.append(
                    {
                        "quantity": lot.get("qty") or 0.0,
                        "acquired": _snapshot_date(lot.get("acquired")),
                        "term_code": lot.get("term_code"),
                        "total_cost": lot.get("total_cost") or 0.0,
                    }
                )
            lots.sort(key=_lot_order)
            positions.append(
                {
                    "account_ref": account_ref,
                    "account": account,
                    "tax_bucket": tax_bucket,
                    "position_id": str(holding.get("position_id") or ""),
                    "symbol": symbol,
                    "quantity": holding.get("quantity") or 0.0,
                    "price": holding.get("price") or 0.0,
                    "market_value": holding.get("market_value") or 0.0,
                    "total_cost": holding.get("total_cost"),
                    "total_gain": holding.get("total_gain"),
                    "lots": lots,
                }
            )
    positions.sort(key=lambda row: (row["account_ref"], row["symbol"]))
    return {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "date": as_of.strftime("%Y-%m-%d"),
        "positions": positions,
    }


def save_observation_snapshot(snap: dict, as_of: datetime, briefings_dir: Path) -> Path:
    briefings_dir.mkdir(exist_ok=True)
    dated = briefings_dir / f"observations_{as_of.strftime('%Y-%m-%d')}.json"
    latest = briefings_dir / "observations_latest.json"
    text = json.dumps(snap, indent=2)
    atomic_write_text(dated, text)
    atomic_write_text(latest, text)
    return dated


_FILE_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _earlier_dated(paths, as_of: datetime) -> list[Path]:
    """Dated files strictly before as_of's date, newest first.

    A back-dated rebuild must never compare against a newer snapshot.
    """
    today = as_of.strftime("%Y-%m-%d")
    dated = []
    for path in paths:
        match = _FILE_DATE_RE.search(path.name)
        if match and match.group(1) < today:
            dated.append((match.group(1), path))
    return [path for _date, path in sorted(dated, reverse=True)]


def load_prior_observation(
    as_of: datetime, briefings_dir: Path
) -> tuple[dict | None, str]:
    for path in _earlier_dated(briefings_dir.glob("observations_20*.json"), as_of):
        try:
            return json.loads(path.read_text(encoding="utf-8")), path.name
        except (OSError, json.JSONDecodeError):
            continue
    return None, ""


def observed_changes(today: dict, prior: dict | None) -> list[dict]:
    """Position changes between two observation snapshots, without inferring intent.

    Each row has ``account``, ``symbol``, ``change`` and ``detail``. A change is
    never proof of a trade: transfers, splits and other corporate actions also
    change positions. Positions under the market-value floor on both days are skipped.
    """
    if not prior:
        return []
    sized = _changed_observation_symbols(today, prior)
    previous = _positions_by_key(prior)
    current = _positions_by_key(today)
    events = []
    for key in sorted(set(previous) | set(current)):
        old = previous.get(key)
        new = current.get(key)
        row = new or old or {}
        symbol = row.get("symbol") or ""
        if not symbol or is_cash_symbol(symbol) or symbol not in sized:
            continue
        account = row.get("account") or "account"
        old_qty = float((old or {}).get("quantity") or 0.0)
        new_qty = float((new or {}).get("quantity") or 0.0)
        tolerance = max(1e-6, abs(old_qty) * 1e-8)
        if old is None:
            change, detail = "POSITION_APPEARED", f"new position, qty {new_qty:,.4g}"
        elif new is None:
            change, detail = "POSITION_DISAPPEARED", f"position gone, prior qty {old_qty:,.4g}"
        elif new_qty > old_qty + tolerance:
            change, detail = "QUANTITY_INCREASE", f"qty {old_qty:,.4g} to {new_qty:,.4g}"
        elif new_qty < old_qty - tolerance:
            change, detail = "QUANTITY_DECREASE", f"qty {old_qty:,.4g} to {new_qty:,.4g}"
        elif _lot_identity(old) != _lot_identity(new):
            change, detail = "LOT_IDENTITY_CHANGE", "lots changed, same total quantity"
        else:
            continue
        events.append(
            {"account": account, "symbol": symbol, "change": change, "detail": detail}
        )
    return events


_HOLDING_LINE_RE = re.compile(
    r"^- ([A-Z][A-Z0-9.]*)(?: \([^)]+\))? ([\d.]+)%\s+"
    r"\(\$?([0-9,.]+(?:M)?) @ \$([\d.]+)"
)


def _parse_money_token(s: str) -> float:
    s = s.replace(",", "")
    if s.endswith("M"):
        return float(s[:-1]) * 1_000_000
    return float(s)


def parse_snapshot_from_prompt(text: str) -> dict | None:
    holdings = []
    in_holdings = False
    for line in text.splitlines():
        if line.startswith("**Consolidated holdings"):
            in_holdings = True
            continue
        if in_holdings:
            if line.startswith("**") or line.startswith("# "):
                break
            m = _HOLDING_LINE_RE.match(line)
            if m:
                holdings.append(
                    {
                        "symbol": m.group(1),
                        "weight": float(m.group(2)),
                        "market_value": _parse_money_token(m.group(3)),
                        "price": float(m.group(4)),
                    }
                )
    if not holdings:
        return None

    def _pct(patterns) -> float | None:
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                return float(m.group(1))
        return None

    cluster_w = _pct(
        [
            r"Direct AI/semi[^\n]*?\*\*([\d.]+)%\*\*",
            r"pure AI/semi cluster[^\n]*?([\d.]+)%",
        ]
    )
    broad_w = _pct([r"Broad AI-cycle liquid[^\n]*?\*\*([\d.]+)%\*\*"])
    cash_w = _pct(
        [
            r"Cash \+ cash equivalents:[^\n]*?\(([\d.]+)%\)",
            r"Cash \+ cash equivalents[^\n]*?\(([\d.]+)%\)",
            r"Cash \(SGOV\):[^\n]*?\(([\d.]+)%\)",
            r"Cash \(SGOV\)[^\n]*?~([\d.]+)%",
        ]
    )
    top5_w = _pct([r"Top-5[^\n]*?([\d.]+)%"])
    return {
        "as_of": "prior briefing",
        "date": "",
        "cluster_w": cluster_w,
        "broad_w": broad_w,
        "cash_w": cash_w,
        "top5_w": top5_w,
        "holdings": holdings,
        "breaches": [
            h["symbol"]
            for h in holdings
            if h["weight"] > active_policy().single_name_cap_pct and not is_cash_symbol(h["symbol"])
        ],
    }


def load_prior_snapshot(
    as_of: datetime, briefings_dir: Path, prompts_dir: Path
) -> tuple[dict | None, str]:
    for path in _earlier_dated(briefings_dir.glob("weights_20*.json"), as_of):
        try:
            return json.loads(path.read_text(encoding="utf-8")), path.name
        except (OSError, json.JSONDecodeError):
            continue

    for path in _earlier_dated(prompts_dir.glob("daily_briefing_prompt_20*.md"), as_of):
        try:
            parsed = parse_snapshot_from_prompt(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if parsed:
            parsed["date"] = path.stem.replace("daily_briefing_prompt_", "")
            parsed["as_of"] = parsed["date"]
            return parsed, path.name
    return None, ""
