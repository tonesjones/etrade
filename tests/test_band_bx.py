"""Band + BX on small fixed price series, with no network access."""

import json
import unittest
import urllib.error
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

import band_bx as bx
import build_briefing_prompt as briefing
import market_calendar as cal
import price_history as ph
from setup_lots import SetupLot, load_setup_lots
from tests.test_packet import AS_OF, PacketTestCase, quote, synthetic_results

ET = ZoneInfo("America/New_York")
START = date(2026, 1, 5)  # a Monday


def bars(closes, start=START):
    """One bar per weekday, with the high 1 above the close."""
    out, day = [], start
    for close in closes:
        while day.weekday() > 4:
            day += timedelta(days=1)
        out.append(ph.Bar(day, close + 1.0, float(close)))
        day += timedelta(days=1)
    return out


def reading(close=100.0, state=bx.GREEN, weekly=bx.GREEN, **changes):
    band = bx.Band(100.0, 105.0, 95.0, state, START)
    values = {
        "symbol": "AAA", "day": START, "close": close, "band": band, "daily_bx": bx.RED,
        "weekly_bx": weekly, "weekly_partial": False,
        "swing_high": ph.Bar(START, 120.0, 119.0),
    }
    return bx.Reading(**(values | changes))


# Small alternating moves keep the band open and every close inside it.
QUIET = [100.0, 100.5] * 15


class BandTests(unittest.TestCase):
    def test_no_state_until_a_close_leaves_the_band(self):
        self.assertIsNone(bx.read_band(bars(QUIET)).state)

    def test_state_flips_outside_the_band_and_holds_inside_it(self):
        up = QUIET + [110.0]
        band = bx.read_band(bars(up))
        self.assertEqual((band.state, band.since), (bx.GREEN, bars(up)[-1].day))

        inside = up + [101.0]
        band = bx.read_band(bars(inside))
        self.assertTrue(band.bottom < 101.0 < band.middle)
        self.assertEqual((band.state, band.since), (bx.GREEN, bars(up)[-1].day))

        down = inside + [80.0]
        band = bx.read_band(bars(down))
        self.assertLess(80.0, band.bottom)
        self.assertEqual((band.state, band.since), (bx.RED, bars(down)[-1].day))

        back_inside = down + [98.0]
        band = bx.read_band(bars(back_inside))
        self.assertTrue(band.bottom < 98.0 < band.top)
        self.assertEqual(band.state, bx.RED)

    def test_levels_match_a_hand_calculation(self):
        # 27 closes of 100, then 122: EMA 100 + 22 * 2/22 = 102; width 1.25 * 22/20 = 1.375.
        band = bx.read_band(bars([100.0] * 27 + [122.0]))
        self.assertAlmostEqual(band.middle, 102.0)
        self.assertAlmostEqual(band.top, 103.375)
        self.assertAlmostEqual(band.bottom, 100.625)


class BxTests(unittest.TestCase):
    def test_rsi_matches_a_hand_calculation(self):
        # Seven gains of 2 and seven losses of 1: RSI = 100 * 14 / 21.
        closes = [100.0]
        for _ in range(7):
            closes += [closes[-1] + 2, closes[-1] + 1]
        self.assertAlmostEqual(bx.rsi_series(closes)[0], 100 * 14 / 21)

    def test_color_follows_rsi_against_its_average(self):
        self.assertEqual(bx.read_bx(QUIET + [110.0]), bx.GREEN)
        self.assertEqual(bx.read_bx(QUIET + [90.0]), bx.RED)

    def test_27_bars_is_too_new_and_28_is_enough(self):
        self.assertIsNone(bx.read_bx(QUIET[:27]))
        self.assertIsNotNone(bx.read_bx(QUIET[:28]))
        self.assertIsNone(bx.read_band(bars(QUIET[:27])))

    def test_weekly_uses_the_last_close_and_flags_a_week_in_progress(self):
        series = bars([1, 2, 3, 4, 5, 6, 7])  # Monday to the next Tuesday
        tuesday = series[-1].day
        weeks, partial = bx.weekly_bars(series, tuesday)
        self.assertEqual(([bar.close for bar in weeks], partial), ([5.0, 7.0], True))
        self.assertEqual(weeks[0], ph.Bar(series[4].day, 6.0, 5.0))
        self.assertEqual(bx.weekly_bars(series[:5], tuesday), (weeks[:1], False))
        # Friday's intraday bar is still partial.
        self.assertTrue(bx.weekly_bars(series[:5], series[4].day, live=True)[1])
        thursday = series[3].day
        self.assertTrue(bx.weekly_bars(series[:4], thursday)[1])
        self.assertFalse(bx.weekly_bars(series[:4], thursday + timedelta(days=4))[1])
        # Christmas 2026 is a Friday, so Thursday's close ends that week.
        christmas_eve = date(2026, 12, 24)
        self.assertFalse(bx.weekly_bars(bars([1], christmas_eve), christmas_eve)[1])

    def test_swing_high_needs_five_bars_on_each_side(self):
        series = bars([1, 2, 3, 4, 5, 9, 5, 4, 3, 2, 1])
        self.assertEqual(bx.prior_swing_high(series), series[5])
        self.assertIsNone(bx.prior_swing_high(series[:-1]))


