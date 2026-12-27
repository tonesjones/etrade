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


def fact(end, value, days=364, filed="2026-02-01"):
    end = date.fromisoformat(end)
    return {"start": (end - timedelta(days)).isoformat(), "end": end.isoformat(),
            "val": value, "filed": filed}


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
            Revenues=tag(*years(1, 2, 4, 5, 8, 10), fact("2025-09-30", 2e9, 91),
                         fact("2026-09-30", 3e9, 91), fact("2026-09-30", 9e9, 272)),
            GrossProfit=tag(*years(1, 1, 2, 3, 4, 6)),
            OperatingIncomeLoss=tag(*years(-1, 0, 1, 1, 2, 3), fact("2025-09-30", 2e8, 91),
                                    fact("2026-09-30", 6e8, 91)),
        ), TODAY)
        self.assertEqual(data.currency, "USD")
        self.assertEqual([y.revenue / 1e9 for y in data.years], [2, 4, 5, 8, 10])
        self.assertEqual(data.years[-1], sec.Results(date(2025, 12, 31), 10e9, 60.0, 30.0, None))
        self.assertEqual((data.quarter.revenue, data.year_ago.revenue), (3e9, 2e9))
        self.assertEqual(sec.format_financials(data), [
            "  - Fiscal years ended 2021-12 to 2025-12 (USD): revenue 2.0B → 4.0B → 5.0B → 8.0B "
            "→ 10.0B; gross margin 50% → 50% → 60% → 50% → 60%; "
            "operating margin 0% → 25% → 20% → 25% → 30%.",
            "  - Quarter ended 2026-09-30: revenue 3.0B, +50% on the year-ago quarter; "
            "operating margin 20% (was 10%).",
        ])

    def test_a_restated_year_uses_the_latest_filing(self):
        data = sec.parse_facts(payload(Revenues=tag(
            fact("2025-12-31", 9e9, filed="2026-08-01"), fact("2025-12-31", 10e9))), TODAY)
        self.assertEqual([y.revenue for y in data.years], [9e9])

    def test_the_newest_tag_wins_and_disagreeing_tags_are_not_spliced(self):
        data = sec.parse_facts(payload(**{
            "Revenues": tag(*years(5, 6, last=2020)), CONTRACT: tag(*years(3, 4))}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])
        both = sec.parse_facts(payload(**{
            "Revenues": tag(*years(5)), CONTRACT: tag(*years(3, 4))}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in both.years], [5])  # the total comes first

    def test_an_agreeing_tag_fills_a_gap(self):
        all_years = years(1, 2, 3, 4, 5)
        data = sec.parse_facts(payload(**{
            "Revenues": tag(all_years[0], *all_years[2:]), CONTRACT: tag(*all_years[1:4])}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [1, 2, 3, 4, 5])

    def test_years_before_an_unfilled_gap_are_left_out(self):
        all_years = years(1, 2, 3, 4, 5)
        data = sec.parse_facts(payload(Revenues=tag(all_years[0], *all_years[2:])), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4, 5])

    def test_a_filer_that_changed_currency_uses_the_new_one(self):
        revenue = tag(*years(5, 6, 7, last=2023), unit="RUB")
        revenue["units"]["USD"] = years(1, 2)
        data = sec.parse_facts(payload(Revenues=revenue), TODAY)
        self.assertEqual((data.currency, len(data.years)), ("USD", 2))

    def test_a_trailing_twelve_months_is_not_a_fiscal_year(self):
        quarters = [fact("2025-09-30", 2e9, 91), fact("2026-09-30", 3e9, 91)]
        trailing = fact("2026-09-30", 11e9) | {"form": "10-Q"}
        data = sec.parse_facts(
            payload(Revenues=tag(*years(8, 10), *quarters, trailing)), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [8, 10])
        self.assertEqual(data.quarter.end, date(2026, 9, 30))

    def test_a_zero_never_hides_revenue_in_another_tag_or_currency(self):
        zero = fact("2025-12-31", 0)
        data = sec.parse_facts(payload(**{
            "Revenues": tag(*years(3, last=2024), zero), CONTRACT: tag(*years(3, 4))}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [3, 4])
        revenue = tag(*years(3, 4, last=2025), unit="EUR")
        revenue["units"]["USD"] = [fact("2026-06-30", 0)]
        self.assertEqual(sec.parse_facts(payload(Revenues=revenue), TODAY).currency, "EUR")

    def test_a_third_tag_must_agree_with_the_filled_series(self):
        data = sec.parse_facts(payload(**{
            "Revenues": tag(*years(5)), CONTRACT: tag(*years(4, 5)),
            "Revenue": tag(*years(1, 9, 5))}), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [4, 5])

    def test_empty_dates_in_one_fact_are_tolerated(self):
        broken = [fact("2024-12-31", 1e9) | {"start": None},
                  fact("2025-12-31", 5e9) | {"filed": None}]
        data = sec.parse_facts(payload(Revenues=tag(*broken, *years(4, 5))), TODAY)
        self.assertEqual([y.revenue / 1e9 for y in data.years], [4, 5])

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
            *years(10), fact("2025-09-30", 3e9, 91), fact("2024-09-30", 2e9, 91))), TODAY)
        self.assertIsNone(data.quarter)
        self.assertEqual(len(sec.format_financials(data)), 1)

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
        missing = urllib.error.HTTPError(f"https://x/{EMAIL}", 404, EMAIL, None, None)
        found, problems = self.fetch(["BRK.B", "WLA"], self.LIST, missing, {"facts": {}})
        self.assertEqual(found, {"WLA": None})  # BRK.B is left out, so it's tried again
        self.assertEqual(problems, ["BRK.B: HTTPError 404", "WLA: no usable annual revenue"])
        self.assertEqual(self.fetch(["WLA"], TimeoutError(EMAIL)),
                         ({}, ["company list: TimeoutError"]))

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
