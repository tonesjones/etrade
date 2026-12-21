"""Band + BX pullback check: a daily trend band graded against weekly momentum.

The band (21-day EMA) and BX (RSI against its own average) are stand-ins for the THT Smart
Money Band and BXTrender. This module only calculates and formats. It makes no network
call and places no order.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from get_portfolio import atomic_write_text
from price_history import UNCLASSIFIED, Bar

EMA_DAYS = 21
WIDTH_DAYS = 20
WIDTH_FACTOR = 1.25
TESTING_PCT = 1.0
RSI_BARS = 14
MIN_BARS = 2 * RSI_BARS  # 14 changes for the first RSI, then 14 RSI values to average
SWING_SIDE = 5  # a swing high tops the 5 bars on each side
GREEN, RED = "GREEN", "RED"
TOO_NEW = "too new to read"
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


def weekly_closes(bars: list[Bar], today: date) -> tuple[list[float], bool]:
    """The last close of each week, and whether the last week is still in progress."""
    weeks = {bar.day.isocalendar()[:2]: bar.close for bar in bars}
    last = bars[-1].day
    partial = (
        last.isocalendar()[:2] == today.isocalendar()[:2]
        and last.weekday() < 4
        and today.weekday() < 5
    )
    return list(weeks.values()), partial


def prior_swing_high(bars: list[Bar]) -> Bar | None:
    """The most recent bar whose high tops the bars on each side of it."""
    for i in range(len(bars) - SWING_SIDE - 1, SWING_SIDE - 1, -1):
        window = bars[i - SWING_SIDE:i + SWING_SIDE + 1]
        if bars[i].high == max(bar.high for bar in window):
            return bars[i]
    return None


def read_symbol(symbol: str, bars: list[Bar], today: date) -> Reading:
    weekly, partial = weekly_closes(bars, today)
    return Reading(
        symbol=symbol,
        day=bars[-1].day,
        close=bars[-1].close,
        band=read_band(bars),
        daily_bx=read_bx([bar.close for bar in bars]),
        weekly_bx=read_bx(weekly),
        weekly_partial=partial,
        swing_high=prior_swing_high(bars),
    )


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
    if r.testing:
        return "SETUP", f"at the middle; close < {_usd(band.bottom)} turns band red"
    if r.pct_from_middle > 0:
        return "WAIT", f"pullback to {_usd(band.middle)} middle (limit)"
    return "WAIT", f"below the middle; close back near {_usd(band.middle)}"


@dataclass(frozen=True)
class BandState:
    """What the JSON file holds between runs.

    ``baseline`` is the set of states from the last run on earlier closes, so a rebuild on
    the same closes shows the same flips.
    """

    closes_through: str
    states: dict
    baseline: dict
    sectors: dict


EMPTY_STATE = BandState("", {}, {}, {})


def load_band_state(path: Path) -> BandState:
    """The saved state. A missing or broken file means there was no earlier run."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return BandState(
            str(data["closes_through"]), dict(data["states"]), dict(data["baseline"]),
            dict(data["sectors"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return EMPTY_STATE


def save_band_state(path: Path, state: BandState) -> None:
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, json.dumps(vars(state), indent=2, sort_keys=True))


def next_state(saved: BandState, readings: list[Reading], sectors: dict) -> BandState:
    if not readings:
        return saved
    through = max(r.day for r in readings).isoformat()
    baseline = saved.baseline if through == saved.closes_through else saved.states
    # A name that failed to load today keeps its last known state.
    states = saved.states | {r.symbol: r.states() for r in readings}
    return BandState(through, states, baseline, sectors)


def find_flips(readings: list[Reading], baseline: dict) -> list[tuple[str, str, str, str]]:
    """(symbol, signal, old, new) for each signal that changed color since the baseline."""
    flips = []
    for r in readings:
        before = baseline.get(r.symbol) or {}
        for signal, now in r.states().items():
            old = before.get(signal)
            if old and now and old != now:
                flips.append((r.symbol, signal, old, now))
    return flips


def _table(readings: list[Reading], sectors: dict, flips, today: date) -> list[str]:
    band_flips = {symbol for symbol, signal, _old, _new in flips if signal == "band"}
    groups = defaultdict(list)
    for r in readings:
        groups[sectors.get(r.symbol, UNCLASSIFIED)].append(r)
    lines = [
        "| Ticker | Close | Band | Middle / top / bottom | From middle | Daily BX | Weekly BX "
        "| Grade | Next trigger |",
        "|---|---:|---|---|---:|---|---|---|---|",
    ]
    for sector in sorted(groups, key=lambda name: (name == UNCLASSIFIED, name)):
        lines.append(f"| **{sector}** | | | | | | | | |")
        for r in groups[sector]:
            state, levels, distance = TOO_NEW, "—", "—"
            if r.band:
                state = r.band.state or "not set"
                if r.testing:
                    state += ", testing"
                if r.symbol in band_flips:
                    when = "today" if r.band.since == today else r.band.since.isoformat()
                    state += f", flipped {when}"
                levels = " / ".join(map(_usd, (r.band.middle, r.band.top, r.band.bottom)))
                distance = f"{r.pct_from_middle:+.1f}%"
            weekly = r.weekly_bx or TOO_NEW
            if r.weekly_bx and r.weekly_partial:
                weekly += " (partial)"
            result, trigger = grade(r)
            lines.append(
                f"| {r.symbol} | {_usd(r.close)} | {state} | {levels} | {distance} | "
                f"{r.daily_bx or TOO_NEW} | {weekly} | {result} | {trigger} |"
            )
    return lines


def _exits(readings: list[Reading], held: set[str]) -> list[str]:
    rows = []
    for r in readings:
        if r.symbol not in held:
            continue
        target = stop = "—"
        status = []
        if r.swing_high:
            target = f"{_usd(r.swing_high.high)} ({r.swing_high.day.isoformat()})"
            if r.close >= r.swing_high.high:
                status.append("target met")
        if r.band:
            stop = _usd(r.band.bottom)
            if r.band.state == RED:
                status.append("stop met: band is red")
        rows.append(f"| {r.symbol} | {target} | {stop} | {', '.join(status) or '—'} |")
    if not rows:
        return []
    return [
        "**Exit levels for holdings.** A red BX isn't a sell signal. Target: a close at or "
        "above the prior swing high. Stop: a daily close with the band red. The levels "
        "ignore tax.",
        "",
        "| Holding | Target | Stop: close below | Status |",
        "|---|---:|---:|---|",
        *rows,
    ]


def format_band_bx(
    readings: list[Reading], problems, held: set[str], sectors: dict, baseline: dict,
    today: date,
) -> str:
    """Section body, or an empty string when there is no history and no problem."""
    if not readings and not problems:
        return ""
    lines = []
    if readings:
        readings = sorted(readings, key=lambda r: r.symbol)
        flips = find_flips(readings, baseline)
        states = [r.states() for r in readings]
        lines += [
            f"Band green {sum(s['band'] == GREEN for s in states)} / testing "
            f"{sum(r.testing for r in readings)} (either color) / red "
            f"{sum(s['band'] == RED for s in states)}, and weekly BX green "
            f"{sum(s['weekly BX'] == GREEN for s in states)}, out of {len(readings)}. "
            f"Closes through {max(r.day for r in readings).isoformat()}.",
            "",
            *_table(readings, sectors, flips, today),
            "",
        ]
        if exits := _exits(readings, held):
            lines += [*exits, ""]
        lines.append("**Flips since last run**")
        lines.append("")
        if flips:
            lines += [f"- {symbol}: {signal} {old} to {new}" for symbol, signal, old, new in flips]
        else:
            lines.append("- None." if baseline else "- No earlier run to compare with.")
        lines.append("")
    if problems:
        shown = list(problems[:MAX_PROBLEMS_SHOWN])
        if len(problems) > MAX_PROBLEMS_SHOWN:
            shown.append(f"{len(problems) - MAX_PROBLEMS_SHOWN} more")
        lines += [f"No price history: {'; '.join(shown)}.", ""]
    lines.append(f"_{FOOTER}_")
    return "\n".join(lines)