class GradeTests(unittest.TestCase):
    def test_each_grade(self):
        for expected, trigger, r in (
            ("SETUP", "close < $95.00 turns band red", reading(100.9)),
            ("WAIT", "pullback to $100.00 middle", reading(103.0)),
            ("WAIT", "close back near $100.00", reading(97.0)),
            ("SKIP", "weekly BX turns green", reading(weekly=bx.RED)),
            ("SKIP", "weekly BX turns green", reading(103.0, weekly=bx.RED)),
            ("NO SETUP", "close > $105.00 turns band green", reading(state=bx.RED)),
            ("NO SETUP", "band green", reading(state=bx.RED, weekly=None)),
            ("NO GRADE", "weekly history", reading(weekly=None)),
            ("NO GRADE", "daily history", reading(band=None, weekly=None)),
        ):
            with self.subTest(expected=expected, close=r.close):
                result, text = bx.grade(r)
                self.assertEqual(result, expected)
                self.assertIn(trigger, text)


    def test_a_red_weekly_band_is_noted_without_changing_the_grade(self):
        weekly = bx.Band(110.0, 120.0, 100.0, bx.RED, START)
        for expected, close in (("SETUP", 100.0), ("WAIT", 103.0), ("WAIT", 97.0)):
            with self.subTest(close=close):
                result, text = bx.grade(reading(close, weekly_band=weekly))
                self.assertEqual(result, expected)
                self.assertTrue(text.endswith("; weekly band red"), text)
                self.assertNotIn("weekly band", bx.grade(reading(close))[1])


class StateTests(unittest.TestCase):
    def test_flips_compare_with_the_last_run_on_earlier_closes(self):
        first = bx.next_state(bx.EMPTY_STATE, [reading()], {"AAA": "Energy"})
        self.assertEqual(bx.find_flips([reading()], first.baseline), [])
        red = reading(state=bx.RED, day=START + timedelta(days=1))
        flip = [("AAA", "band", bx.GREEN, bx.RED)]
        second = bx.next_state(first, [red], {})
        self.assertEqual(bx.find_flips([red], second.baseline), flip)
        rebuilt = bx.next_state(second, [red], {})  # same closes: same flips
        self.assertEqual(bx.find_flips([red], rebuilt.baseline), flip)
        self.assertEqual(bx.next_state(second, [], {}), second)

    def test_a_missing_name_keeps_its_state_and_too_new_is_not_a_flip(self):
        first = bx.next_state(bx.EMPTY_STATE, [reading(), reading(symbol="BBB")], {})
        later = reading(day=START + timedelta(days=1), weekly=None)
        second = bx.next_state(first, [later], {})
        self.assertIn("BBB", second.states)
        self.assertEqual(bx.find_flips([later], second.baseline), [])

    def test_round_trip_and_broken_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(bx.load_band_state(path), bx.EMPTY_STATE)
            state = bx.next_state(bx.EMPTY_STATE, [reading()], {"AAA": "Energy"})
            bx.save_band_state(path, state)
            self.assertEqual(bx.load_band_state(path), state)
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(bx.load_band_state(path), bx.EMPTY_STATE)


def holding_state(rows, saved=bx.EMPTY_STATE, today=START, sectors=None):
    return bx.next_state(saved, rows, sectors or {}, {r.symbol for r in rows}, today)


def section(rows, state=None, today=START, lots=(), last_session=None, problems=(),
            last_close=None):
    state = state or holding_state(rows, today=today)
    return bx.format_band_bx(rows, problems, state, today, last_session or today,
                             last_close or last_session or today, list(lots))


