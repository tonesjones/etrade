"""SEC results: parsing, period selection and failure handling, with no network access."""

import os
import unittest
import urllib.error
from datetime import date, timedelta
from unittest.mock import patch

import sec_financials as sec

TODAY = date(2026, 11, 5)
EMAIL = "owner@example.com"
CONTRACT = "RevenueFromContractWithCustomerExcludingAssessedTax"


def fact(end, value, days=364, form="10-K", accn="annual", filed="2026-02-01"):
    end = date.fromisoformat(end)
    return {"start": (end - timedelta(days)).isoformat(), "end": end.isoformat(),
            "val": value, "form": form, "accn": accn, "filed": filed}


def quarter(end, value, days=91):
    return fact(end, value, days, "10-Q", "quarterly", "2026-10-30")


def tag(*facts, unit="USD"):
    return {"units": {unit: list(facts)}}


def payload(taxonomy="us-gaap", **tags):
    return {"facts": {taxonomy: tags}}


def years(*values, last=2025, scale=1e9):
    first = last - len(values) + 1
    return [fact(f"{first + i}-12-31", v * scale) for i, v in enumerate(values)]


class ParseTests(unittest.TestCase):
    def test_years_margins_and_the_newer_quarter(self):
        data = sec.parse_facts(payload(
            Revenues=tag(*years(5, 8, 10), quarter("2025-09-30", 2e9),
                         quarter("2026-09-30", 3e9), quarter("2026-09-30", 9e9, 272)),
            GrossProfit=tag(*years(3, 4, 6)),
            OperatingIncomeLoss=tag(*years(-1, 2, 3), quarter("2025-09-30", 2e8),
                                    quarter("2026-09-30", 6e8)),
        ), TODAY)
        self.assertEqual(data.years[-1], sec.Results(date(2025, 12, 31), 10e9, 60.0, 30.0, None))
        self.assertEqual(sec.format_financials(data), [
            "  - Fiscal years ended 2023-12 to 2025-12 (USD): revenue 5.0B → 8.0B → 10.0B; "
            "gross margin 60% → 50% → 60%; operating margin -20% → 25% → 30%.",
            "  - Quarter ended 2026-09-30: revenue 3.0B, +50% on the year-ago quarter; "
            "operating margin 20% (was 10%).",
        ])

    def test_every_year_comes_from_the_latest_annual_report(self):
        """After a spin-off, the new report restates its years and older ones keep the old scope."""
        old = [f | {"accn": "older", "filed": "2025-02-01"} for f in years(18, 12, 13, last=2024)]
        data = sec.parse_facts(payload(Revenues=tag(*old, *years(6, 6, 9))), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [6, 6, 9])

    def test_a_later_proxy_statement_or_interim_report_is_not_an_annual_report(self):
        proxy = fact("2025-12-31", 3e6, form="DEF 14A", accn="proxy", filed="2026-04-01")
        trailing = fact("2026-09-30", 11e9, form="10-Q", accn="quarterly", filed="2026-10-30")
        data = sec.parse_facts(payload(
            Revenues=tag(*years(8, 10), trailing, quarter("2025-09-30", 2e9),
                         quarter("2026-09-30", 3e9)),
            NetIncomeLoss=tag(*years(1, 3), proxy)), TODAY)
        self.assertEqual([y.net_margin for y in data.years], [12.5, 30.0])
        self.assertEqual(data.quarter.end, date(2026, 9, 30))

    def test_an_amended_report_replaces_the_original(self):
        amended = fact("2025-12-31", 9e9, form="10-K/A", accn="amended", filed="2026-08-01")
        data = sec.parse_facts(payload(Revenues=tag(*years(8, 10), amended)), TODAY)
        self.assertEqual([y.revenue for y in data.years], [9e9])

    def test_a_total_beats_contract_revenue(self):
        for total in ("RevenuesNetOfInterestExpense", "Revenues",
                      "RegulatedAndUnregulatedOperatingRevenue"):
            with self.subTest(total=total):
                data = sec.parse_facts(payload(**{
                    CONTRACT: tag(*years(1, 1)), total: tag(*years(3, 4))}), TODAY)
                self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])

    def test_a_lender_with_only_contract_revenue_has_no_usable_total(self):
        with self.assertRaises(LookupError):
            sec.parse_facts(payload(**{
                CONTRACT: tag(*years(1, 1)), "NoninterestIncome": tag(*years(2, 2))}), TODAY)

    def test_contract_revenue_below_an_unlisted_total_is_not_used(self):
        contract = tag(*years(3, 4))
        with self.assertRaises(LookupError):
            sec.parse_facts(payload(**{
                CONTRACT: contract, "SomeIndustryOperatingRevenue": tag(*years(4, 5))}), TODAY)
        for harmless in ("CostOfRevenue", "IncreaseDecreaseInDeferredRevenue",
                         "BusinessAcquisitionsProFormaRevenue"):
            with self.subTest(harmless=harmless):
                data = sec.parse_facts(payload(**{
                    CONTRACT: contract, harmless: tag(*years(4, 5))}), TODAY)
                self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])

    def test_a_zero_never_hides_revenue_in_another_tag(self):
        zero = fact("2025-12-31", 0)
        data = sec.parse_facts(payload(**{
            "Revenues": tag(*years(3, last=2024), zero), CONTRACT: tag(*years(3, 4))}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])

    def test_years_before_a_gap_are_left_out(self):
        first, _gap, *rest = years(1, 2, 3, 4)
        data = sec.parse_facts(payload(Revenues=tag(first, *rest)), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])

    def test_an_ifrs_filer_keeps_its_main_currency(self):
        revenue = tag(*years(100, 200), unit="TWD")
        revenue["units"]["USD"] = years(6)
        data = sec.parse_facts(payload(
            "ifrs-full", Revenue=revenue,
            ProfitLossFromOperatingActivities=tag(*years(40, 90), unit="TWD")), TODAY)
        self.assertEqual((data.currency, len(data.years)), ("TWD", 2))
        self.assertEqual(data.years[-1].operating_margin, 45.0)
        self.assertIsNone(data.quarter)

    def test_a_quarter_older_than_the_last_year_is_left_out(self):
        data = sec.parse_facts(payload(Revenues=tag(
            *years(10), quarter("2025-09-30", 3e9), quarter("2024-09-30", 2e9))), TODAY)
        self.assertIsNone(data.quarter)
        self.assertEqual(len(sec.format_financials(data)), 1)

    def test_empty_fields_in_one_fact_are_tolerated(self):
        broken = [fact("2024-12-31", 1e9) | {"start": None},
                  fact("2025-12-31", 5e9) | {"filed": None},
                  fact("2025-12-31", 7e9) | {"form": None}]
        data = sec.parse_facts(payload(Revenues=tag(*broken, *years(4, 5))), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [4, 5])

    def test_nothing_current_is_an_error(self):
        for bad in (payload(), payload(Revenues=tag(*years(5, last=2023))),
                    payload(Revenues=tag(fact("2025-12-31", 0)))):
            with self.subTest(bad=bad), self.assertRaises(LookupError):
                sec.parse_facts(bad, TODAY)


