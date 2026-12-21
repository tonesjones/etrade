"""Band + BX on small fixed price series, with no network access."""

import json
import unittest
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

import band_bx as bx
import build_briefing_prompt as briefing
import price_history as ph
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
        self.assertEqual(bx.weekly_closes(series, tuesday), ([5.0, 7.0], True))
        self.assertEqual(bx.weekly_closes(series[:5], tuesday), ([5.0], False))
        # A Thursday close is final once the week is over (Friday holiday).
        thursday = series[3].day
        self.assertTrue(bx.weekly_closes(series[:4], thursday)[1])
        self.assertFalse(bx.weekly_closes(series[:4], thursday + timedelta(days=4))[1])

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


class FormatTests(unittest.TestCase):
    def test_section(self):
        rows = [
            reading(100.5),
            reading(80.0, symbol="BBB", state=bx.RED, weekly=bx.RED, weekly_partial=True),
            reading(symbol="CCC", band=None, daily_bx=None, weekly=None, swing_high=None),
        ]
        baseline = {"AAA": {"band": bx.RED, "daily BX": bx.RED, "weekly BX": bx.GREEN}}
        text = bx.format_band_bx(rows, ["DDD: HTTPError 404"], {"AAA", "BBB"},
                                 {"AAA": "Energy"}, baseline, START)
        self.assertIn("Band green 1 / testing 1 (either color) / red 1, and weekly BX green 1, "
                      "out of 3.", text)
        self.assertIn("| AAA | $100.50 | GREEN, testing, flipped today | "
                      "$100.00 / $105.00 / $95.00 | +0.5% | RED | GREEN | SETUP |", text)
        self.assertIn("| RED (partial) | NO SETUP |", text)
        self.assertIn("| CCC | $100.00 | too new to read | — | — | too new to read | "
                      "too new to read | NO GRADE |", text)
        self.assertLess(text.index("**Energy**"), text.index("**Unclassified**"))
        self.assertIn("| AAA | $120.00 (2026-01-05) | $95.00 | — |", text)
        self.assertIn("| BBB | $120.00 (2026-01-05) | $95.00 | stop met: band is red |", text)
        self.assertNotIn("| CCC | — | — |", text)  # not held: no exit row
        self.assertIn("**Flips since last run**\n\n- AAA: band RED to GREEN", text)
        self.assertIn("No price history: DDD: HTTPError 404.", text)
        self.assertTrue(text.endswith(f"_{bx.FOOTER}_"))
        self.assertEqual(bx.format_band_bx([], [], set(), {}, {}, START), "")
        # Before the next close, the newest flip belongs to the last session.
        next_day = START + timedelta(days=1)
        text = bx.format_band_bx(rows, [], set(), {}, baseline, next_day)
        self.assertIn("GREEN, testing, flipped 2026-01-05", text)


def chart(rows, price=100.0):
    stamps = [int(datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET).timestamp()) for d, _ in rows]
    closes = [c for _, c in rows]
    return {"chart": {"result": [{
        "meta": {"regularMarketPrice": price}, "timestamp": stamps,
        "indicators": {"quote": [{"high": closes, "close": closes}]}}]}}


class HistoryTests(unittest.TestCase):
    ROWS = [(date(2026, 11, 3), 99.0), (date(2026, 11, 4), None), (date(2026, 11, 5), 100.0)]

    def test_todays_bar_counts_only_after_the_close(self):
        before, _ = ph.parse_chart(chart(self.ROWS), datetime(2026, 11, 5, 15, 59, tzinfo=ET))
        after, _ = ph.parse_chart(chart(self.ROWS), datetime(2026, 11, 5, 16, 0, tzinfo=ET))
        self.assertEqual([b.close for b in before], [99.0])
        self.assertEqual([b.close for b in after], [99.0, 100.0])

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
        series = bars(QUIET + [110.0], AS_OF.date() - timedelta(days=42))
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
        self.assertNotIn("| WLA |", section.split("**Exit levels")[1])
        saved = bx.load_band_state(self.root / "prompts" / "band_bx_state.json")
        self.assertEqual(saved.states["T01"]["band"], bx.GREEN)
        self.assertEqual(saved.sectors, {"T01": "Energy"})


if __name__ == "__main__":
    unittest.main()