class FormatTests(unittest.TestCase):
    def test_section(self):
        rows = [
            reading(100.5),
            reading(80.0, symbol="BBB", state=bx.RED, weekly=bx.RED, weekly_partial=True),
            reading(symbol="WLA"),
        ]
        baseline = {"AAA": {"band": bx.RED, "daily BX": bx.RED, "weekly BX": bx.GREEN}}
        saved = bx.BandState("2026-01-02", baseline, {}, {})
        state = bx.next_state(saved, rows, {"AAA": "Energy"}, {"AAA", "BBB"}, START)
        text = section(rows, state, problems=["DDD: HTTPError 404"])
        self.assertIn("Band green 2 / testing 2 (either color) / red 1, and weekly BX green 2, "
                      "out of 3. Completed closes through 2026-01-05.", text)
        self.assertIn("| AAA | $100.50 | 2026-01-05 close | GREEN, testing, flipped today | "
                      "$100.00 / $105.00 / $95.00 | +0.5% | RED | GREEN | SETUP |", text)
        self.assertIn("| RED (partial) | NO SETUP |", text)
        self.assertLess(text.index("**Energy**"), text.index("**Unclassified**"))
        statuses = text.split("**Dip or breakdown")[1]
        self.assertIn("| AAA | OK | $95.00 | +5.8% | $120.00 (2026-01-05) | — |", statuses)
        self.assertNotIn("| WLA |", statuses)  # not held
        self.assertIn("**Flips since last run**\n\n- AAA: band RED to GREEN", text)
        self.assertIn("No price history: DDD: HTTPError 404.", text)
        self.assertTrue(text.endswith(f"_{bx.FOOTER}_"))
        self.assertEqual(section([], bx.EMPTY_STATE), "")
        # Before the next close, the newest flip belongs to the last session.
        text = section(rows, state, START + timedelta(days=1), last_session=START)
        self.assertIn("GREEN, testing, flipped 2026-01-05", text)

    def test_a_bar_older_than_the_last_trading_day_is_a_warning(self):
        text = section([reading()], last_session=START + timedelta(days=1))
        self.assertIn("last trading day (2026-01-06):** AAA (2026-01-05).", text)
        self.assertNotIn("Warning", section([reading()]))

    def test_a_live_bar_does_not_hide_a_missing_close(self):
        # Wednesday intraday. AAA's closes stop at Monday; BBB has Tuesday's.
        tuesday, wednesday = START + timedelta(days=1), START + timedelta(days=2)
        rows = [replace(reading(symbol=symbol), day=wednesday, live_at=at(wednesday, 12),
                        closed=replace(reading(symbol=symbol), day=day))
                for symbol, day in (("AAA", START), ("BBB", tuesday))]
        state = holding_state(rows)
        text = section(rows, state, wednesday, last_session=wednesday, last_close=tuesday)
        self.assertEqual(text.splitlines()[0],
                         "**Warning: the last completed close (2026-01-06) is missing, so statuses "
                         "and flips may be behind:** AAA (closes through 2026-01-05).")
        self.assertEqual(text.count("Warning"), 1)
        self.assertNotIn("Warning", section(rows[1:], state, wednesday, last_session=wednesday,
                                            last_close=tuesday))
        # After Wednesday's close, a price that stands in for it is reported too.
        text = section(rows[1:], state, wednesday, last_session=wednesday)
        self.assertIn("(2026-01-07) is missing", text)
        self.assertIn("BBB (closes through 2026-01-06)", text)
        self.assertEqual(text.count("Warning"), 1)
        # With no price for Wednesday either, only the older-bar warning shows.
        text = section([reading(symbol="BBB", day=tuesday)], last_session=wednesday)
        self.assertIn("older than the last trading day (2026-01-07)", text)
        self.assertEqual(text.count("Warning"), 1)

    def test_a_too_new_name_gets_only_its_own_line(self):
        for name, new in (
            ("band", reading(symbol="NEW", band=None, daily_bx=None, weekly=None)),
            ("weekly BX", reading(80.0, symbol="NEW", state=bx.RED, weekly=None)),
        ):
            with self.subTest(name):
                rows = [reading(), new]
                state = holding_state(rows)
                text = section(rows, state, lots=[tagged(ticker="NEW", target=50.0)])
                self.assertEqual(
                    [line for line in text.splitlines() if "NEW" in line],
                    ["- NEW: too new to read (last bar: 2026-01-05 close)"])
                self.assertNotIn("NEW", state.statuses)
                self.assertEqual(bx.status_alerts(rows, state, START), [])


def tagged(**changes):
    values = {"ticker": "AAA", "account": "1111", "bought": START, "shares": 10.0,
              "entry": 100.0, "target": 120.0}
    return SetupLot(**(values | changes))


def intraday(close, state, before=None, **changes):
    """Today's price on top of yesterday's completed reading."""
    today = START + timedelta(days=1)
    return replace(
        reading(close, state, day=today, **changes), closed=before or reading(),
        live_at=datetime(2026, 1, 6, 11, 32, tzinfo=ET),
    )


