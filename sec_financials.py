"""Revenue and margin history from the SEC's free EDGAR data.

E*TRADE reports a P/E but no financial statements, so the watchlist section reads them here
for the names in a buy zone. The SEC asks automated clients to name a contact, so nothing is
fetched until the owner sets SEC_CONTACT_EMAIL in .env. A request sends that address and a
company number. A failure becomes a problem line and never stops the build.
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date

from price_history import FETCH_ERRORS, MAX_FAILURES_IN_A_ROW, yahoo_ticker

EMAIL_KEY = "SEC_CONTACT_EMAIL"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
TIMEOUT_SECONDS = 20  # one company's facts can run to several megabytes

YEAR_DAYS = (350, 380)  # covers 52- and 53-week fiscal years
QUARTER_DAYS = (80, 100)
YEARS_SHOWN = 5
# These can carry a trailing 12 months, which isn't a fiscal year.
INTERIM_FORMS = ("10-Q", "6-K", "8-K")
# A foreign company files its annual report up to four months after its year ends.
MAX_YEAR_AGE_DAYS = 500

# The total comes first: contract revenue can leave out leases or interest.
REVENUE = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenue",  # IFRS
)
GROSS = ("GrossProfit",)
OPERATING = ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities")
NET = ("NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent", "ProfitLoss")

Period = tuple[date, date]


@dataclass(frozen=True)
class Results:
    """One fiscal period. A margin is a percent of revenue, or None when not reported."""

    end: date
    revenue: float
    gross_margin: float | None
    operating_margin: float | None
    net_margin: float | None


@dataclass(frozen=True)
class Financials:
    currency: str
    years: tuple[Results, ...]  # oldest first
    quarter: Results | None = None  # only when newer than the last fiscal year
    year_ago: Results | None = None


def contact_email() -> str:
    return (os.getenv(EMAIL_KEY) or "").strip()


def _get_json(url: str, email: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": f"etrade-briefing {email}"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_ciks(payload: dict) -> dict[str, int]:
    """SEC company number per ticker. The SEC writes BRK.B as BRK-B, as Yahoo does."""
    return {str(row["ticker"]).upper(): int(row["cik_str"]) for row in payload.values()}


def _periods(tag: dict, currency: str, days: tuple[int, int]) -> dict[Period, float]:
    """Values by period length. The latest filing wins, so a restated figure replaces the old."""
    found: dict[Period, tuple[str, float]] = {}
    for fact in tag.get("units", {}).get(currency, []):
        if not fact.get("start") or fact.get("val") is None:
            continue
        if days == YEAR_DAYS and (fact.get("form") or "").startswith(INTERIM_FORMS):
            continue
        period = date.fromisoformat(fact["start"]), date.fromisoformat(fact["end"])
        if not days[0] <= (period[1] - period[0]).days <= days[1]:
            continue
        filed = fact.get("filed") or ""
        if period not in found or filed >= found[period][0]:
            found[period] = filed, float(fact["val"])
    return {period: value for period, (_filed, value) in found.items()}


def _revenue_options(
    facts: dict, currency: str, days: tuple[int, int]
) -> list[dict[Period, float]]:
    """Positive revenue by period, for each tag that has any."""
    options = []
    for name in REVENUE:
        periods = _periods(facts.get(name, {}), currency, days)
        if positive := {period: value for period, value in periods.items() if value > 0}:
            options.append(positive)
    return options


def _revenue(facts: dict, currency: str, days: tuple[int, int]) -> dict[Period, float]:
    """The first listed tag that reaches the newest period, with its gaps filled where safe.

    Companies change tags, which leaves gaps. Two tags can also measure revenue differently,
    and a seam between them would look like growth or a decline. So another tag fills a gap
    only when the two agree on every period they share, and share at least one.
    """
    options = _revenue_options(facts, currency, days)
    if not options:
        return {}
    chosen = max(options, key=lambda option: max(end for _start, end in option))
    filled = dict(chosen)
    for option in options:
        shared = filled.keys() & option.keys()
        if shared and all(math.isclose(filled[p], option[p], rel_tol=0.001) for p in shared):
            filled = option | filled
    return filled


def _currency(facts: dict) -> str | None:
    """The currency of the newest annual revenue, and of the most years when several tie.

    A filer can change its currency, or add a USD translation of its latest year.
    """
    ranks: dict[str, tuple[date, int]] = {}
    for unit in {unit: None for name in REVENUE for unit in facts.get(name, {}).get("units", {})}:
        options = _revenue_options(facts, unit, YEAR_DAYS)
        ends = {end for option in options for _start, end in option}
        if ends:
            ranks[unit] = max(ends), len(ends)
    return max(ranks, key=ranks.get, default=None)


def _unbroken(years: list[Results]) -> list[Results]:
    """The latest years with no gap between them, so an arrow always means one year."""
    start = len(years) - 1
    while start > 0 and (
        YEAR_DAYS[0] <= (years[start].end - years[start - 1].end).days <= YEAR_DAYS[1]
    ):
        start -= 1
    return years[start:]


def _results(facts: dict, currency: str, days: tuple[int, int]) -> list[Results]:
    revenue = _revenue(facts, currency, days)

    def margin(names, period: Period) -> float | None:
        for name in names:
            value = _periods(facts.get(name, {}), currency, days).get(period)
            if value is not None:
                return value / revenue[period] * 100
        return None

    by_end = {
        period[1]: Results(
            period[1], revenue[period],
            margin(GROSS, period), margin(OPERATING, period), margin(NET, period),
        )
        for period in sorted(revenue)
    }
    return [by_end[end] for end in sorted(by_end)]


def parse_facts(payload: dict, today: date) -> Financials:
    """Annual history and the latest quarter. Raises LookupError when there is nothing current."""
    taxonomies = payload["facts"]
    options = []
    for name in ("us-gaap", "ifrs-full"):
        facts = taxonomies.get(name, {})
        currency = _currency(facts)
        if currency and (years := _results(facts, currency, YEAR_DAYS)):
            options.append((years[-1].end, facts, currency, years))
    if not options:
        raise LookupError("no annual revenue")
    last_end, facts, currency, years = max(options, key=lambda option: option[0])
    if (today - last_end).days > MAX_YEAR_AGE_DAYS:
        raise LookupError("no recent annual revenue")

    quarters = _results(facts, currency, QUARTER_DAYS)
    quarter = quarters[-1] if quarters and quarters[-1].end > last_end else None
    year_ago = quarter and next(
        (q for q in quarters
         if YEAR_DAYS[0] <= (quarter.end - q.end).days <= YEAR_DAYS[1]), None
    )
    return Financials(currency, tuple(_unbroken(years)[-YEARS_SHOWN:]), quarter, year_ago)


def fetch_financials(
    symbols, today: date
) -> tuple[dict[str, Financials | None], list[str]]:
    """Financials per symbol, plus a line for each problem. Never raises.

    None means the SEC has no usable history for the name, so another try won't help. A name
    whose request failed is left out.

    Returns nothing, and makes no request, until the owner sets a contact address.
    """
    email = contact_email()
    wanted = sorted(set(symbols))
    if not email or not wanted:
        return {}, []
    try:
        ciks = parse_ciks(_get_json(TICKERS_URL, email))
    except (*FETCH_ERRORS, AttributeError) as exc:
        return {}, [f"company list: {_why(exc)}"]
    found: dict[str, Financials | None] = {}
    problems: list[str] = []
    failures = 0
    for index, symbol in enumerate(wanted):
        cik = ciks.get(yahoo_ticker(symbol))
        if cik is None:
            found[symbol] = None
            problems.append(f"{symbol}: not in the SEC company list")
            continue
        try:
            payload = _get_json(FACTS_URL.format(cik=cik), email)
        except FETCH_ERRORS as exc:
            problems.append(f"{symbol}: {_why(exc)}")
            failures += 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                if skipped := len(wanted) - index - 1:
                    problems.append(f"{skipped} more names not tried")
                break
            continue
        failures = 0
        try:
            found[symbol] = parse_facts(payload, today)
        except (LookupError, ValueError, TypeError, AttributeError):
            found[symbol] = None
            problems.append(f"{symbol}: no usable annual revenue")
    return found, problems


def _why(exc: Exception) -> str:
    """Exception type and HTTP status only, so the contact address can't reach the packet."""
    status = f" {exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
    return type(exc).__name__ + status


