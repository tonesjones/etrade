"""The daily packet and standing instructions, built from a synthetic book."""

import json
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import build_briefing_prompt as briefing
import market_data
from market_data import Quote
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


def quote(symbol, last=96.0, high=100.0, change=1.5, when=datetime(2026, 11, 4, 16, tzinfo=ET)):
    return Quote(symbol, last, change, high, date(2026, 3, 2), 70.0, 20.0, when)


def stub_quotes(results):
    symbols = {h["symbol"] for r in results for h in r["holdings"]} | set(MARKET)
    return {s: quote(s) for s in symbols}


class PacketTestCase(unittest.TestCase):
    def setUp(self):
        previous = set_active_policy(load_policy())
        self.addCleanup(set_active_policy, previous)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for target, value in (("BRIEFINGS_DIR", self.root / "briefings"),
                              ("OUT_DIR", self.root / "prompts"),
                              ("PROJECT_ROOT", self.root),  # no real .env
                              ("CONTEXT_PATH", self.root / "context.json"),
                              ("SETUP_LOTS_PATH", self.root / "setup_lots.json")):
            patcher = patch.object(briefing, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, value in (("load_manual_holdings", None),
                              ("fetch_history", ({}, [])), ("fetch_sectors", {}),
                              ("fetch_financials", ({}, []))):
            patcher = patch.object(briefing, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, results=None, quotes=None, problems=(), as_of=AS_OF):
        results = results or synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        quotes = stub_quotes(results) if quotes is None else quotes
        return briefing.build_briefing(
            holdings, accounts, total, as_of, "block", results,
            quotes=quotes, quote_problems=problems,
        )


class PacketBuildTests(PacketTestCase):
    def test_synthetic_book_fits_the_budget_and_fills_every_field(self):
        results = synthetic_results()
        packet = self.build(results).packet
        self.assertLess(len(packet), 8_000)
        for text in FORBIDDEN:
            self.assertNotIn(text, packet)
        self.assertNotIn("{", packet)
        self.assertNotIn("}", packet)
        for heading in ("## Act today", "## Ongoing", "## Holdings",
                        "## Cash to deploy", "## Market"):
            self.assertIn(heading, packet)
        self.assertNotIn("## Watchlist", packet)
        self.assertNotIn("## Stock plan", packet)
        self.assertNotIn("## Breakdowns", packet)
        self.assertTrue(packet.startswith("**Daily packet, 2026-11-05 09:30 EST."))
        self.assertIn("First packet: nothing to compare with.", packet)
        self.assertRegex(packet, r"\*\*Totals:\*\* E\*TRADE \$\d")
        self.assertIn("cash and equivalents $75,000", packet)
        self.assertNotIn("## Lots behind", packet)
        self.assertNotIn("stretched", packet)
        self.assertIn("- **Portfolio:** 0.0% from its tracked peak", packet)
        self.assertIn("- Brokerage …1111 (taxable): CASH $30,000 · SGOV $15,000", packet)
        self.assertIn("- Roth IRA …2222 (Roth): SGOV $20,000", packet)
        self.assertIn(
            "- **SPY:** $96.00, +1.5% on the day, -4.0% from its 52-week high "
            "($100.00 on 2026-03-02).", packet)
        for symbol in MARKET:
            self.assertIn(f"- **{symbol}:**", packet)
        self.assertNotIn("Quotes unavailable", packet)
        self.assertIn("| Day | From high |", packet)
        self.assertNotIn("RSI", packet)
        self.assertNotIn("200d", packet)
        self.assertEqual(len(re.findall(r"^\| T\d\d ", packet.split("## Lots")[0], re.M)), 20)
        row = next(line for line in packet.splitlines() if line.startswith("| T01 "))
        self.assertTrue(row.endswith("| +1.5% | -4% |"))

    def test_soft_breach_is_an_ongoing_line_not_an_alert(self):
        packet = self.build().packet
        act = packet.split("## Act today")[1].split("## Ongoing")[0]
        self.assertIn("_No alerts today._", act)
        self.assertNotIn("BIGX", act)
        ongoing = packet.split("## Ongoing")[1].split("## Holdings")[0]
        self.assertRegex(
            ongoing, r"- BIGX 1\d\.\d% is above the 15% soft limit \(since 2026-11-05\)\.")

    def test_a_name_accepted_in_the_context_file_has_no_soft_limit_line(self):
        (self.root / "context.json").write_text(
            json.dumps({"accept_above_soft_limit": [" bigx ", 7]}), encoding="utf-8")
        self.assertNotIn("soft limit", self.build().packet)
        self.assertIn("hard cap", self.build(synthetic_results(big=170_000.0)).packet)
        (self.root / "context.json").write_text(
            json.dumps({"accept_above_soft_limit": "BIGX"}), encoding="utf-8")
        self.assertIn("soft limit", self.build().packet)  # not a list: ignored

    def test_hard_cap_breach_is_a_new_alert_with_a_sell_line(self):
        packet = self.build(synthetic_results(big=170_000.0)).packet
        act = packet.split("## Act today")[1].split("## Holdings")[0]
        self.assertIn("- **NEW · BIGX:** BIGX", act)
        self.assertIn("hard cap", act)
        self.assertIn("Cheapest shares to sell first: taxable …1111 lot 2024-01-02", act)
        self.assertIn("| BIGX ", packet.split("## Lots behind")[1])
        self.assertNotIn("stretched", packet)

    def test_missing_quotes_give_one_line_and_the_build_continues(self):
        packet = self.build(quotes={}, problems=["ConnectionError"]).packet
        market = packet.split("## Market")[1]
        self.assertEqual(market.count("Quotes unavailable"), 1)
        self.assertIn("- Quotes unavailable: ConnectionError.", market)
        self.assertNotIn("**SPY:**", market)
        row = next(line for line in packet.splitlines() if line.startswith("| T01 "))
        self.assertTrue(row.endswith("| — | — |"))

    def test_a_stale_quote_shows_a_dash_in_the_table_and_a_note_in_market(self):
        results = synthetic_results()
        quotes = stub_quotes(results)
        old = datetime(2026, 10, 20, 16, tzinfo=ET)
        quotes["T01"] = quote("T01", when=old)
        quotes["SPY"] = quote("SPY", when=old)
        packet = self.build(results, quotes).packet
        row = next(line for line in packet.splitlines() if line.startswith("| T01 "))
        self.assertTrue(row.endswith("| — | — |"))
        self.assertIn("Stale: the quote is more than 4 days old.", packet)

    def test_a_failed_live_fetch_is_one_market_line_and_the_build_continues(self):
        results = synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        with patch.object(briefing, "fetch_quotes", return_value=({}, ["T01 to T20: HTTPError"])):
            packet = briefing.build_briefing(
                holdings, accounts, total, AS_OF, "block", results, live_build=True
            ).packet
        self.assertIn("- Quotes unavailable: T01 to T20: HTTPError.", packet)
        self.assertIn("## Holdings", packet)

    def test_a_live_build_fetches_one_set_of_quotes(self):
        results = synthetic_results()
        total = sum(r["total_value"] for r in results)
        holdings, accounts = briefing.consolidate(results, total)
        quotes = stub_quotes(results)
        with patch.object(briefing, "fetch_quotes", return_value=(quotes, [])) as fetch:
            briefing.build_briefing(holdings, accounts, total, AS_OF, "block", results,
                                    live_build=True)
        fetch.assert_called_once()
        asked = set(fetch.call_args.args[0])
        self.assertTrue({"T01", "BIGX", "SPY", "QQQ", "SMH"} <= asked)

    def test_build_reads_but_never_writes_alert_state(self):
        self.build()
        self.assertFalse((self.root / "briefings" / "alert_state.json").exists())
        self.assertFalse((self.root / "briefings").exists())

    def test_new_then_ongoing_across_two_saved_builds(self):
        results = synthetic_results(big=170_000.0)
        calm_results = synthetic_results()
        with patch.object(briefing, "save_portfolio_block"):
            first = self.build(results)
            briefing.save_briefing_result(first, "block", AS_OF)
            state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
            self.assertEqual(set(state["first_seen"]), {"hard_cap:BIGX"})
            same_day = self.build(results)
            self.assertIn("**NEW · BIGX:**", same_day.packet)  # same-day rebuild stays NEW
            next_day = AS_OF + timedelta(days=1)
            second = self.build(results, as_of=next_day)
            self.assertIn("- ongoing since 2026-11-05 · BIGX:", second.packet)
            self.assertNotIn("**NEW · BIGX:**", second.packet)
            self.assertNotIn("Cheapest shares", second.packet)
            self.assertIn("Compared with the packet from 2026-11-05.", second.packet)
            briefing.save_briefing_result(second, "block", next_day)
            calm = self.build(calm_results, as_of=next_day + timedelta(days=1))
            briefing.save_briefing_result(calm, "block", next_day + timedelta(days=1))
        state = json.loads((self.root / "briefings" / "alert_state.json").read_text())
        self.assertNotIn("hard_cap:BIGX", state["first_seen"])  # no longer present: dropped
        self.assertIn("soft_cap:BIGX", state["first_seen"])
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


class EarningsTests(PacketTestCase):
    TODAY = AS_OF.date()

    def lines(self, days, held=(), watched=()):
        quotes = {
            s: replace(quote(s), next_earnings=None if n is None else self.TODAY + timedelta(n))
            for s, n in days.items()
        }
        return briefing.format_earnings(
            quotes, set(held), set(watched), self.TODAY).splitlines()

    def test_names_are_grouped_by_date_inside_the_window(self):
        lines = self.lines(
            {"AAA": 7, "BBB": 7, "CCC": 0, "DDD": 1, "EEE": 14, "FFF": 15},
            held=["AAA", "CCC", "EEE", "FFF"], watched=["AAA", "BBB", "DDD"])
        self.assertEqual(lines, [
            "- 2026-11-05 (today): CCC (held)",
            "- 2026-11-06 (in 1 day): DDD (watchlist)",
            "- 2026-11-12 (in 7 days): AAA (held), BBB (watchlist)",
            "- 2026-11-19 (in 14 days): EEE (held)",
        ])

    def test_a_missing_or_past_date_is_left_out(self):
        lines = self.lines({"AAA": 30, "BBB": None, "CCC": -3}, held=["AAA", "BBB", "CCC"])
        self.assertEqual(lines, [])

    def test_no_dates_at_all_is_one_line_with_or_without_quotes(self):
        self.assertEqual(self.lines({"AAA": None, "BBB": None}, held=["AAA", "BBB"]),
                         ["- E*TRADE returned no coming earnings dates."])
        self.assertEqual(self.lines({}, held=["AAA"]),
                         ["- E*TRADE returned no coming earnings dates."])
        self.assertEqual(self.lines({}), [])
        self.assertEqual(self.lines({"SPY": None}), [])  # a market line, not a holding

    def test_the_section_reaches_the_packet(self):
        results = synthetic_results()
        quotes = stub_quotes(results)
        for symbol in quotes:
            quotes[symbol] = replace(quotes[symbol], next_earnings=date(2027, 2, 1))
        self.assertNotIn("## Earnings", self.build(results, quotes).packet)
        quotes["T01"] = replace(quotes["T01"], next_earnings=date(2026, 11, 10))
        packet = self.build(results, quotes).packet
        self.assertIn(
            "## Earnings in the next 14 days\n\n- 2026-11-10 (in 5 days): T01 (held)\n", packet)


class StockPlanSectionTests(PacketTestCase):
    def test_compact_section_and_lot_table_only_with_an_snps_alert(self):
        manual = {"total_shares": 100.0, "lots": [{
            "symbol": "SNPS", "acquired": "2023-02-28", "benefit_type": "ESPP",
            "shares": 100.0, "estimated_basis_per_share": 300.0}]}
        results = synthetic_results()
        results[0]["holdings"].append(position("SNPS", 40_000.0))
        big = synthetic_results()
        big[0]["holdings"].append(position("SNPS", 250_000.0))  # over the hard cap: an alert
        with patch.object(briefing, "load_manual_holdings", return_value=manual):
            quiet = self.build(results).packet
            hot = self.build(big).packet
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
        self.assertNotIn("I accept", text)
        text = briefing.render_instructions({"accept_above_soft_limit": ["bigx"]})
        self.assertIn("I accept BIGX above the soft limit for now", text)

    def test_a_limit_is_a_warning_on_an_idea_not_a_filter(self):
        text = briefing.render_instructions({"accept_above_soft_limit": ["BIGX"]})
        self.assertIn("My limits don't rule out an idea.", text)
        self.assertNotIn("Don't add AI-cycle exposure", text)
        self.assertIn("until it reaches the hard cap, unless you suggest buying more.", text)

    def test_instructions_say_a_setup_is_not_a_buy(self):
        text = briefing.render_instructions({})
        self.assertIn('`SETUP` means "check the THT chart", not "buy"', text)

    def test_instructions_flag_makes_no_network_call(self):
        (self.root / "context.json").write_text(
            json.dumps({"owner_profile": {"preferences": ["Keep it short"]}}), encoding="utf-8")
        copied = []

        def boom(*_args, **_kwargs):
            raise AssertionError("network call")

        with (
            patch.object(briefing, "fetch_portfolio_block", side_effect=boom) as portfolio,
            patch.object(briefing, "fetch_snps_quote", side_effect=boom) as quote,
            patch.object(briefing, "fetch_quotes", side_effect=boom) as quotes,
            patch.object(market_data, "get_market_api", side_effect=boom) as api,
            patch.object(briefing, "copy_to_clipboard",
                         side_effect=lambda text: copied.append(text) or True),
            patch("builtins.print"),
        ):
            self.assertEqual(briefing.main(["--instructions"]), 0)
        for mock in (portfolio, quote, quotes, api):
            mock.assert_not_called()
        self.assertEqual(len(copied), 1)
        self.assertIn("Keep it short", copied[0])
        saved = (self.root / "prompts" / "channel_instructions.md").read_text(encoding="utf-8")
        self.assertEqual(saved, copied[0])


class CliModeTests(PacketTestCase):
    def run_main(self, argv, results=None, copies=True, expected=0):
        results = results or synthetic_results()
        total = sum(r["total_value"] for r in results)
        copied = []
        with (
            patch.object(briefing, "fetch_portfolio_block",
                         return_value=("block", total, 31, results, AS_OF)),
            patch.object(briefing, "save_portfolio_block"),
            patch.object(briefing, "fetch_quotes",
                         return_value=(stub_quotes(results), [])),
            patch.object(briefing, "copy_to_clipboard",
                         side_effect=lambda text: copied.append(text) or copies),
            patch("builtins.print") as self.output,
        ):
            self.assertEqual(briefing.main(argv), expected)
        return copied[0] if copied else None

    def test_an_incomplete_packet_is_marked_and_leaves_no_snapshot(self):
        self.run_main([])
        saved = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        results = synthetic_results()
        results[1] = results[1] | {"holdings": [], "total_value": 0.0, "error": "HTTP 500"}
        with patch.object(briefing, "load_prior_observation", return_value=(
                briefing.observation_snapshot_dict(synthetic_results(), AS_OF), "")):
            text = self.run_main(["--allow-partial"], results)
        self.assertTrue(text.startswith("**INCOMPLETE DATA: do not size trades"))
        self.assertIn("Not loaded: Roth IRA (…2222).", text)
        self.assertNotIn("position gone", text)
        partial = self.root / "prompts" / "daily_packet_partial_2026-11-05.md"
        self.assertEqual(partial.read_text(encoding="utf-8"), text)
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(after, saved | {partial: partial.read_bytes()})

    def test_a_failed_copy_is_a_failed_run_that_names_the_file(self):
        for argv, name in (([], "daily_packet_2026-11-05.md"),
                           (["--full"], "channel_instructions.md"),
                           (["--instructions"], "channel_instructions.md")):
            with self.subTest(argv=argv):
                self.run_main(argv, copies=False, expected=briefing.COPY_FAILED)
                message = self.output.call_args.args[0]
                self.assertIn("Could not copy", message)
                self.assertIn(name, message)

    def test_a_broken_context_file_stops_the_run_before_any_request(self):
        for content in ('{"watchlist": ["WLA"],}', "[]"):
            for argv in ([], ["--instructions"]):
                with self.subTest(content=content, argv=argv):
                    (self.root / "context.json").write_text(content, encoding="utf-8")
                    with patch.object(briefing, "fetch_quotes") as fetch:
                        self.assertIsNone(self.run_main(argv, expected=1))
                    fetch.assert_not_called()
                    self.assertIn("context.json", self.output.call_args.args[0])
        self.assertFalse((self.root / "prompts").exists())

    def test_a_context_file_with_a_byte_order_mark_loads(self):
        (self.root / "context.json").write_text('{"watchlist": ["WLA"]}', encoding="utf-8-sig")
        self.assertIn("## Watchlist", self.run_main([]))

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