class ExitTests(unittest.TestCase):
    def test_an_untagged_red_band_is_information_only(self):
        text = section([reading(90.0, bx.RED)])
        self.assertIn("| Trend red (info only, not a sell signal) |", text)
        self.assertNotIn("Exit levels", text)
        self.assertNotIn("Target met", section([reading(130.0)]))

    def test_a_tagged_lot_with_a_red_close_met_its_stop(self):
        text = section([reading(90.0, bx.RED)], lots=[tagged(note="pullback")])
        self.assertIn("| AAA | 1111 | 2026-01-05 | 10 | $100.00 | $120.00 | $95.00 | "
                      "Stop met (band red at the 2026-01-05 close) | pullback |", text)
        self.assertNotIn("Trend red", text)

    def test_a_tagged_lot_red_only_intraday_is_at_risk(self):
        status = bx.exit_status(tagged(), intraday(90.0, bx.RED))
        self.assertEqual(status, "Stop at risk (band red intraday)")
        # The last completed close was already red, so the stop stays met.
        both = intraday(90.0, bx.RED, before=reading(90.0, bx.RED))
        self.assertIn("Stop met", bx.exit_status(tagged(), both))
        # A red close from before the buy can't stop out the lot.
        bought_today = tagged(bought=START + timedelta(days=1))
        self.assertIn("Stop at risk", bx.exit_status(bought_today, both))

    def test_target_is_a_touch_after_the_buy(self):
        series = tuple(bars([100, 125, 110]))  # the high is 1 above the close
        r = reading(110.0, bars=series, day=series[-1].day)
        self.assertEqual(bx.exit_status(tagged(target=126.0), r),
                         "Target met (touched 2026-01-06)")
        self.assertEqual(bx.exit_status(tagged(target=126.5), r), "—")
        self.assertEqual(bx.exit_status(tagged(target=126.0, bought=series[1].day), r), "—")

    def test_a_red_bx_is_never_an_exit(self):
        self.assertEqual(bx.exit_status(tagged(), reading(weekly=bx.RED, daily_bx=bx.RED)), "—")


class SetupLotFileTests(unittest.TestCase):
    def load(self, text):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "setup_lots.json"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            return load_setup_lots(path)

    def test_missing_and_empty_files_tag_nothing(self):
        self.assertEqual(self.load(None), ([], []))
        self.assertEqual(self.load("[]"), ([], []))

    def test_the_example_loads_and_bad_entries_are_named(self):
        example = json.loads(
            (Path(bx.__file__).parent / "setup_lots.example.json").read_text(encoding="utf-8"))
        bad_date, no_target = example[0] | {"buy_date": "1/5/26"}, dict(example[0])
        del no_target["target"]
        lots, problems = self.load(json.dumps([*example, bad_date, no_target, 7]))
        self.assertEqual([lot.ticker for lot in lots], ["EXMPL"])
        self.assertEqual(problems, [
            "setup_lots.json entry 2 skipped: buy_date must be YYYY-MM-DD",
            "setup_lots.json entry 3 skipped: target must be a positive number",
            "setup_lots.json entry 4 skipped: not an object"])
        self.assertIn("isn't readable JSON", self.load("[{")[1][0])
        self.assertIn("must be a JSON list", self.load("{}")[1][0])


# 40 quiet weeks from January 2025, a rise that turns the band green, then a hold near it.
LONG_START = date(2025, 1, 6)
RISING = [100.0, 100.5] * 100 + [108.0, 108.5, 108.0, 108.5, 108.0]
MONDAY = bars(RISING, LONG_START)[-1].day + timedelta(days=3)


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


