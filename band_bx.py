"""Band + BX pullback check: a daily trend band graded against weekly momentum.

The band (21-day EMA) and BX (RSI against its own average) are stand-ins for the THT Smart
Money Band and BXTrender. While the market is open a name has two readings: one on
today's price, which is graded and shown, and one on completed closes, which alone sets the
saved colors and the breakdown statuses. This module only calculates and formats. It makes
no network call and places no order.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path

from alerts import Alert
from briefing_formatting import fmt_qty
from get_portfolio import atomic_write_text
from market_calendar import next_trading_day
from price_history import UNCLASSIFIED, Bar, History
from setup_lots import SetupLot

EMA_DAYS = 21
WIDTH_DAYS = 20
WIDTH_FACTOR = 1.25
TESTING_PCT = 1.0
RSI_BARS = 14
MIN_BARS = 2 * RSI_BARS  # 14 changes for the first RSI, then 14 RSI values to average
SWING_SIDE = 5  # a swing high tops the 5 bars on each side
GREEN, RED = "GREEN", "RED"
TOO_NEW = "too new to read"
NEAR_BOTTOM_PCT = 2.0
OK, HEALTHY_DIP, WATCH = "OK", "HEALTHY DIP", "WATCH"
WARNING, CONFIRMED, RECOVERY = "BREAKDOWN WARNING", "BREAKDOWN CONFIRMED", "RECOVERY"
AT_RISK = "breakdown at risk"  # intraday only, never saved
BREAKDOWNS = (WARNING, CONFIRMED)
ALERTING = (*BREAKDOWNS, RECOVERY)
TREND_RED = "Trend red (info only, not a sell signal)"
WEEKLY_BAND_RED = "weekly band red"
INFO_ONLY = "Info only, not a sell order."
MAX_PROBLEMS_SHOWN = 6
FOOTER = (
    "Band and BX are stand-in estimates (21 EMA band, RSI vs 14-SMA). "
    "Confirm on the THT chart before acting."
)


@dataclass(frozen=True)
class Band:
    middle: float
    top: float
    bottom: float
    state: str | None  # None until the first close outside the band
    since: date | None


@dataclass(frozen=True)
class Reading:
    symbol: str
    day: date
    close: float
    band: Band | None
    daily_bx: str | None
    weekly_bx: str | None
    weekly_partial: bool
    swing_high: Bar | None
    weekly_band: Band | None = None  # completed weekly closes only
    bars: tuple[Bar, ...] = ()
    live_at: datetime | None = None
    closed: Reading | None = None  # the completed-close reading behind an intraday one

    @property
    def provisional(self) -> bool:
        return self.closed is not None

    @property
    def settled(self) -> Reading:
        """The reading on completed closes."""
        return self.closed or self

    @property
    def too_new(self) -> bool:
        return any(r.band is None or r.weekly_bx is None for r in (self, self.settled))

    @property
    def weekly_band_red(self) -> bool:
        return self.weekly_band is not None and self.weekly_band.state == RED

    @property
    def pct_from_bottom(self) -> float:
        return (self.close / self.band.bottom - 1) * 100

    @property
    def pct_from_middle(self) -> float:
        return (self.close / self.band.middle - 1) * 100

    @property
    def testing(self) -> bool:
        return self.band is not None and abs(self.pct_from_middle) <= TESTING_PCT

    def states(self) -> dict[str, str | None]:
        return {
            "band": self.band.state if self.band else None,
            "daily BX": self.daily_bx,
            "weekly BX": self.weekly_bx,
        }


def read_band(bars: list[Bar]) -> Band | None:
    """Today's band, with its state carried forward from the first close outside it."""
    if len(bars) < MIN_BARS:
        return None
    closes = [bar.close for bar in bars]
    moves = [abs(b - a) for a, b in zip(closes, closes[1:], strict=False)]
    middle = sum(closes[:EMA_DAYS]) / EMA_DAYS
    top = bottom = middle
    state = since = None
    for i in range(EMA_DAYS, len(closes)):
        middle += (closes[i] - middle) * 2 / (EMA_DAYS + 1)
        width = WIDTH_FACTOR * sum(moves[i - WIDTH_DAYS:i]) / WIDTH_DAYS
        top, bottom = middle + width, middle - width
        crossed = GREEN if closes[i] > top else RED if closes[i] < bottom else state
        if crossed != state:
            state, since = crossed, bars[i].day
    return Band(middle, top, bottom, state, since)


