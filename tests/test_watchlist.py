"""Watchlist buy zones in the daily packet, built from a synthetic book."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_packet import AS_OF, PacketTestCase, quote, stub_quotes, synthetic_results

import build_briefing_prompt as briefing
import sec_financials
import watchlist
from portfolio_policy import load_policy

ET = ZoneInfo("America/New_York")
RAW_POLICY = Path(__file__).resolve().parents[1] / "portfolio_policy.json"


def tech(symbol, drop=-32.0, pe=18.2, when=datetime(2026, 11, 4, 16, tzinfo=ET)):
    """A quote that sits ``drop`` percent from a $123.45 52-week high."""
    high = 123.45
    return replace(quote(symbol, last=high * (1 + drop / 100), high=high, when=when), pe=pe)


class WatchlistTestCase(PacketTestCase):
    def build_with(self, entries, extra, results=None, as_of=AS_OF):
        results = results or synthetic_results()
        (self.root / "context.json").write_text(
            json.dumps({"watchlist": entries}), encoding="utf-8")
        quotes = stub_quotes(results) | {q.symbol: q for q in extra}
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        with patch.object(briefing, "fetch_quotes", return_value=(quotes, [])) as loader:
            self.loader = loader
            return briefing.build_briefing(
                holdings, accounts, total, as_of, "block", results, live_build=True
            )

    def section(self, packet):
        return packet.split("## Watchlist in a buy zone")[1].split("\n## ")[0]


class ZoneTests(WatchlistTestCase):
    def test_in_zone_line(self):
        packet = self.build_with([{"ticker": "wla", "note": "solid balance sheet"}, "WLB"],
                                 [tech("WLA"), tech("WLB", pe=None)]).packet
        section = self.section(packet)
        self.assertIn("Zone: at least 25% below the 52-week high.", section)
        self.assertIn(
            "- **WLA** (solid balance sheet): -32% from its 52-week high ($123.45 on 2026-03-02), "
            "52-week low $70.00, P/E 18.2, last $83.95 (2026-11-04). NEW.", section)
        wlb = next(line for line in section.splitlines() if "**WLB**" in line)
        self.assertNotIn("P/E", wlb)  # a missing P/E is left out
        self.assertNotIn("(", wlb.split(":")[0])
        self.assertNotIn("200d", section)
        self.assertNotIn("RSI", section)

    def test_sec_history_is_fetched_for_zone_names_only(self):
        year = sec_financials.Results(date(2025, 12, 31), 2e9, None, 10.0, 8.0)
        found = {"WLA": sec_financials.Financials("USD", (year,))}
        reply = (found, ["WLB: HTTPError 404"])
        with patch.object(briefing, "fetch_financials", return_value=reply) as fetch:
            packet = self.build_with(["WLA", "WLB", "WLC"],
                                     [tech("WLA"), tech("WLB"), tech("WLC", drop=-5.0)]).packet
            asked = list(fetch.call_args.args[0])
        self.assertEqual(sorted(asked), ["WLA", "WLB"])
        lines = self.section(packet).splitlines()
        row = next(i for i, line in enumerate(lines) if "**WLA**" in line)
        self.assertEqual(
            lines[row + 1], "  - Fiscal years ended 2025-12 (USD): revenue 2.0B; "
            "operating margin 10%; net margin 8%.")
        self.assertIn("- No SEC history: WLB: HTTPError 404.", lines)

    def test_out_of_zone_names_are_left_out(self):
        extra = [tech("WLA", drop=-24.0), tech("WLB", drop=5.0)]
        packet = self.build_with(["WLA", "WLB"], extra).packet
        self.assertNotIn("## Watchlist", packet)

    def test_the_zone_edge_is_inclusive(self):
        self.assertTrue(watchlist.in_buy_zone(tech("WLA", drop=-25.0), AS_OF.date()))
        self.assertFalse(watchlist.in_buy_zone(tech("WLA", drop=-24.9), AS_OF.date()))

    def test_the_drop_threshold_comes_from_the_policy(self):
        relaxed = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        relaxed["buy_zone"]["min_drop_from_high_pct"] = 10
        path = self.root / "relaxed.json"
        path.write_text(json.dumps(relaxed), encoding="utf-8")
        entry = tech("WLA", drop=-15.0)
        self.assertFalse(watchlist.in_buy_zone(entry, AS_OF.date()))
        with patch.object(watchlist, "active_policy", return_value=load_policy(path)):
            self.assertTrue(watchlist.in_buy_zone(entry, AS_OF.date()))

    def test_stale_quotes_never_count_and_are_listed_as_missing(self):
        old = tech("WLA", when=datetime(2026, 10, 20, 16, tzinfo=ET))
        packet = self.build_with(["WLA", "WLD"], [old]).packet
        section = self.section(packet)
        self.assertNotIn("**WLA**", section)
        self.assertIn("- No price data: WLA, WLD.", section)

    def test_missing_data_line_sits_next_to_in_zone_names(self):
        packet = self.build_with(["WLA", "WLD", "WLE"], [tech("WLA")]).packet
        section = self.section(packet)
        self.assertIn("**WLA**", section)
        self.assertIn("- No price data: WLD, WLE.", section)

    def test_empty_or_absent_watchlist_renders_nothing(self):
        for entries in ([], ["", 5, {"ticker": 7}, None, "has space"]):
            with self.subTest(entries=entries):
                self.assertNotIn("## Watchlist", self.build_with(entries, []).packet)
        results = synthetic_results()
        (self.root / "context.json").write_text("{}", encoding="utf-8")
        self.assertNotIn("## Watchlist", self.build(results).packet)

    def test_held_name_is_listed_once_with_its_weight(self):
        packet = self.build_with(["T01", "t01"], [tech("T01")]).packet
        section = self.section(packet)
        self.assertEqual(section.count("**T01**"), 1)
        self.assertRegex(section, r"\*\*T01\*\* \(held, \d+\.\d%\)")

    def test_duplicates_keep_the_first_note(self):
        entries = watchlist.parse_watchlist({"watchlist": [
            {"ticker": "wla", "note": "first"}, "WLA", {"ticker": "WLA", "note": "second"},
            {"ticker": "WLB"}]})
        self.assertEqual([(e.symbol, e.note) for e in entries], [("WLA", "first"), ("WLB", "")])

    def test_ai_cycle_marker(self):
        packet = self.build_with([{"ticker": "NVDA", "note": "gpu"}], [tech("NVDA")]).packet
        self.assertIn("**NVDA** (gpu, AI-cycle):", self.section(packet))

    def test_one_quote_fetch_includes_the_watchlist_and_the_market_names(self):
        self.build_with(["WLA", "T01"], [tech("WLA")])
        self.loader.assert_called_once()
        symbols = self.loader.call_args.args[0]
        self.assertIn("WLA", symbols)
        self.assertIn("T05", symbols)
        self.assertTrue({"SPY", "QQQ", "SMH"} <= set(symbols))

    def test_packet_stays_small_with_ten_names(self):
        names = [f"WL{chr(65 + i)}" for i in range(10)]
        built = self.build_with(names, [tech(n) for n in names[:8]])
        self.assertLess(len(built.packet), 8_000)


class FirstSeenTests(WatchlistTestCase):
    def test_new_then_since_across_two_saved_builds(self):
        with patch.object(briefing, "save_portfolio_block"):
            first = self.build_with(["WLA"], [tech("WLA")])
            self.assertIn("NEW.", self.section(first.packet))
            briefing.save_briefing_result(first, "block", AS_OF)
            state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
            self.assertIn("buy_zone:WLA", state["first_seen"])
            same_day = self.build_with(["WLA"], [tech("WLA")])
            self.assertIn("NEW.", self.section(same_day.packet))
            next_day = AS_OF + timedelta(days=1)
            second = self.build_with(["WLA"], [tech("WLA")], as_of=next_day)
            self.assertIn("In the zone since 2026-11-05.", self.section(second.packet))
            briefing.save_briefing_result(second, "block", next_day)
            left = self.build_with(["WLA"], [tech("WLA", drop=-5.0)], as_of=next_day)
            briefing.save_briefing_result(left, "block", next_day)
        state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
        self.assertNotIn("buy_zone:WLA", state["first_seen"])


class SecHistoryOnceTests(WatchlistTestCase):
    YEAR = sec_financials.Results(date(2025, 12, 31), 2e9, None, 10.0, 8.0)
    HISTORY = sec_financials.Financials("USD", (YEAR,))

    def day(self, offset, reply, drop=-32.0):
        """Build and save one packet. Returns it with the names the SEC was asked for."""
        as_of = AS_OF + timedelta(days=offset)
        with (patch.object(briefing, "save_portfolio_block"),
              patch.object(briefing, "fetch_financials", return_value=reply) as fetch):
            built = self.build_with(["WLA"], [tech("WLA", drop=drop)], as_of=as_of)
            briefing.save_briefing_result(built, "block", as_of)
        return built.packet, list(fetch.call_args.args[0])

    def test_shown_on_one_day_and_again_after_leaving_the_zone(self):
        good, nothing = ({"WLA": self.HISTORY}, []), ({}, [])
        for _rebuild in range(2):
            packet, asked = self.day(0, good)
            self.assertEqual(asked, ["WLA"])
            self.assertIn("Fiscal years", packet)
        self.assertEqual(self.day(1, nothing)[1], [])
        self.assertEqual(self.day(2, nothing, drop=-5.0)[1], [])
        self.assertEqual(self.day(3, good)[1], ["WLA"])

    def test_a_failed_request_is_tried_again_but_a_name_without_data_is_not(self):
        self.assertEqual(self.day(0, ({}, ["WLA: TimeoutError"]))[1], ["WLA"])
        packet, asked = self.day(1, ({"WLA": None}, ["WLA: no usable annual revenue"]))
        self.assertEqual(asked, ["WLA"])
        self.assertIn("- No SEC history: WLA: no usable annual revenue.", packet)
        self.assertEqual(self.day(2, ({}, []))[1], [])

    def test_a_day_without_a_quote_does_not_end_the_stay(self):
        self.day(0, ({"WLA": self.HISTORY}, []))
        as_of = AS_OF + timedelta(days=1)
        with patch.object(briefing, "save_portfolio_block"):
            built = self.build_with(["WLA"], [], as_of=as_of)
            briefing.save_briefing_result(built, "block", as_of)
        self.assertIn("No price data: WLA", built.packet)
        packet, asked = self.day(2, ({}, []))
        self.assertEqual(asked, [])
        self.assertIn("In the zone since 2026-11-05.", packet)

    def test_a_failed_rebuild_on_the_first_day_is_tried_again(self):
        self.day(0, ({"WLA": self.HISTORY}, []))
        self.assertNotIn("Fiscal years", self.day(0, ({}, ["WLA: TimeoutError"]))[0])
        self.assertEqual(self.day(1, ({"WLA": self.HISTORY}, []))[1], ["WLA"])

    def test_a_name_already_in_the_zone_gets_its_history(self):
        self.day(0, ({}, []))  # no contact address yet
        packet, asked = self.day(1, ({"WLA": self.HISTORY}, []))
        self.assertEqual(asked, ["WLA"])
        self.assertIn("In the zone since 2026-11-05.", packet)
        self.assertIn("Fiscal years", packet)


class PolicyTests(unittest.TestCase):
    def temp_policy_path(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "policy.json"

    def test_default_and_shipped_values(self):
        raw = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        raw.pop("buy_zone")
        path = self.temp_policy_path()
        path.write_text(json.dumps(raw), encoding="utf-8")
        zone = load_policy(path).buy_zone
        self.assertEqual(zone.min_drop_from_high_pct, 25.0)
        self.assertEqual(load_policy(RAW_POLICY).buy_zone, zone)
        self.assertEqual(set(vars(zone)), {"min_drop_from_high_pct"})

    def test_old_buy_zone_keys_are_ignored(self):
        raw = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        old = {"min_drop_from_high_pct": 30, "require_below_sma200": "yes", "rsi_oversold": "x"}
        path = self.temp_policy_path()
        path.write_text(json.dumps(raw | {"buy_zone": old}), encoding="utf-8")
        self.assertEqual(load_policy(path).buy_zone.min_drop_from_high_pct, 30.0)

    def test_bad_values_are_rejected(self):
        raw = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        path = self.temp_policy_path()
        bad = ["x", {"min_drop_from_high_pct": 0}, {"min_drop_from_high_pct": True},
               {"min_drop_from_high_pct": 101}, {"min_drop_from_high_pct": "30"}]
        for value in bad:
            with self.subTest(value=value):
                path.write_text(json.dumps(raw | {"buy_zone": value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "buy_zone"):
                    load_policy(path)


if __name__ == "__main__":
    unittest.main()
