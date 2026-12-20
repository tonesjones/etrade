"""The daily packet and standing instructions, built from a synthetic book."""

import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import build_briefing_prompt as briefing
import market_data
from market_data import Technicals
from portfolio_policy import load_policy, set_active_policy

ET = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 11, 5, 9, 30, tzinfo=ET)
MARKET = ("SPY", "QQQ", "SMH")
FORBIDDEN = ("briefing_id", "```json", "Decision history")


def lot(qty, gain, acquired):
    return {
        "qty": qty, "total_cost": qty * 100.0 - gain, "total_gain": gain,
        "market_value": qty * 100.0, "acquired": acquired,
    }


def position(symbol, value, gain=10_000.0, lots=True, price=100.0):
    qty = value / price
    cost = value - gain
    return {
        "symbol": symbol, "quantity": qty, "price": price, "market_value": value,
        "total_cost": cost, "total_gain": gain, "price_paid": cost / qty,
        "lots": [lot(qty, gain, datetime(2024, 1, 2, tzinfo=ET))] if lots else [],
    }


def cash(symbol, value):
    return {"symbol": symbol, "quantity": value, "price": 1.0, "market_value": value,
            "total_cost": None, "total_gain": None, "lots": []}


def synthetic_results(big=105_000.0):
    taxable = [position(f"T{i:02d}", 20_000.0) for i in range(1, 11)]
    taxable += [position("BIGX", big), cash("CASH", 30_000.0), cash("SGOV", 15_000.0)]
    roth = [position(f"T{i:02d}", 20_000.0) for i in range(11, 16)] + [cash("SGOV", 20_000.0)]
    ira = [position(f"T{i:02d}", 20_000.0) for i in range(16, 21)] + [cash("CASH", 10_000.0)]
    return [
        {"label": "Brokerage (…1111)", "tax_bucket": "taxable", "account_ref": "a1",
         "holdings": taxable, "total_value": sum(h["market_value"] for h in taxable)},
        {"label": "Roth IRA (…2222)", "tax_bucket": "roth", "account_ref": "a2",
         "holdings": roth, "total_value": sum(h["market_value"] for h in roth)},
        {"label": "Traditional IRA (…3333)", "tax_bucket": "traditional", "account_ref": "a3",
         "holdings": ira, "total_value": sum(h["market_value"] for h in ira)},
    ]


def stub_technicals(results, hot=()):
    symbols = {h["symbol"] for r in results for h in r["holdings"]} | set(MARKET)
    return {
        s: Technicals(s, 100.0, "2026-11-04", 3.0, 8.0, 80.0 if s in hot else 55.0,
                      -4.0, 1.5, 6.0)
        for s in symbols
    }


