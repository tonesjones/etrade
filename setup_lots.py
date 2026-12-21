"""Lots the owner bought on a Band + BX setup, from the private ``setup_lots.json``.

Only these lots get exit rows. The file is a JSON list and Git ignores it;
``setup_lots.example.json`` shows the format.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class SetupLot:
    ticker: str
    account: str
    bought: date
    shares: float
    entry: float
    target: float
    note: str = ""


def _text(item: dict, key: str) -> str:
    value = item.get(key)
    if value is None or not str(value).strip():
        raise ValueError(f"{key} is missing")
    return " ".join(str(value).replace("|", "/").split())


def _positive(item: dict, key: str) -> float:
    try:
        value = float(item.get(key))
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{key} must be a positive number")
    return value


def _parse(item) -> SetupLot:
    if not isinstance(item, dict):
        raise ValueError("not an object")
    try:
        bought = date.fromisoformat(_text(item, "buy_date"))
    except ValueError:
        raise ValueError("buy_date must be YYYY-MM-DD") from None
    return SetupLot(
        ticker=_text(item, "ticker").upper(),
        account=_text(item, "account"),
        bought=bought,
        shares=_positive(item, "shares"),
        entry=_positive(item, "entry_price"),
        target=_positive(item, "target"),
        note=_text(item, "note") if item.get("note") else "",
    )


def load_setup_lots(path: Path) -> tuple[list[SetupLot], list[str]]:
    """Tagged lots, plus a line for each entry that can't be used. No file means no lots."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError):
        return [], [f"{path.name} isn't readable JSON, so no lot is tagged"]
    if not isinstance(data, list):
        return [], [f"{path.name} must be a JSON list, so no lot is tagged"]
    lots, problems = [], []
    for number, item in enumerate(data, 1):
        try:
            lots.append(_parse(item))
        except ValueError as exc:
            problems.append(f"{path.name} entry {number} skipped: {exc}")
    return lots, problems