def rsi_series(closes: list[float], n: int = RSI_BARS) -> list[float]:
    """Wilder's RSI for each close from the (n+1)th on."""
    changes = [b - a for a, b in zip(closes, closes[1:], strict=False)]
    if len(changes) < n:
        return []
    gain = sum(max(c, 0.0) for c in changes[:n]) / n
    loss = sum(max(-c, 0.0) for c in changes[:n]) / n

    def value() -> float:
        return 100 * gain / (gain + loss) if gain + loss else 50.0

    out = [value()]
    for change in changes[n:]:
        gain = (gain * (n - 1) + max(change, 0.0)) / n
        loss = (loss * (n - 1) + max(-change, 0.0)) / n
        out.append(value())
    return out


def read_bx(closes: list[float]) -> str | None:
    if len(closes) < MIN_BARS:
        return None
    values = rsi_series(closes)
    return GREEN if values[-1] > sum(values[-RSI_BARS:]) / RSI_BARS else RED


def weekly_bars(bars: list[Bar], today: date, live: bool = False) -> tuple[list[Bar], bool]:
    """One bar per week, dated its last session, and whether the last week is in progress."""
    weeks: dict[tuple[int, int], Bar] = {}
    for bar in bars:
        week = bar.day.isocalendar()[:2]
        high = max(bar.high, weeks[week].high) if week in weeks else bar.high
        weeks[week] = Bar(bar.day, high, bar.close)
    last = bars[-1].day
    week = last.isocalendar()[:2]
    partial = live or (
        week == today.isocalendar()[:2]
        and today.weekday() < 5
        and next_trading_day(last).isocalendar()[:2] == week
    )
    return list(weeks.values()), partial


def prior_swing_high(bars: list[Bar]) -> Bar | None:
    """The most recent bar whose high tops the bars on each side of it."""
    for i in range(len(bars) - SWING_SIDE - 1, SWING_SIDE - 1, -1):
        window = bars[i - SWING_SIDE:i + SWING_SIDE + 1]
        if bars[i].high == max(bar.high for bar in window):
            return bars[i]
    return None


def _read(symbol: str, bars: list[Bar], today: date, live: bool) -> Reading:
    weeks, partial = weekly_bars(bars, today, live)
    return Reading(
        symbol=symbol,
        day=bars[-1].day,
        close=bars[-1].close,
        band=read_band(bars),
        daily_bx=read_bx([bar.close for bar in bars]),
        weekly_bx=read_bx([bar.close for bar in weeks]),
        weekly_partial=partial,
        swing_high=prior_swing_high(bars),
        weekly_band=read_band(weeks[:-1] if partial else weeks),
        bars=tuple(bars),
    )


def read_symbol(symbol: str, history: History, today: date) -> Reading:
    closed = _read(symbol, history.bars, today, live=False)
    if history.live is None:
        return closed
    intraday = _read(symbol, [*history.bars, history.live], today, live=True)
    return replace(intraday, live_at=history.live_at, closed=closed)


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def grade(r: Reading) -> tuple[str, str]:
    """The grade and the next trigger."""
    if r.band is None:
        return "NO GRADE", "needs more daily history"
    band = r.band
    if band.state is None:
        return "NO GRADE", f"close > {_usd(band.top)} turns band green"
    if band.state == RED:
        return "NO SETUP", f"close > {_usd(band.top)} turns band green"
    if r.weekly_bx is None:
        return "NO GRADE", "needs more weekly history"
    if r.weekly_bx == RED:
        return "SKIP", "weekly BX turns green"
    note = f"; {WEEKLY_BAND_RED}" if r.weekly_band_red else ""
    if r.testing:
        return "SETUP", f"at the middle; close < {_usd(band.bottom)} turns band red{note}"
    if r.pct_from_middle > 0:
        return "WAIT", f"pullback to {_usd(band.middle)} middle (limit){note}"
    return "WAIT", f"below the middle; close back near {_usd(band.middle)}{note}"