def _amount(value: float) -> str:
    for size, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if value >= size:
            return f"{value / size:.1f}{suffix}"
    return f"{value:,.0f}"


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{round(value) + 0.0:.0f}%"  # no "-0%"


def format_financials(financials: Financials) -> list[str]:
    """Indented lines that sit under a watchlist name."""
    years = financials.years
    parts = [f"revenue {' → '.join(_amount(year.revenue) for year in years)}"]
    for label, name in (("gross", "gross_margin"), ("operating", "operating_margin"),
                        ("net", "net_margin")):
        values = [getattr(year, name) for year in years]
        if any(value is not None for value in values):
            parts.append(f"{label} margin {' → '.join(map(_percent, values))}")
    span = f"{years[-1].end:%Y-%m}"
    if len(years) > 1:
        span = f"{years[0].end:%Y-%m} to {span}"
    lines = [f"  - Fiscal years ended {span} ({financials.currency}): {'; '.join(parts)}."]
    quarter, year_ago = financials.quarter, financials.year_ago
    if quarter and year_ago:
        change = round((quarter.revenue / year_ago.revenue - 1) * 100) + 0.0  # no "-0%"
        line = (
            f"  - Quarter ended {quarter.end.isoformat()}: revenue {_amount(quarter.revenue)}, "
            f"{change:+.0f}% on the year-ago quarter"
        )
        if quarter.operating_margin is not None:
            line += (
                f"; operating margin {_percent(quarter.operating_margin)} "
                f"(was {_percent(year_ago.operating_margin)})"
            )
        lines.append(line + ".")
    return lines
