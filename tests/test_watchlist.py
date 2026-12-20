"""Watchlist buy zones in the daily packet, built from a synthetic book."""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_packet import AS_OF, PacketTestCase, stub_technicals, synthetic_results

import build_briefing_prompt as briefing
import watchlist
from market_data import Technicals
from portfolio_policy import load_policy

RAW_POLICY = Path(__file__).resolve().parents[1] / "portfolio_policy.json"


def tech(symbol, high=-32.0, sma200=-12.0, rsi=50.0, last_date="2026-11-04"):
    return Technicals(symbol, 123.45, last_date, -5.0, sma200, rsi, high, 2.0, -18.0)


class WatchlistTestCase(PacketTestCase):
    def build_with(self, entries, extra, results=None, as_of=AS_OF):
        results = results or synthetic_results()
        (self.root / "context.json").write_text(
            json.dumps({"watchlist": entries}), encoding="utf-8")
        technicals = stub_technicals(results) | {t.symbol: t for t in extra}
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        with patch.object(briefing, "load_technicals", return_value=(technicals, [])) as loader:
            self.loader = loader
            return briefing.build_briefing(holdings, accounts, total, as_of, "block", results)

    def section(self, packet):
        return packet.split("## Watchlist in a buy zone")[1].split("\n## ")[0]


class ZoneTests(WatchlistTestCase):
    def test_in_zone_line_and_oversold_marker(self):
        packet = self.build_with([{"ticker": "wla", "note": "solid balance sheet"}, "WLB"],
                                 [tech("WLA", rsi=31.0), tech("WLB", rsi=50.0)]).packet
        section = self.section(packet)
        self.assertIn("Zone: at least 25% below the 52-week high and below the 200-day average.",
                      section)
        self.assertIn(
            "- **WLA** (solid balance sheet): -32% from high, -12% vs 200d, RSI 31 (oversold), "
            "3m -18%, close $123.45 (2026-11-04). NEW.", section)
        wlb = next(line for line in section.splitlines() if "**WLB**" in line)
        self.assertNotIn("oversold", wlb)
        self.assertNotIn("(", wlb.split(":")[0])

    def test_out_of_zone_names_are_left_out(self):
        packet = self.build_with(
            ["WLA", "WLB", "WLC"],
            [tech("WLA", high=-24.0), tech("WLB", sma200=3.0), tech("WLC", sma200=None)]).packet
        self.assertNotIn("## Watchlist", packet)

    def test_sma200_is_optional_when_the_policy_says_so(self):
        policy = load_policy(RAW_POLICY)
        relaxed = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        relaxed["buy_zone"]["require_below_sma200"] = False
        path = self.root / "relaxed.json"
        path.write_text(json.dumps(relaxed), encoding="utf-8")
        entry = tech("WLA", sma200=4.0)
        self.assertFalse(watchlist.in_buy_zone(entry, AS_OF.date()))
        with patch.object(watchlist, "active_policy", return_value=load_policy(path)):
            self.assertTrue(watchlist.in_buy_zone(entry, AS_OF.date()))
        self.assertTrue(policy.buy_zone.require_below_sma200)

    def test_stale_technicals_never_count_and_are_listed_as_missing(self):
        packet = self.build_with(["WLA", "WLD"], [tech("WLA", last_date="2026-10-20")]).packet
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

    def test_one_load_technicals_call_includes_the_watchlist(self):
        self.build_with(["WLA", "T01"], [tech("WLA")])
        self.loader.assert_called_once()
        symbols = self.loader.call_args.args[0]
        self.assertIn("WLA", symbols)
        self.assertIn("T05", symbols)

    def test_packet_stays_small_with_ten_names(self):
        names = [f"WL{chr(65 + i)}" for i in range(10)]
        built = self.build_with(names, [tech(n, rsi=30.0) for n in names[:8]])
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
            left = self.build_with(["WLA"], [tech("WLA", high=-5.0)], as_of=next_day)
            briefing.save_briefing_result(left, "block", next_day)
        state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
        self.assertNotIn("buy_zone:WLA", state["first_seen"])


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
        self.assertEqual(
            (zone.min_drop_from_high_pct, zone.require_below_sma200, zone.rsi_oversold),
            (25.0, True, 35.0))
        self.assertEqual(load_policy(RAW_POLICY).buy_zone, zone)

    def test_bad_values_are_rejected(self):
        raw = json.loads(RAW_POLICY.read_text(encoding="utf-8"))
        path = self.temp_policy_path()
        bad = ["x", {"min_drop_from_high_pct": 0}, {"min_drop_from_high_pct": True},
               {"min_drop_from_high_pct": 101}, {"rsi_oversold": "30"},
               {"require_below_sma200": "yes"}]
        for value in bad:
            with self.subTest(value=value):
                path.write_text(json.dumps(raw | {"buy_zone": value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "buy_zone"):
                    load_policy(path)


if __name__ == "__main__":
    unittest.main()