def _calm_status(r: Reading) -> str:
    """The status of a name that isn't in a breakdown or a recovery."""
    green = r.band.state == GREEN
    if r.band.state == RED:
        return WATCH
    if abs(r.pct_from_bottom) <= NEAR_BOTTOM_PCT or (green and r.weekly_bx == RED):
        return WATCH
    if green and r.weekly_bx == GREEN and r.band.bottom < r.close <= r.band.middle:
        return HEALTHY_DIP
    return OK


def closed_status(r: Reading, prior: dict | None) -> tuple[str, date]:
    """The status on completed closes, and the date of the event behind it.

    ``prior`` is the saved status from the last run on earlier closes. A warning lasts until
    the daily band turns green, even if the weekly BX turns green first. A recovery lasts
    one close. While the weekly band is red, a daily green flip later than the weekly red
    one ends the confirmed breakdown, so the status can't alternate every week.
    """
    band, weekly = r.band, r.weekly_band
    broken = bool(prior) and prior["status"] in BREAKDOWNS
    if band.state == GREEN:
        if r.weekly_band_red and band.since <= weekly.since:
            return CONFIRMED, weekly.since
        if broken and band.since > date.fromisoformat(prior["since"]):
            return RECOVERY, band.since
    elif band.state == RED:
        if r.weekly_band_red:
            return CONFIRMED, weekly.since
        if broken or r.weekly_bx == RED:
            return WARNING, band.since
    return _calm_status(r), r.day


def shown_status(r: Reading, saved: str) -> str:
    """The one status to print. An intraday price never sets or clears a breakdown."""
    if not r.provisional or saved in BREAKDOWNS:
        return saved
    if r.band.state == RED and r.settled.band.state != RED:
        return AT_RISK
    return saved if saved == RECOVERY else _calm_status(r)


@dataclass(frozen=True)
class BandState:
    """What the JSON file holds between runs. All of it comes from completed closes.

    ``baseline`` is the set of states from the last run on earlier closes, so a rebuild on
    the same closes shows the same flips. ``status_baseline`` does the same for statuses,
    name by name, because one name's close can be posted before another's.
    """

    closes_through: str
    states: dict
    baseline: dict
    sectors: dict
    statuses: dict = field(default_factory=dict)
    status_baseline: dict = field(default_factory=dict)


EMPTY_STATE = BandState("", {}, {}, {})