class FetchTests(unittest.TestCase):
    LIST = {"0": {"cik_str": 7, "ticker": "WLA"}, "1": {"cik_str": 8, "ticker": "BRK-B"}}

    def fetch(self, symbols, *replies, email=EMAIL):
        with (patch.dict(os.environ, {sec.EMAIL_KEY: email}),
              patch.object(sec, "_get_json", side_effect=list(replies)) as self.get):
            return sec.fetch_financials(symbols, TODAY)

    def test_no_request_without_an_address_or_a_name(self):
        self.assertEqual(self.fetch(["WLA"], email=" "), ({}, []))
        self.get.assert_not_called()
        self.assertEqual(self.fetch([]), ({}, []))
        self.get.assert_not_called()

    def test_company_number_lookup_and_unknown_names(self):
        good = payload(Revenues=tag(*years(5)))
        found, problems = self.fetch(["WLA", "BRK.B", "ZZZ"], self.LIST, good, good)
        self.assertEqual(sorted(s for s in found if found[s]), ["BRK.B", "WLA"])
        self.assertIsNone(found["ZZZ"])  # a later try won't help
        self.assertEqual(problems, ["ZZZ: not in the SEC company list"])
        self.assertTrue(self.get.call_args_list[1].args[0].endswith("CIK0000000008.json"))

    def test_failures_are_reported_without_the_address(self):
        missing = urllib.error.HTTPError(f"https://x/{EMAIL}", 503, EMAIL, None, None)
        found, problems = self.fetch(["BRK.B", "WLA"], self.LIST, missing, {"facts": {}})
        self.assertEqual(found, {"WLA": None})  # BRK.B is left out, so it's tried again
        self.assertEqual(problems, ["BRK.B: HTTPError 503", "WLA: no usable annual revenue"])
        self.assertEqual(self.fetch(["WLA"], TimeoutError(EMAIL)),
                         ({}, ["company list: TimeoutError"]))

    def test_a_404_means_no_figures_and_never_stops_the_rest(self):
        names = ["AA", "BB", "CC", "DD"]
        listed = {str(i): {"cik_str": i, "ticker": n} for i, n in enumerate(names)}
        gone = [urllib.error.HTTPError("https://x", 404, "", None, None) for _ in range(3)]
        found, problems = self.fetch(names, listed, *gone, payload(Revenues=tag(*years(5))))
        self.assertEqual([bool(found[n]) for n in names], [False, False, False, True])
        self.assertEqual(problems[0], "AA: no figures in the SEC's data")

    def test_three_failed_requests_in_a_row_stop_the_rest(self):
        names = ["AA", "BB", "CC", "DD"]
        listed = {str(i): {"cik_str": i, "ticker": n} for i, n in enumerate(names)}
        _found, problems = self.fetch(names, listed, *[TimeoutError()] * 3)
        self.assertEqual(problems[-1], "1 more names not tried")

    def test_the_request_names_the_contact(self):
        with patch.object(sec.urllib.request, "urlopen", side_effect=OSError) as opened:
            with self.assertRaises(OSError):
                sec._get_json(sec.TICKERS_URL, EMAIL)
        self.assertIn(EMAIL, opened.call_args.args[0].get_header("User-agent"))


if __name__ == "__main__":
    unittest.main()