class StatusTests(unittest.TestCase):
    ONGOING = (f"- ongoing · breakdown warning: AAA (since {MONDAY}). "
               "Info only, not a sell order.")

    def run_day(self, closes, saved=bx.EMPTY_STATE, live=None):
        """Read AAA on completed ``closes``, plus an optional price for the next session."""
        series = bars(closes, LONG_START)
        history, today = ph.History(series), series[-1].day
        if live is not None:
            bar = bars([*closes, live], LONG_START)[-1]
            today = bar.day
            history = ph.History(series, bar, at(today, 11, 32))
        r = bx.read_symbol("AAA", history, today)
        state = holding_state([r], saved, today)
        lines = [("NEW", alert.text) for alert in bx.status_alerts([r], state, today)]
        lines += [("ongoing", line) for line in bx.ongoing_statuses([r], state, today)]
        return r, state, lines

    def status(self, r, state):
        return bx.shown_status(r, state.statuses["AAA"]["status"])

    def test_healthy_dip_watch_and_ok(self):
        weekly_red = {"weekly": bx.RED}
        for expected, r in (
            (bx.HEALTHY_DIP, reading(98.0)), (bx.HEALTHY_DIP, reading(100.0)),
            (bx.OK, reading(103.0)), (bx.WATCH, reading(103.0, **weekly_red)),
            (bx.WATCH, reading(96.5)),  # within 2% of the band bottom
            (bx.WATCH, reading(103.0, bx.RED)),  # a red daily band is never OK
            (bx.WATCH, reading(90.0, bx.RED)),
            (bx.OK, reading(103.0, None)),
        ):
            with self.subTest(expected=expected, close=r.close):
                state = holding_state([r])
                self.assertEqual(self.status(r, state), expected)
                self.assertEqual(bx.status_alerts([r], state, START), [])

    def test_a_close_below_the_band_with_a_red_weekly_bx_is_a_warning(self):
        _r, calm, lines = self.run_day(RISING)
        self.assertEqual(lines, [])
        r, state, lines = self.run_day([*RISING, 95.0], calm)
        self.assertEqual((r.day, r.band.state, r.weekly_bx), (MONDAY, bx.RED, bx.RED))
        self.assertEqual(self.status(r, state), bx.WARNING)
        self.assertEqual(lines, [("NEW", (
            f"breakdown warning, closed $95.00 below band bottom ${r.band.bottom:,.2f}, "
            "weekly BX red. Info only, not a sell order."))])
        # A same-day rebuild stays NEW; the next day it is ongoing.
        _r, state, lines = self.run_day([*RISING, 95.0], state)
        self.assertEqual(lines[0][0], "NEW")
        _r, state, lines = self.run_day([*RISING, 95.0, 95.5], state)
        self.assertEqual(lines, [("ongoing", self.ONGOING)])

    def test_a_close_shown_first_in_the_next_session_is_new_that_day_only(self):
        _r, calm, _lines = self.run_day(RISING)
        _r, state, lines = self.run_day([*RISING, 95.0], calm, live=95.5)
        self.assertEqual(lines[0][0], "NEW")
        _r, state, lines = self.run_day([*RISING, 95.0, 95.5], state, live=95.0)
        self.assertEqual(lines, [("ongoing", self.ONGOING)])

    def test_an_intraday_break_is_only_at_risk_and_is_not_saved(self):
        _r, calm, _lines = self.run_day(RISING)
        r, state, lines = self.run_day(RISING, calm, live=95.0)
        self.assertEqual((r.band.state, r.settled.band.state), (bx.RED, bx.GREEN))
        self.assertEqual(self.status(r, state), "breakdown at risk")
        self.assertEqual(lines, [])
        self.assertEqual(state, calm)
        text = section([r], state, MONDAY)
        self.assertIn(f"| {MONDAY} intraday, as of 11:32 ET | RED, flipped today (provisional) |",
                      text)
        self.assertIn("- AAA: band GREEN to RED (provisional)", text)
        self.assertIn("not a sell signal), provisional |", text)
        # Back above the line by the close: nothing flipped.
        _r, state, lines = self.run_day([*RISING, 108.0], state)
        self.assertEqual((state.states["AAA"]["band"], lines), (bx.GREEN, []))

    def test_a_weekly_close_with_the_weekly_band_red_confirms(self):
        _r, state, _lines = self.run_day([*RISING, 95.0])
        week = [*RISING, 95.0, 94.0, 93.0, 92.0]
        _r, state, _lines = self.run_day(week, state)
        self.assertEqual(state.statuses["AAA"]["status"], bx.WARNING)  # Thursday
        r, state, lines = self.run_day([*week, 91.0], state)
        self.assertEqual((r.day.weekday(), r.weekly_band.state), (4, bx.RED))
        self.assertEqual(self.status(r, state), bx.CONFIRMED)
        self.assertEqual(lines[0][0], "NEW")
        self.assertIn("Falling knife: don't add. Info only", lines[0][1])

    def test_band_back_to_green_is_a_recovery(self):
        _r, state, _lines = self.run_day(RISING)
        _r, state, _lines = self.run_day([*RISING, 95.0], state)
        r, state, lines = self.run_day([*RISING, 95.0, 112.0], state)
        self.assertEqual(r.band.state, bx.GREEN)
        self.assertEqual(self.status(r, state), bx.RECOVERY)
        self.assertEqual((lines[0][0], lines[0][1][:9]), ("NEW", "recovery,"))
        # The weekly band never turned red, so the next close ends the recovery.
        _r, state, lines = self.run_day([*RISING, 95.0, 112.0, 113.0], state)
        self.assertEqual(lines, [])

    def test_recovery_lasts_one_close_while_the_weekly_band_is_still_red(self):
        day = START + timedelta(days=30)
        weekly = bx.Band(110.0, 120.0, 100.0, bx.RED, START)
        green = reading(day=day, band=bx.Band(100.0, 105.0, 95.0, bx.GREEN, day),
                        weekly_band=weekly)
        prior = {"status": bx.CONFIRMED, "since": START.isoformat()}
        self.assertEqual(bx.closed_status(green, prior), (bx.RECOVERY, day))
        prior = {"status": bx.RECOVERY, "since": day.isoformat()}
        self.assertEqual(bx.closed_status(green, prior)[0], bx.HEALTHY_DIP)
        self.assertEqual(bx.closed_status(green, None)[0], bx.HEALTHY_DIP)
        self.assertEqual(bx.closed_status(replace(green, weekly_bx=bx.RED), prior)[0], bx.WATCH)
        # The weekly band still shows, in the trend and in the grade.
        text = section([green], today=day)
        self.assertIn("| AAA | HEALTHY DIP |", text)
        self.assertIn("| weekly band red |", text)
        self.assertIn("turns band red; weekly band red |", text)
        # A weekly red flip after the daily green one is a new confirmed breakdown.
        later = replace(weekly, since=day + timedelta(days=2))
        self.assertEqual(bx.closed_status(replace(green, weekly_band=later), prior)[0],
                         bx.CONFIRMED)

    def test_a_confirmed_breakdown_with_a_green_daily_band_is_not_a_falling_knife(self):
        weekly = bx.Band(110.0, 120.0, 100.0, bx.RED, START)
        for state, words in ((bx.GREEN, "weekly band red. Don't add."),
                             (bx.RED, "weekly band red. Falling knife: don't add.")):
            r = reading(state=state, weekly_band=weekly)
            saved = holding_state([r])
            self.assertEqual(self.status(r, saved), bx.CONFIRMED)
            self.assertIn(words, bx.status_alerts([r], saved, START)[0].text)

    def test_no_band_color_is_never_a_breakdown(self):
        weekly = bx.Band(110.0, 120.0, 100.0, bx.RED, START)
        r = reading(103.0, None, weekly_band=weekly)
        self.assertEqual(bx.closed_status(r, None)[0], bx.OK)

    def test_another_names_newer_close_does_not_end_a_recovery(self):
        monday, tuesday = START + timedelta(days=7), START + timedelta(days=8)
        weekly = bx.Band(110.0, 120.0, 100.0, bx.RED, START)
        broken = reading(90.0, bx.RED, weekly_band=weekly)
        green = reading(98.0, day=monday, band=bx.Band(100.0, 105.0, 95.0, bx.GREEN, monday),
                        weekly_band=weekly)
        other = reading(103.0, symbol="BBB")
        state = holding_state([broken, other])
        state = holding_state([green, replace(other, day=monday)], state, tuesday)
        self.assertEqual(self.status(green, state), bx.RECOVERY)
        # BBB's Tuesday close is posted before AAA's. Two builds in a row change nothing.
        for _build in range(2):
            state = holding_state([green, replace(other, day=tuesday)], state, tuesday)
            self.assertEqual(self.status(green, state), bx.RECOVERY)
            self.assertEqual(state.statuses["AAA"]["first_shown"], tuesday.isoformat())
        # AAA's own next close ends it, although the newest close is still Tuesday's.
        after = replace(green, day=tuesday)
        state = holding_state([after, replace(other, day=tuesday)], state, tuesday)
        self.assertEqual(self.status(after, state), bx.HEALTHY_DIP)

    def test_a_warning_outlasts_a_green_weekly_bx_until_the_band_is_green(self):
        prior = {"status": bx.WARNING, "since": START.isoformat()}
        self.assertEqual(bx.closed_status(reading(90.0, bx.RED), prior)[0], bx.WARNING)
        self.assertEqual(bx.closed_status(reading(90.0, bx.RED), None)[0], bx.WATCH)

    def test_a_breakdown_older_than_the_first_run_is_ongoing(self):
        _r, _state, lines = self.run_day([*RISING, 95.0, 95.5])
        self.assertEqual(lines, [("ongoing", self.ONGOING)])

    def test_ongoing_names_share_a_line_per_status_and_new_ones_do_not(self):
        rows = [reading(symbol=symbol) for symbol in ("AAA", "BBB", "CCC", "DDD")]
        today = START + timedelta(days=1)
        statuses = {
            symbol: {"status": status, "since": START.isoformat(), "first_shown": shown}
            for symbol, status, shown in (
                ("AAA", bx.RECOVERY, "2026-01-05"), ("BBB", bx.CONFIRMED, "2026-01-05"),
                ("CCC", bx.CONFIRMED, "2026-01-05"), ("DDD", bx.CONFIRMED, "2026-01-06"))
        }
        state = replace(bx.EMPTY_STATE, statuses=statuses)
        self.assertEqual(bx.ongoing_statuses(rows, state, today), [
            "- ongoing · breakdown confirmed, don't add: BBB (since 2026-01-05), "
            "CCC (since 2026-01-05). Info only, not a sell order.",
            "- ongoing · recovery: AAA (since 2026-01-05). Info only, not a sell order."])
        self.assertEqual([a.symbol for a in bx.status_alerts(rows, state, today)], ["DDD"])

    def test_an_old_state_file_and_a_sold_holding(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({
                "closes_through": "2026-01-02", "states": {"AAA": {"band": bx.RED}},
                "baseline": {}, "sectors": {}}), encoding="utf-8")
            old = bx.load_band_state(path)
        self.assertEqual((old.states["AAA"]["band"], old.statuses), (bx.RED, {}))
        state = holding_state([reading()], old)
        self.assertEqual(bx.next_state(state, [reading()], {}, set(), START).statuses, {})