def load_band_state(path: Path) -> BandState:
    """The saved state. A missing or broken file means there was no earlier run."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return BandState(
            str(data["closes_through"]), dict(data["states"]), dict(data["baseline"]),
            dict(data["sectors"]), dict(data.get("statuses", {})),
            dict(data.get("status_baseline", {})),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return EMPTY_STATE


def save_band_state(path: Path, state: BandState) -> None:
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, json.dumps(vars(state), indent=2, sort_keys=True))


def _status_entry(r: Reading, prior: dict | None, saved: dict | None, today: date) -> dict:
    """The status to save. ``first_shown`` is the day its alert was first in a packet."""
    status, since = closed_status(r, prior)
    if prior and status == prior["status"]:
        since = date.fromisoformat(prior["since"])
    elif prior and since <= date.fromisoformat(prior["through"]):
        since = r.day  # the event is older than the last run, so the change is newer than it
    entry = {"status": status, "since": since.isoformat(), "through": r.day.isoformat()}
    if saved and (saved["status"], saved["since"]) == (status, entry["since"]):
        shown = saved["first_shown"]
    elif prior is None and since < r.day:
        shown = entry["since"]  # it began before the first run: ongoing, not NEW
    else:
        shown = today.isoformat()
    return entry | {"first_shown": shown}


def next_state(
    saved: BandState, readings: list[Reading], sectors: dict,
    held: set[str] = frozenset(), today: date | None = None,
) -> BandState:
    if not readings:
        return saved
    readings = [r.settled for r in readings]
    through = max(r.day for r in readings).isoformat()
    same_closes = through == saved.closes_through
    baseline = saved.baseline if same_closes else saved.states
    # A name that failed to load today keeps its last known state.
    states = saved.states | {r.symbol: r.states() for r in readings}
    statuses = {s: entry for s, entry in saved.statuses.items() if s in held}
    before = {s: entry for s, entry in saved.status_baseline.items() if s in held}
    for r in readings:
        if r.symbol in held and not r.too_new:
            last = saved.statuses.get(r.symbol)
            if last and last["through"] < r.day.isoformat():
                before[r.symbol] = last
            statuses[r.symbol] = _status_entry(
                r, before.get(r.symbol), last, today or r.day
            )
    return BandState(through, states, baseline, sectors, statuses, before)


def _changes(symbol: str, before: dict, now: dict) -> list[tuple[str, str, str, str]]:
    return [
        (symbol, signal, before[signal], color)
        for signal, color in now.items()
        if color and before.get(signal) and before[signal] != color
    ]


def find_flips(readings: list[Reading], baseline: dict) -> list[tuple[str, str, str, str]]:
    """(symbol, signal, old, new) for each completed-close color change since the baseline."""
    return [
        flip for r in readings
        for flip in _changes(r.symbol, baseline.get(r.symbol) or {}, r.settled.states())
    ]


def provisional_flips(readings: list[Reading]) -> list[tuple[str, str, str, str]]:
    """Color changes that today's intraday price makes against the last completed close."""
    return [
        flip for r in readings for flip in _changes(r.symbol, r.settled.states(), r.states())
    ]


def _alerting(readings: list[Reading], state: BandState, today: date):
    """(completed-close reading, status entry, is new today) for breakdowns and recoveries."""
    for r in sorted((r.settled for r in readings), key=lambda r: r.symbol):
        entry = state.statuses.get(r.symbol)
        if entry and entry["status"] in ALERTING and not r.too_new:
            yield r, entry, entry["first_shown"] >= today.isoformat()


def status_alerts(readings: list[Reading], state: BandState, today: date) -> list[Alert]:
    """One NEW info-only alert for each holding that is new in a breakdown or a recovery."""
    found = []
    for r, entry, new in _alerting(readings, state, today):
        if not new:
            continue
        status, bottom = entry["status"], _usd(r.band.bottom)
        side = "below" if r.close < r.band.bottom else "above"
        text = f"{status.lower()}, closed {_usd(r.close)} {side} band bottom {bottom}, "
        if status == WARNING:
            text += f"weekly BX {r.weekly_bx.lower()}."
        elif status == CONFIRMED:
            warning = "Falling knife: don't add." if r.band.state == RED else "Don't add."
            text += f"{WEEKLY_BAND_RED}. {warning}"
        else:
            text += f"daily band green since {r.band.since.isoformat()}."
        found.append(
            Alert(f"band_status:{r.symbol}", "band_status", r.symbol, f"{text} {INFO_ONLY}")
        )
    return found


def ongoing_statuses(readings: list[Reading], state: BandState, today: date) -> list[str]:
    """One info-only line per status for the holdings that were already in it."""
    names = defaultdict(list)
    for r, entry, new in _alerting(readings, state, today):
        if not new:
            names[entry["status"]].append(f"{r.symbol} (since {entry['since']})")
    labels = {
        CONFIRMED: "breakdown confirmed, don't add",
        WARNING: "breakdown warning",
        RECOVERY: "recovery",
    }
    return [
        f"- ongoing · {label}: {', '.join(names[status])}. {INFO_ONLY}"
        for status, label in labels.items() if status in names
    ]


def format_status_changes(readings: list[Reading], state: BandState, today: date) -> str:
    """The info-only section: a NEW line per changed holding, then the grouped ongoing ones."""
    new = [f"- **NEW · {a.symbol}:** {a.text}" for a in status_alerts(readings, state, today)]
    return "\n".join(new + ongoing_statuses(readings, state, today))


