"""E*TRADE quotes: parsing, batching and failure handling, with no network access."""

import unittest
from datetime import date, datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import market_data as md

ET = ZoneInfo("America/New_York")
TODAY = date(2026, 11, 5)
EPOCH_HIGH = 1_770_000_000  # 2026-02-02 in US Eastern
EPOCH_NOW = 1_793_000_000  # 2026-10-26 in US Eastern


def item(symbol, last=84.0, high=123.45, pe=18.2, change=1.48, low=80.0, when=EPOCH_NOW):
    return {
        "Product": {"symbol": symbol, "securityType": "EQ"},
        "dateTime": "19:59:58 EST 12-17-2026",
        "dateTimeUTC": when,
        "All": {
            "lastTrade": last, "previousClose": 82.8, "changeClosePercentage": change,
            "high52": high, "low52": low, "week52HiDate": EPOCH_HIGH,
            "week52LowDate": EPOCH_HIGH, "pe": pe, "eps": 4.6,
        },
    }


def response(*items, messages=None):
    body = {"QuoteData": list(items)}
    if messages:
        body["Messages"] = {"Message": [{"description": m, "code": 1002, "type": "WARN"}
                                        for m in messages]}
    return {"QuoteResponse": body}


def api_returning(*replies):
    api = Mock()
    api.get_quote.side_effect = list(replies)
    return api


class ParseTests(unittest.TestCase):
    def test_multi_symbol_response(self):
        api = api_returning(response(item("AAA"), item("BBB", pe=0, last=100.0, high=125.0)))
        quotes, problems = md.fetch_quotes(["AAA", "BBB"], api)
        self.assertEqual(problems, [])
        a, b = quotes["AAA"], quotes["BBB"]
        self.assertEqual((a.last, a.change_pct, a.high52, a.low52, a.pe),
                         (84.0, 1.48, 123.45, 80.0, 18.2))
        self.assertAlmostEqual(a.from_52w_high, (84.0 / 123.45 - 1) * 100)
        self.assertIsNone(b.pe)  # 0 means missing, as for an ETF
        self.assertAlmostEqual(b.from_52w_high, -20.0)
        self.assertEqual(a.high52_date, datetime.fromtimestamp(EPOCH_HIGH, tz=ET).date())
        self.assertEqual(a.as_of, datetime.fromtimestamp(EPOCH_NOW, tz=ET))
        api.get_quote.assert_called_once_with(
            ["AAA", "BBB"], detail_flag="all", require_earnings_date=True, resp_format="json")

    def test_single_quote_dict_and_missing_optional_fields(self):
        bare = item("AAA")
        for key in ("pe", "low52", "week52HiDate", "changeClosePercentage"):
            del bare["All"][key]
        quotes, problems = md.fetch_quotes(["AAA"], api_returning(
            {"QuoteResponse": {"QuoteData": bare}}))
        quote = quotes["AAA"]
        self.assertEqual(problems, [])
        self.assertEqual((quote.pe, quote.low52, quote.high52_date, quote.change_pct),
                         (None, None, None, None))

    def test_next_earnings_date(self):
        cases = {"11/12/2026": date(2026, 11, 12), EPOCH_NOW: date(2026, 10, 26),
                 1_794_441_600: date(2026, 11, 12),  # midnight UTC
                 1_794_441_600_000: date(2026, 11, 12),
                 "": None, None: None, 0: None, "soon": None, "inf": None, 1e15: None}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                one = item("AAA")
                one["All"]["nextEarningDate"] = raw
                quotes, _ = md.fetch_quotes(["AAA"], api_returning(response(one)))
                self.assertEqual(quotes["AAA"].next_earnings, expected)

    def test_an_impossible_high_date_does_not_stop_the_build(self):
        one = item("AAA")
        one["All"]["week52HiDate"] = 1e15
        quotes, problems = md.fetch_quotes(["AAA"], api_returning(response(one)))
        self.assertEqual((quotes["AAA"].high52_date, problems), (None, []))

    def test_bad_symbol_message_becomes_a_problem(self):
        api = api_returning(response(item("AAA"), messages=["Invalid symbol ZZZZ"]))
        quotes, problems = md.fetch_quotes(["AAA", "ZZZZ"], api)
        self.assertEqual(list(quotes), ["AAA"])
        self.assertEqual(problems, ["E*TRADE: Invalid symbol ZZZZ"])

    def test_missing_symbol_without_message_and_unusable_quote(self):
        broken = item("BBB", last=0)
        quotes, problems = md.fetch_quotes(["AAA", "BBB"], api_returning(response(broken)))
        self.assertEqual(quotes, {})
        self.assertEqual(problems, ["AAA: no quote", "BBB: no quote"])


class FetchTests(unittest.TestCase):
    def test_batches_of_25(self):
        symbols = [f"S{i:02d}" for i in range(60)]

        def reply(batch, **_kwargs):
            return response(*(item(s) for s in batch))

        api = Mock()
        api.get_quote.side_effect = reply
        quotes, problems = md.fetch_quotes(symbols, api)
        self.assertEqual([len(c.args[0]) for c in api.get_quote.call_args_list], [25, 25, 10])
        self.assertEqual((len(quotes), problems), (60, []))

    def test_failed_batch_is_a_problem_and_other_batches_still_load(self):
        symbols = [f"S{i:02d}" for i in range(30)]
        api = Mock()
        api.get_quote.side_effect = [RuntimeError("secret-token-text"),
                                     response(item("S25"), item("S26"), item("S27"),
                                              item("S28"), item("S29"))]
        quotes, problems = md.fetch_quotes(symbols, api)
        self.assertEqual(sorted(quotes), ["S25", "S26", "S27", "S28", "S29"])
        self.assertEqual(problems, ["S00 to S24: RuntimeError"])

    def test_cash_and_spaced_symbols_are_skipped_and_duplicates_merged(self):
        api = api_returning(response(item("AAA")))
        quotes, _ = md.fetch_quotes(["aaa", "AAA", "CASH", "SGOV", "AAA 261218C00100000", ""], api)
        api.get_quote.assert_called_once_with(
            ["AAA"], detail_flag="all", require_earnings_date=True, resp_format="json")
        self.assertEqual(list(quotes), ["AAA"])
        api = Mock()
        self.assertEqual(md.fetch_quotes(["CASH", "XYZ 1"], api), ({}, []))
        api.get_quote.assert_not_called()

    def test_client_failure_is_reported_not_raised(self):
        with patch.object(md, "get_market_api", side_effect=RuntimeError("no keys")):
            quotes, problems = md.fetch_quotes(["AAA"])
        self.assertEqual((quotes, problems), ({}, ["quote client: RuntimeError"]))


class StaleTests(unittest.TestCase):
    def test_four_day_rule(self):
        quote = md.Quote("AAA", 1.0, None, 2.0, None, None, None,
                         datetime(2026, 11, 1, 16, tzinfo=ET))
        self.assertFalse(md.is_stale(quote, date(2026, 11, 5)))
        self.assertTrue(md.is_stale(quote, date(2026, 11, 6)))


if __name__ == "__main__":
    unittest.main()