def chart(rows, price=100.0):
    stamps = [int(datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET).timestamp()) for d, _ in rows]
    closes = [c for _, c in rows]
    return {"chart": {"result": [{
        "meta": {"regularMarketPrice": price}, "timestamp": stamps,
        "indicators": {"quote": [{"high": closes, "close": closes}]}}]}}


class HistoryTests(unittest.TestCase):
    ROWS = [(date(2026, 11, 3), 99.0), (date(2026, 11, 4), None), (date(2026, 11, 5), 100.0)]

    TODAY = date(2026, 11, 5)

    def split(self, rows, now, when=None, last=97.0):
        live = quote("AAA", last=last, when=when or at(self.TODAY, 11, 32))
        return ph.split_session(ph.parse_chart(chart(rows), now)[0], live, now)

    def test_an_intraday_price_is_appended_as_todays_bar(self):
        history = self.split(self.ROWS[:1], at(self.TODAY, 11, 33))
        self.assertEqual([b.close for b in history.bars], [99.0])
        self.assertEqual(history.live, ph.Bar(self.TODAY, 97.0, 97.0))
        self.assertEqual(history.live_at, at(self.TODAY, 11, 32))

    def test_an_intraday_price_replaces_a_same_day_bar_and_keeps_its_high(self):
        history = self.split(self.ROWS, at(self.TODAY, 15, 59))
        self.assertEqual([b.close for b in history.bars], [99.0])
        self.assertEqual(history.live, ph.Bar(self.TODAY, 100.0, 97.0))

    def test_the_official_close_wins_after_the_market_closes(self):
        history = self.split(self.ROWS, at(self.TODAY, 16))
        self.assertEqual(([b.close for b in history.bars], history.live), ([99.0, 100.0], None))

    def test_a_quote_after_the_close_is_not_a_completed_close(self):
        when = at(self.TODAY, 16, 4)
        history = self.split(self.ROWS[:1], at(self.TODAY, 16, 5), when)
        self.assertEqual([b.close for b in history.bars], [99.0])
        self.assertEqual((history.live, history.live_at), (ph.Bar(self.TODAY, 97.0, 97.0), when))

    def test_no_live_bar_without_a_price_from_todays_session(self):
        old = at(date(2026, 11, 4), 16)
        for now, when in ((at(self.TODAY, 11), old), (at(self.TODAY, 9, 29), None)):
            history = self.split(self.ROWS, now, when)
            self.assertEqual(([b.close for b in history.bars], history.live), ([99.0], None))

    def test_calendar(self):
        for closed in ("2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
                       "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
                       "2027-03-26", "2027-07-05", "2027-12-24"):
            self.assertFalse(cal.is_trading_day(date.fromisoformat(closed)), closed)
        self.assertTrue(cal.is_trading_day(date(2027, 12, 31)))  # January 1, 2028 is a Saturday
        self.assertEqual(sum(len(cal.holidays(year)) for year in (2026, 2027)), 20)
        monday = date(2026, 12, 28)
        self.assertEqual(cal.last_trading_day(at(monday, 9, 29)), date(2026, 12, 24))
        self.assertEqual(cal.last_trading_day(at(monday, 9, 30)), monday)
        for hour, minute, closed in ((9, 29, date(2026, 12, 24)), (9, 30, date(2026, 12, 24)),
                                     (15, 59, date(2026, 12, 24)), (16, 0, monday)):
            self.assertEqual(cal.last_completed_session(at(monday, hour, minute)), closed)

    def test_bad_histories_become_problems(self):
        replies = {
            "AAA": chart(self.ROWS), "BBB": chart(self.ROWS, price=50.0),
            "CCC": chart([(date(2026, 10, 1), 100.0)]), "DDD": {"chart": {"result": None}},
        }
        with patch.object(ph, "_get_json", side_effect=lambda url: replies[
                url.split("/chart/")[1].split("?")[0]]):
            found, problems = ph.fetch_history(
                ["AAA", "BBB", "CCC", "DDD", "CASH", "AAA 261218C00100000"], AS_OF,
                {"AAA": quote("AAA"), "BBB": quote("BBB")})
        self.assertEqual(list(found), ["AAA"])
        self.assertEqual(problems, [
            "BBB: price doesn't match the E*TRADE quote",
            "CCC: last close is from 2026-10-01", "DDD: TypeError"])

    def test_an_outage_stops_early(self):
        with patch.object(ph, "_get_json", side_effect=urllib.error.URLError("down")) as get:
            found, problems = ph.fetch_history([f"S{i}" for i in range(9)], AS_OF, {})
        self.assertEqual((found, get.call_count), ({}, 3))
        self.assertEqual(problems[-1], "6 more names not tried")

    def test_sectors_look_up_only_new_names(self):
        reply = {"quotes": [{"symbol": "BRK-B", "sector": "Financial Services"}]}
        with patch.object(ph, "_get_json", return_value=reply) as get:
            sectors = ph.fetch_sectors(["AAA", "BRK.B"], {"AAA": "Energy"})
        self.assertEqual(sectors, {"AAA": "Energy", "BRK.B": "Financial Services"})
        get.assert_called_once()