def _basis(r: Reading) -> str:
    if r.provisional:
        return f"{r.day.isoformat()} intraday, as of {r.live_at:%H:%M} ET"
    return f"{r.day.isoformat()} close"


def _table(readings: list[Reading], sectors: dict, flips, today: date) -> list[str]:
    band_flips = {symbol for symbol, signal, _old, _new in flips if signal == "band"}
    unsettled = {s for s, signal, _old, _new in provisional_flips(readings) if signal == "band"}
    groups = defaultdict(list)
    for r in readings:
        groups[sectors.get(r.symbol, UNCLASSIFIED)].append(r)
    lines = [
        "| Ticker | Price | Last bar | Band | Middle / top / bottom | From middle | Daily BX "
        "| Weekly BX | Grade | Next trigger |",
        "|---|---:|---|---|---|---:|---|---|---|---|",
    ]
    for sector in sorted(groups, key=lambda name: (name == UNCLASSIFIED, name)):
        lines.append(f"| **{sector}** | | | | | | | | | |")
        for r in groups[sector]:
            state = r.band.state or "not set"
            if r.testing:
                state += ", testing"
            if r.symbol in unsettled:
                state += ", flipped today (provisional)"
            elif r.symbol in band_flips:
                when = "today" if r.band.since == today else r.band.since.isoformat()
                state += f", flipped {when}"
            levels = " / ".join(map(_usd, (r.band.middle, r.band.top, r.band.bottom)))
            weekly = r.weekly_bx + (" (partial)" if r.weekly_partial else "")
            result, trigger = grade(r)
            lines.append(
                f"| {r.symbol} | {_usd(r.close)} | {_basis(r)} | {state} | {levels} | "
                f"{r.pct_from_middle:+.1f}% | {r.daily_bx} | {weekly} | {result} | {trigger} |"
            )
    return lines


def _statuses(readings: list[Reading], state: BandState, tagged: set[str]) -> list[str]:
    rows = []
    for r in readings:
        entry = state.statuses.get(r.symbol)
        if not entry:
            continue
        trend = []
        if r.band.state == RED and r.symbol not in tagged:
            trend.append(TREND_RED)
            if r.settled.band.state != RED:
                trend.append("provisional")
        if r.weekly_band_red:
            trend.append(WEEKLY_BAND_RED)
        high = r.swing_high
        prior = f"{_usd(high.high)} ({high.day.isoformat()})" if high else "—"
        rows.append(
            f"| {r.symbol} | {shown_status(r, entry['status'])} | {_usd(r.band.bottom)} | "
            f"{r.pct_from_bottom:+.1f}% | {prior} | {', '.join(trend) or '—'} |"
        )
    if not rows:
        return []
    return [
        "**Dip or breakdown, every holding.** Information only, never a sell signal. Only "
        "completed closes set BREAKDOWN WARNING, BREAKDOWN CONFIRMED or RECOVERY.",
        "",
        "| Holding | Status | Band bottom (breakdown line) | From the line | Prior high | Trend |",
        "|---|---|---:|---:|---:|---|",
        *rows,
    ]


def exit_status(lot: SetupLot, r: Reading) -> str:
    found = []
    # The buy day's high may predate the buy, so that day counts only at its last price.
    touched = next((b.day for b in r.bars if b.day > lot.bought and b.high >= lot.target), None)
    if touched is None and r.day >= lot.bought and r.close >= lot.target:
        touched = r.day
    if touched:
        found.append(f"Target met (touched {touched.isoformat()})")
    closed = r.settled
    if closed.band.state == RED and closed.day >= lot.bought:
        found.append(f"Stop met (band red at the {closed.day.isoformat()} close)")
    elif r.provisional and r.band.state == RED:
        found.append("Stop at risk (band red intraday)")
    return ", ".join(found) or "—"


