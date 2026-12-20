"""Load and validate the user-editable portfolio decision policy."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_POLICY_PATH = PROJECT_ROOT / "portfolio_policy.json"


@dataclass(frozen=True)
class TrimRules:
    """Owner-set hard limits and review thresholds for the briefing."""

    single_name_hard_cap_pct: float
    stretch_rsi: float
    stretch_above_sma50_pct: float
    stretch_above_sma200_pct: float
    short_term_tax_rate: float
    long_term_tax_rate: float


def _positive(raw: dict, key: str, kind=float, upper: float | None = None):
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"trim_rules.{key} must be a number")
    if kind is int and value != int(value):
        raise ValueError(f"trim_rules.{key} must be a whole number")
    if value <= 0 or (upper is not None and value > upper):
        limit = f" and at most {upper:g}" if upper is not None else ""
        raise ValueError(f"trim_rules.{key} must be above 0{limit}")
    return kind(value)


def load_trim_rules(raw: dict | None) -> TrimRules | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("trim_rules must be an object")
    stretch = raw.get("stretch")
    if not isinstance(stretch, dict):
        raise ValueError("trim_rules.stretch must be an object")
    tax = raw.get("tax_rates")
    if not isinstance(tax, dict):
        raise ValueError("trim_rules.tax_rates must be an object")
    return TrimRules(
        single_name_hard_cap_pct=_positive(raw, "single_name_hard_cap_pct", upper=100),
        stretch_rsi=_positive(stretch, "rsi", upper=100),
        stretch_above_sma50_pct=_positive(stretch, "above_sma50_pct"),
        stretch_above_sma200_pct=_positive(stretch, "above_sma200_pct"),
        short_term_tax_rate=_positive(tax, "short_term", upper=1),
        long_term_tax_rate=_positive(tax, "long_term", upper=1),
    )


@dataclass(frozen=True)
class BuyZone:
    """When a watchlist name counts as being in a value buy zone."""

    min_drop_from_high_pct: float = 25.0
    require_below_sma200: bool = True
    rsi_oversold: float = 35.0


def load_buy_zone(raw) -> BuyZone:
    if raw is None:
        return BuyZone()
    if not isinstance(raw, dict):
        raise ValueError("buy_zone must be an object")
    defaults = BuyZone()
    values = {}
    for key in ("min_drop_from_high_pct", "rsi_oversold"):
        value = raw.get(key, getattr(defaults, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not 0 < value <= 100:
            raise ValueError(f"buy_zone.{key} must be a number above 0 and at most 100")
        values[key] = float(value)
    below = raw.get("require_below_sma200", defaults.require_below_sma200)
    if not isinstance(below, bool):
        raise ValueError("buy_zone.require_below_sma200 must be true or false")
    return BuyZone(values["min_drop_from_high_pct"], below, values["rsi_oversold"])


@dataclass(frozen=True)
class PortfolioPolicy:
    schema_version: int
    single_name_cap_pct: float
    cluster_do_not_increase_pct: float
    cluster_soft_cap_pct: float
    analyze_market_value_floor: float
    harvest_loss_dollars: float
    risk_off_glide_pct: float
    st_gain_flag_dollars: float
    lt_gain_flag_dollars: float
    cash_symbols: frozenset[str]
    sleeves: dict[str, tuple[str, ...]]
    aliases: dict[str, str]
    lt_soon_days: int = 14
    big_move_pct: float = 7.0
    drawdown_steps_pct: tuple[float, ...] = (10.0, 20.0, 30.0)
    trim_rules: TrimRules | None = None
    buy_zone: BuyZone = field(default_factory=BuyZone)
    share_classes: dict[str, str] = field(default_factory=dict)

    def issuer_of(self, symbol: str) -> str:
        """The main ticker of the company behind a share class; other symbols map to themselves."""
        return self.share_classes.get(symbol, symbol)


def combine_share_classes(holdings: list[dict]) -> list[dict]:
    """One row per company for the single-name limits, with the tickers held in ``symbols``.

    Only symbol, symbols, market_value and weight are meaningful on a combined row.
    """
    policy = active_policy()
    groups: dict[str, list[dict]] = {}
    for holding in holdings:
        groups.setdefault(policy.issuer_of(holding["symbol"]), []).append(holding)
    return [
        {
            "symbol": issuer if len(rows) > 1 else rows[0]["symbol"],
            "symbols": tuple(h["symbol"] for h in rows),
            "market_value": sum(h["market_value"] for h in rows),
            "weight": sum(h.get("weight") or 0.0 for h in rows),
        }
        for issuer, rows in groups.items()
    ]


def load_policy(path: Path = DEFAULT_POLICY_PATH) -> PortfolioPolicy:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise ValueError(f"Unsupported policy schema in {path}")
    lt_soon_days = raw.get("lt_soon_days", 14)
    if type(lt_soon_days) is not int or lt_soon_days < 1:
        raise ValueError("lt_soon_days must be an integer >= 1")
    big_move_pct = raw.get("big_move_pct", 7.0)
    if isinstance(big_move_pct, bool) or not isinstance(big_move_pct, (int, float)) \
            or big_move_pct <= 0:
        raise ValueError("big_move_pct must be a number above 0")
    steps = raw.get("drawdown_steps_pct", [10, 20, 30])
    if (
        not isinstance(steps, list)
        or not steps
        or any(isinstance(x, bool) or not isinstance(x, (int, float)) or x <= 0 for x in steps)
    ):
        raise ValueError("drawdown_steps_pct must be a non-empty list of numbers above 0")
    required_sleeves = {
        "direct_ai_semi", "broad_ai_cycle", "crypto", "payments", "broad_index"
    }
    sleeves = raw.get("sleeves") or {}
    missing = required_sleeves - set(sleeves)
    if missing:
        raise ValueError(f"Missing policy sleeves: {', '.join(sorted(missing))}")
    return PortfolioPolicy(
        schema_version=raw["schema_version"],
        single_name_cap_pct=float(raw["single_name_cap_pct"]),
        cluster_do_not_increase_pct=float(raw["cluster_do_not_increase_pct"]),
        cluster_soft_cap_pct=float(raw["cluster_soft_cap_pct"]),
        analyze_market_value_floor=float(raw["analyze_market_value_floor"]),
        harvest_loss_dollars=float(raw["harvest_loss_dollars"]),
        risk_off_glide_pct=float(raw["risk_off_glide_pct"]),
        st_gain_flag_dollars=float(raw.get("st_gain_flag_dollars", 500.0)),
        lt_gain_flag_dollars=float(raw.get("lt_gain_flag_dollars", 2000.0)),
        cash_symbols=frozenset(str(s).upper() for s in raw["cash_symbols"]),
        sleeves={k: tuple(str(s).upper() for s in v) for k, v in sleeves.items()},
        aliases={str(k).upper(): str(v) for k, v in (raw.get("aliases") or {}).items()},
        lt_soon_days=lt_soon_days,
        big_move_pct=float(big_move_pct),
        drawdown_steps_pct=tuple(sorted(float(x) for x in steps)),
        trim_rules=load_trim_rules(raw.get("trim_rules")),
        buy_zone=load_buy_zone(raw.get("buy_zone")),
        share_classes={
            str(k).upper(): str(v).upper() for k, v in (raw.get("share_classes") or {}).items()
        },
    )


_active: PortfolioPolicy | None = None


def active_policy() -> PortfolioPolicy:
    """Return the policy in effect, loading portfolio_policy.json on first use."""
    global _active
    if _active is None:
        _active = load_policy()
    return _active


def set_active_policy(policy: PortfolioPolicy) -> PortfolioPolicy:
    """Replace the policy in effect (CLI --policy, tests). Returns the previous one."""
    global _active
    previous = active_policy()
    _active = policy
    return previous


def __getattr__(name: str):
    # Backwards-compatible `from portfolio_policy import POLICY`, resolved lazily
    # so importing this module never reads the JSON file by itself.
    if name == "POLICY":
        return active_policy()
    raise AttributeError(name)