class PacketTests(PacketTestCase):
    def test_a_live_build_covers_holdings_and_watchlist_and_saves_state(self):
        (self.root / "context.json").write_text(
            json.dumps({"watchlist": ["WLA"]}), encoding="utf-8")
        results = synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        series = ph.History(bars(QUIET * 7 + [110.0], AS_OF.date() - timedelta(days=295)))
        (self.root / "setup_lots.json").write_text(json.dumps([
            {"ticker": ticker, "account": "1111", "buy_date": "2026-11-02", "shares": 5,
             "entry_price": 100, "target": 200} for ticker in ("T01", "GONE")
        ]), encoding="utf-8")
        with (
            patch.object(briefing, "fetch_quotes", return_value=({}, [])),
            patch.object(briefing, "fetch_history",
                         return_value=({"T01": series, "WLA": series}, [])) as fetch,
            patch.object(briefing, "fetch_sectors", return_value={"T01": "Energy"}),
            patch.object(briefing, "save_portfolio_block"),
        ):
            result = briefing.build_briefing(
                holdings, accounts, total, AS_OF, "block", results, live_build=True)
            self.assertFalse((self.root / "prompts").exists())  # a build never writes
            briefing.save_briefing_result(result, "block", AS_OF)
        asked = fetch.call_args.args[0]
        self.assertTrue({"T01", "BIGX", "WLA"} <= asked)
        self.assertFalse({"CASH", "SGOV"} & asked)
        section = result.packet.split("## Band + BX pullback check (estimates)")[1]
        self.assertGreater(result.packet.index("## Band"), result.packet.index("## Market"))
        self.assertIn("| WLA |", section)
        self.assertNotIn("| WLA |", section.split("**Dip or breakdown")[1])
        self.assertIn("| T01 | 1111 | 2026-11-02 | 5 |", section.split("**Exit levels")[1])
        self.assertIn("Setup lots: GONE is tagged but isn't a current holding.", section)
        saved = bx.load_band_state(self.root / "prompts" / "band_bx_state.json")
        self.assertEqual(saved.states["T01"]["band"], bx.GREEN)
        self.assertEqual(saved.sectors, {"T01": "Energy"})
        self.assertEqual(set(saved.statuses), {"T01"})  # held names only

    def test_a_warning_gets_its_own_section_without_touching_the_alert_state(self):
        results = synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        closes = [*RISING, 95.0]
        days, day = [], AS_OF.date()
        while len(days) < len(closes):
            day -= timedelta(days=1)
            if day.weekday() < 5:
                days.insert(0, day)
        history = ph.History(bars(closes, days[0]))
        with (
            patch.object(briefing, "fetch_quotes", return_value=({}, [])),
            patch.object(briefing, "fetch_history", return_value=({"T01": history}, [])),
        ):
            result = briefing.build_briefing(
                holdings, accounts, total, AS_OF, "block", results, live_build=True)
        act = result.packet.split("## Act today")[1].split("## ")[0]
        self.assertEqual(act.strip(), "_No alerts today._")
        info = result.packet.split("## Breakdowns and recoveries (info only)")[1].split("## ")[0]
        self.assertIn("- **NEW · T01:** breakdown warning, closed $95.00 below band bottom", info)
        self.assertNotIn("Cheapest shares", info)
        self.assertNotIn("## Lots behind", result.packet)
        self.assertFalse([key for key in result.first_seen if "band" in key])


if __name__ == "__main__":
    unittest.main()