def _exits(readings: list[Reading], lots: list[SetupLot]) -> list[str]:
    by_symbol = {r.symbol: r for r in readings}
    rows = []
    for lot in sorted(lots, key=lambda lot: (lot.ticker, lot.bought)):
        if r := by_symbol.get(lot.ticker):
            rows.append(
                f"| {lot.ticker} | {lot.account} | {lot.bought.isoformat()} | "
                f"{fmt_qty(lot.shares)} | {_usd(lot.entry)} | {_usd(lot.target)} | "
                f"{_usd(r.band.bottom)} | {exit_status(lot, r)} | {lot.note or '—'} |"
            )
    if not rows:
        return []
    return [
        "**Exit levels for tagged setup lots.** A red BX after entry is never an exit. "
        "Target: the price touched the prior high. Stop: a completed daily close with the "
        "band red. The levels ignore tax.",
        "",
        "| Ticker | Account | Bought | Shares | Entry | Target | Stop: close below | Status "
        "| Note |",
        "|---|---|---|---:|---:|---:|---:|---|---|",
        *rows,
    ]


def _capped(items) -> str:
    shown = list(items[:MAX_PROBLEMS_SHOWN])
    if len(items) > MAX_PROBLEMS_SHOWN:
        shown.append(f"{len(items) - MAX_PROBLEMS_SHOWN} more")
    return "; ".join(shown)


def format_band_bx(
    readings: list[Reading], problems, state: BandState, today: date, last_session: date,
    last_close: date, lots: list[SetupLot] = (), lot_problems=(),
) -> str:
    """Section body, or an empty string when there is nothing to report."""
    if not readings and not problems and not lot_problems:
        return ""
    lines = []
    every = sorted(readings, key=lambda r: r.symbol)
    readings = [r for r in every if not r.too_new]
    if stale := [f"{r.symbol} ({r.day.isoformat()})" for r in every if r.day < last_session]:
        lines += [
            f"**Warning: the last bar is older than the last trading day "
            f"({last_session.isoformat()}):** {', '.join(stale)}.",
            "",
        ]
    # Today's provisional bar hides a missing close from the check above.
    missing = [
        f"{r.symbol} (closes through {r.settled.day.isoformat()})"
        for r in every
        if r.settled.day < last_close and (r.provisional or last_close < last_session)
    ]
    if missing:
        lines += [
            f"**Warning: the last completed close ({last_close.isoformat()}) is missing, so "
            f"statuses and flips may be behind:** {', '.join(missing)}.",
            "",
        ]
    if readings:
        flips = find_flips(readings, state.baseline)
        states = [r.states() for r in readings]
        live = sum(r.provisional for r in readings)
        basis = f"Completed closes through {max(r.settled.day for r in readings).isoformat()}."
        if live:
            basis += f" {live} graded on today's intraday price, so those colors are provisional."
        lines += [
            f"Band green {sum(s['band'] == GREEN for s in states)} / testing "
            f"{sum(r.testing for r in readings)} (either color) / red "
            f"{sum(s['band'] == RED for s in states)}, and weekly BX green "
            f"{sum(s['weekly BX'] == GREEN for s in states)}, out of {len(readings)}. {basis}",
            "",
            *_table(readings, state.sectors, flips, today),
            "",
        ]
        if statuses := _statuses(readings, state, {lot.ticker for lot in lots}):
            lines += [*statuses, ""]
        if exits := _exits(readings, lots):
            lines += [*exits, ""]
        lines += ["**Flips since last run**", ""]
        rows = [f"- {symbol}: {signal} {old} to {new}" for symbol, signal, old, new in flips]
        rows += [
            f"- {symbol}: {signal} {old} to {new} (provisional)"
            for symbol, signal, old, new in provisional_flips(readings)
        ]
        if not state.baseline:
            rows.insert(0, "- No earlier run to compare with.")
        lines += [*(rows or ["- None."]), ""]
    if too_new := [r for r in every if r.too_new]:
        lines += [*(f"- {r.symbol}: {TOO_NEW} (last bar: {_basis(r)})" for r in too_new), ""]
    if problems:
        lines += [f"No price history: {_capped(problems)}.", ""]
    if lot_problems:
        lines += [f"Setup lots: {_capped(lot_problems)}.", ""]
    lines.append(f"_{FOOTER}_")
    return "\n".join(lines)