class PacketTestCase(unittest.TestCase):
    def setUp(self):
        previous = set_active_policy(load_policy())
        self.addCleanup(set_active_policy, previous)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for target, value in (("BRIEFINGS_DIR", self.root / "briefings"),
                              ("OUT_DIR", self.root / "prompts"),
                              ("CONTEXT_PATH", self.root / "context.json")):
            patcher = patch.object(briefing, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(briefing, "load_manual_holdings", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, results=None, technicals=None, problems=(), as_of=AS_OF):
        results = results or synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        technicals = stub_technicals(results) if technicals is None else technicals
        with patch.object(briefing, "load_technicals", return_value=(technicals, list(problems))):
            return briefing.build_briefing(holdings, accounts, total, as_of, "block", results)


class PacketBuildTests(PacketTestCase):
    def test_synthetic_book_fits_the_budget_and_fills_every_field(self):
        results = synthetic_results()
        built = self.build(results, stub_technicals(results, hot={"T01"}))
        packet = built.packet
        self.assertLess(len(packet), 8_000)
        for text in FORBIDDEN:
            self.assertNotIn(text, packet)
        self.assertNotIn("{", packet)
        self.assertNotIn("}", packet)
        for heading in ("## Act today", "## Ongoing", "## Holdings",
                        "## Lots behind today's alerts", "## Cash to deploy", "## Market"):
            self.assertIn(heading, packet)
        self.assertNotIn("## Watchlist", packet)
        self.assertNotIn("## Stock plan", packet)
        self.assertTrue(packet.startswith("**Daily packet, 2026-11-05 09:30 EST."))
        self.assertIn("First packet: nothing to compare with.", packet)
        self.assertRegex(packet, r"\*\*Totals:\*\* E\*TRADE \$\d")
        self.assertIn("cash and equivalents $75,000", packet)
        self.assertIn("- **NEW · T01:** T01 looks stretched", packet)
        self.assertIn(
            "  Cheapest shares to sell first: taxable …1111 lot 2024-01-02, 200 sh, "
            "tax 12.2% of proceeds.", packet)
        self.assertIn("- **Portfolio:** 0.0% from its tracked peak", packet)
        self.assertIn("- Brokerage …1111 (taxable): CASH $30,000 · SGOV $15,000", packet)
        self.assertIn("- Roth IRA …2222 (Roth): SGOV $20,000", packet)
        self.assertIn("- **SPY:** +3.0% vs 50d, +8.0% vs 200d, RSI 55", packet)
        self.assertEqual(len(re.findall(r"^\| T\d\d ", packet.split("## Lots")[0], re.M)), 20)
        row = next(line for line in packet.splitlines() if line.startswith("| T01 "))
        self.assertTrue(row.endswith("| +8% | 80 | -4% |"))

    def test_soft_breach_is_an_ongoing_line_not_an_alert(self):
        packet = self.build().packet
        act = packet.split("## Act today")[1].split("## Ongoing")[0]
        self.assertIn("_No alerts today._", act)
        self.assertNotIn("BIGX", act)
        ongoing = packet.split("## Ongoing")[1].split("## Holdings")[0]
        self.assertRegex(
            ongoing, r"- BIGX 1\d\.\d% is above the 15% soft limit \(since 2026-11-05\)\.")

    def test_hard_cap_breach_is_a_new_alert_with_a_sell_line(self):
        packet = self.build(synthetic_results(big=170_000.0)).packet
        act = packet.split("## Act today")[1].split("## Holdings")[0]
        self.assertIn("- **NEW · BIGX:** BIGX", act)
        self.assertIn("hard cap", act)
        self.assertIn("Cheapest shares to sell first: taxable …1111 lot 2024-01-02", act)
        self.assertIn("| BIGX ", packet.split("## Lots behind")[1])

    def test_missing_technicals_give_one_line_and_the_build_continues(self):
        problems = ["TIINGO_API_KEY is not set in .env"]
        packet = self.build(technicals={}, problems=problems).packet
        market = packet.split("## Market")[1]
        self.assertEqual(market.count("Technicals missing"), 1)
        self.assertIn("- Technicals missing: TIINGO_API_KEY is not set in .env.", market)
        self.assertNotIn("**SPY:**", market)
        row = next(line for line in packet.splitlines() if line.startswith("| T01 "))
        self.assertTrue(row.endswith("| — | — | — |"))
        self.assertNotIn("looks stretched", packet)

    def test_build_reads_but_never_writes_alert_state(self):
        self.build()
        self.assertFalse((self.root / "briefings" / "alert_state.json").exists())
        self.assertFalse((self.root / "briefings").exists())

    def test_new_then_ongoing_across_two_saved_builds(self):
        results = synthetic_results()
        hot = stub_technicals(results, hot={"T01"})
        with patch.object(briefing, "save_portfolio_block"):
            first = self.build(results, hot)
            briefing.save_briefing_result(first, "block", AS_OF)
            state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
            self.assertEqual(set(state["first_seen"]), {"stretched:T01", "soft_cap:BIGX"})
            same_day = self.build(results, hot)
            self.assertIn("**NEW · T01:**", same_day.packet)  # same-day rebuild stays NEW
            next_day = AS_OF + timedelta(days=1)
            second = self.build(results, hot, as_of=next_day)
            self.assertIn("- ongoing since 2026-11-05 · T01:", second.packet)
            self.assertNotIn("**NEW · T01:**", second.packet)
            self.assertNotIn("Cheapest shares", second.packet)
            self.assertIn("Compared with the packet from 2026-11-05.", second.packet)
            self.assertIn("(since 2026-11-05).", second.packet)
            briefing.save_briefing_result(second, "block", next_day)
            calm = self.build(results, stub_technicals(results), as_of=next_day + timedelta(days=1))
            briefing.save_briefing_result(calm, "block", next_day + timedelta(days=1))
        state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
        self.assertEqual(set(state["first_seen"]), {"soft_cap:BIGX"})
        prompts = self.root / "prompts"
        self.assertTrue((prompts / "daily_packet_2026-11-05.md").exists())
        self.assertTrue((prompts / "daily_packet_latest.md").exists())

    def test_prior_snapshot_loader_still_finds_old_prompts_and_weights(self):
        briefings, prompts = self.root / "briefings", self.root / "prompts"
        briefings.mkdir()
        prompts.mkdir()
        (briefings / "weights_2026-11-03.json").write_text(json.dumps({"date": "2026-11-03"}))
        snap, label = briefing.load_prior_snapshot(AS_OF, briefings, prompts)
        self.assertEqual((snap["date"], label), ("2026-11-03", "weights_2026-11-03.json"))
        (briefings / "weights_2026-11-03.json").unlink()
        old = ("**Consolidated holdings**\n- AMD 15.2%  ($179,865 @ $482.25)\n"
               "**Top-5 (E*TRADE):** 64.2% · **Cash + cash equivalents:** $69,979 (5.9%)\n")
        (prompts / "daily_briefing_prompt_2026-11-02.md").write_text(old, encoding="utf-8")
        snap, label = briefing.load_prior_snapshot(AS_OF, briefings, prompts)
        self.assertEqual(
            (snap["date"], label), ("2026-11-02", "daily_briefing_prompt_2026-11-02.md"))


class StockPlanSectionTests(PacketTestCase):
    def test_compact_section_and_lot_table_only_with_an_snps_alert(self):
        manual = {"total_shares": 100.0, "lots": [{
            "symbol": "SNPS", "acquired": "2023-02-28", "benefit_type": "ESPP",
            "shares": 100.0, "estimated_basis_per_share": 300.0}]}
        results = synthetic_results()
        results[0]["holdings"].append(position("SNPS", 40_000.0))
        with patch.object(briefing, "load_manual_holdings", return_value=manual):
            quiet = self.build(results).packet
            hot = self.build(results, stub_technicals(results, hot={"SNPS"})).packet
        section = quiet.split("## Stock plan")[1]
        self.assertIn("100 SNPS", section)
        self.assertIn("combined SNPS exposure", section)
        self.assertNotIn("| Acquired |", section)
        self.assertIn("| 2023-02-28 | ESPP | 100 |", hot.split("## Stock plan")[1])


class InstructionsTests(PacketTestCase):
    def test_instructions_carry_policy_limits_and_preferences(self):
        context = {"owner_profile": {"horizon": "10+ years",
                                     "preferences": ["Likes cash first", "No margin"]},
                   "research": {"ABC": {"reviewed_at": "2026-09-07"}}}
        text = briefing.render_instructions(context)
        for needle in ("**15%**", "**20%**", "**38%**", "**40%**", "**35%**",
                       "AMD, MU, NVDA", "GOOGL", "- **Preferences:**\n  - Likes cash first",
                       "  - No margin", "10+ years", "| ABC |"):
            self.assertIn(needle, text)
        self.assertNotIn("{", text)
        self.assertNotIn("}", text)
        self.assertIn("not supplied", briefing.render_instructions({}))

    def test_instructions_flag_makes_no_network_call(self):
        (self.root / "context.json").write_text(
            json.dumps({"owner_profile": {"preferences": ["Keep it short"]}}), encoding="utf-8")
        copied = []

        def boom(*_args, **_kwargs):
            raise AssertionError("network call")

        with (
            patch.object(briefing, "fetch_portfolio_block", side_effect=boom) as portfolio,
            patch.object(briefing, "fetch_snps_quote", side_effect=boom) as quote,
            patch.object(briefing, "load_technicals", side_effect=boom) as technicals,
            patch.object(market_data, "fetch_series", side_effect=boom) as series,
            patch.object(market_data.urllib.request, "urlopen", side_effect=boom) as urlopen,
            patch.object(briefing, "copy_to_clipboard",
                         side_effect=lambda text: copied.append(text) or True),
            patch("builtins.print"),
        ):
            self.assertEqual(briefing.main(["--instructions"]), 0)
        for mock in (portfolio, quote, technicals, series, urlopen):
            mock.assert_not_called()
        self.assertEqual(len(copied), 1)
        self.assertIn("Keep it short", copied[0])
        saved = (self.root / "prompts" / "channel_instructions.md").read_text(encoding="utf-8")
        self.assertEqual(saved, copied[0])


class CliModeTests(PacketTestCase):
    def run_main(self, argv):
        results = synthetic_results()
        total = sum(r["total_value"] for r in results)
        copied = []
        with (
            patch.object(briefing, "fetch_portfolio_block",
                         return_value=("block", total, 31, results, AS_OF)),
            patch.object(briefing, "save_portfolio_block"),
            patch.object(briefing, "load_technicals",
                         return_value=(stub_technicals(results), [])),
            patch.object(briefing, "copy_to_clipboard",
                         side_effect=lambda text: copied.append(text) or True),
            patch("builtins.print"),
        ):
            self.assertEqual(briefing.main(argv), 0)
        return copied[0]

    def test_default_copies_the_packet_only(self):
        text = self.run_main([])
        self.assertTrue(text.startswith("**Daily packet,"))
        self.assertNotIn("# Standing instructions", text)

    def test_full_copies_instructions_then_the_packet(self):
        text = self.run_main(["--full"])
        self.assertTrue(text.startswith("# Standing instructions for this channel"))
        head, separator, packet = text.partition("\n\n---\n\n")
        self.assertEqual(separator, "\n\n---\n\n")
        self.assertTrue(packet.startswith("**Daily packet,"))
        self.assertTrue((self.root / "prompts" / "daily_packet_latest.md").exists())


if __name__ == "__main__":
    unittest.main()
