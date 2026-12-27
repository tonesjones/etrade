"""Revenue and margin history from the SEC's free EDGAR data.

E*TRADE reports a P/E but no financial statements, so the watchlist section reads them here
for the names in a buy zone. The SEC asks automated clients to name a contact, so nothing is
fetched until the owner sets SEC_CONTACT_EMAIL in .env. A request sends that address and a
company number. A failure becomes a problem line and never stops the build.
"""

from __future__ import annotations

import json
import os
import re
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
# Proxy statements and offering documents repeat figures too, sometimes in thousands.
ANNUAL_FORMS = ("10-K", "20-F", "40-F")
QUARTER_FORMS = ("10-Q", "6-K")
# A foreign company files its annual report up to four months after its year ends.
MAX_YEAR_AGE_DAYS = 500

# Totals come first: contract revenue can leave out leases or interest.
REVENUE = (
    "RevenuesNetOfInterestExpense",
    "Revenues",
    "RegulatedAndUnregulatedOperatingRevenue",  # utilities
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenue",  # IFRS
)
# Contract revenue may be only a part of the total. It isn't used when the same filing shows
# that: a lender reports fees there, and some companies have a larger total under another tag.
CONTRACT_PREFIX = "RevenueFromContract"
LENDER = "NoninterestIncome"
OTHER_TOTAL = re.compile(r"^(?!Cost|IncreaseDecrease|BusinessAcquisition|.*Deferred).*Revenues?$")
GROSS = ("GrossProfit",)
OPERATING = ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities")
NET = ("NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent", "ProfitLoss")

Period = tuple[date, date]
Tags = dict[str, dict[str, dict[Period, float]]]  # tag, currency, period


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


def _latest_filing(facts: dict, forms: tuple[str, ...], days: tuple[int, int]) -> Tags:
    """Every figure of the wanted length in the newest filing that reports revenue.

    One filing states all its periods on the same basis. Figures from several filings can
    differ in scope, for example after a spin-off, and would look like growth or a decline.
    """
    filings: dict[str, Tags] = {}
    newest: dict[str, tuple[date, str]] = {}
    others = {name for name in facts if OTHER_TOTAL.match(name)}
    for name in {*REVENUE, *GROSS, *OPERATING, *NET, LENDER} | others:
        for currency, reported in facts.get(name, {}).get("units", {}).items():
            for fact in reported:
                if not (fact.get("form") or "").startswith(forms):
                    continue
                if not fact.get("start") or fact.get("val") is None:
                    continue
                start, end = date.fromisoformat(fact["start"]), date.fromisoformat(fact["end"])
                if not days[0] <= (end - start).days <= days[1]:
                    continue
                filing, value = fact.get("accn") or "", float(fact["val"])
                tags = filings.setdefault(filing, {})
                tags.setdefault(name, {}).setdefault(currency, {})[start, end] = value
                if name in REVENUE and value > 0:
                    rank = end, fact.get("filed") or ""
                    newest[filing] = max(newest.get(filing, rank), rank)
    return filings[max(newest, key=newest.get)] if newest else {}


def _is_partial(tags: Tags, currency: str, contract: dict[Period, float]) -> bool:
    """True when the filing shows that its contract revenue isn't the whole of its revenue."""
    latest = max(contract, key=lambda period: period[1])
    return LENDER in tags or any(
        by_currency.get(currency, {}).get(latest, 0) > contract[latest] * 1.001
        for name, by_currency in tags.items() if OTHER_TOTAL.match(name)
    )


def _results(tags: Tags) -> tuple[str, list[Results]]:
    """Currency and results by period, oldest first, from the figures of one filing."""
    options = []
    for name in REVENUE:
        for currency, periods in tags.get(name, {}).items():
            if positive := {period: value for period, value in periods.items() if value > 0}:
                if name.startswith(CONTRACT_PREFIX) and _is_partial(tags, currency, positive):
                    continue
                options.append((currency, positive))
    if not options:
        return "", []
    # The newest period wins, then the most periods: a USD translation often covers one year.
    currency, revenue = max(
        options, key=lambda option: (max(end for _start, end in option[1]), len(option[1]))
    )

    def margin(names, period: Period) -> float | None:
        for name in names:
            value = tags.get(name, {}).get(currency, {}).get(period)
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
    return currency, [by_end[end] for end in sorted(by_end)]


def _a_year_apart(earlier: Results, later: Results) -> bool:
    return YEAR_DAYS[0] <= (later.end - earlier.end).days <= YEAR_DAYS[1]


def parse_facts(payload: dict, today: date) -> Financials:
    """The latest annual report's years, and the latest quarter when it's newer.

    Raises LookupError when there is nothing current.
    """
    options = []
    for name in ("us-gaap", "ifrs-full"):
        facts = payload["facts"].get(name, {})
        currency, years = _results(_latest_filing(facts, ANNUAL_FORMS, YEAR_DAYS))
        if years:
            options.append((years[-1].end, facts, currency, years))
    if not options:
        raise LookupError("no annual revenue")
    last_end, facts, currency, years = max(options, key=lambda option: option[0])
    if (today - last_end).days > MAX_YEAR_AGE_DAYS:
        raise LookupError("no recent annual revenue")
    first = len(years) - 1
    while first > 0 and _a_year_apart(years[first - 1], years[first]):
        first -= 1  # stop at a gap, so an arrow always means one year

    quarter = year_ago = None
    quarter_currency, quarters = _results(_latest_filing(facts, QUARTER_FORMS, QUARTER_DAYS))
    if quarters and quarter_currency == currency and quarters[-1].end > last_end:
        quarter = quarters[-1]
        year_ago = next((q for q in quarters if _a_year_apart(q, quarter)), None)
    return Financials(currency, tuple(years[first:]), quarter, year_ago)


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
            if getattr(exc, "code", None) == 404:  # the SEC answered: it has no figures
                found[symbol] = None
                problems.append(f"{symbol}: no figures in the SEC's data")
                failures = 0
                continue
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
