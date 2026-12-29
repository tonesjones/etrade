"""The single-ticker Band + BX check, with no network access."""

import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, time, timedelta
from io import StringIO
from unittest.mock import patch

import bx_check
from market_calendar import ET, is_trading_day

TUESDAY = datetime(2026, 12, 29, tzinfo=ET)


def payload(days, price=150.0, at=time(16, 0)):
    """A Yahoo chart reply: a steady rise over ``days`` sessions that ends on TUESDAY."""
    sessions, day = [], TUESDAY.date()
    while len(sessions) < days:
        if is_trading_day(day):
            sessions.append(day)
        day -= timedelta(days=1)
    sessions.reverse()
    closes = [100.0 + i * 0.1 for i in range(days)]
    return {"chart": {"result": [{
        "meta": {
            "longName": "Example Corp.", "fullExchangeName": "NasdaqGS", "currency": "USD",
            "regularMarketPrice": price, "fiftyTwoWeekHigh": 200.0, "fiftyTwoWeekLow": 90.0,
            "regularMarketTime": datetime.combine(TUESDAY.date(), at, ET).timestamp(),
        },
        "timestamp": [datetime.combine(d, time(9, 30), ET).timestamp() for d in sessions],
        "indicators": {"quote": [{"high": [c + 1 for c in closes], "close": closes}]},
    }]}}


class ReportTests(unittest.TestCase):
    def test_after_the_close_it_grades_the_official_close(self):
        text = bx_check.report(payload(200), "AAA", TUESDAY.replace(hour=17))
        self.assertIn("AAA: Example Corp., NasdaqGS, USD", text)
        self.assertIn("-25.0% from the high", text)
        self.assertIn("Basis: 2026-12-29, completed close.", text)
        self.assertIn("Grade: SKIP.", text)  # a steady rise holds RSI level with its average
        self.assertIn("Confirm on the THT chart", text)

    def test_during_the_session_it_grades_the_live_price(self):
        now = TUESDAY.replace(hour=11)
        text = bx_check.report(payload(200, price=50.0, at=time(11, 0)), "AAA", now)
        self.assertIn("today's price so far", text)
        self.assertIn("Grade: NO SETUP.", text)

    def test_a_new_listing_gets_no_weekly_reading(self):
        text = bx_check.report(payload(40), "AAA", TUESDAY.replace(hour=17))
        self.assertIn("Grade: NO GRADE. Next trigger: needs more weekly history.", text)
        self.assertIn("Weekly BX: too new to read", text)

    def test_a_one_day_old_listing_has_no_band(self):
        text = bx_check.report(payload(1), "AAA", TUESDAY.replace(hour=17))
        self.assertIn("Daily band: too new to read.", text)
        self.assertNotIn("From the daily middle", text)


class MainTests(unittest.TestCase):
    def test_a_failed_request_says_so_without_the_url(self):
        error = urllib.error.HTTPError("https://example.test/x", 404, "no", {}, None)
        self.addCleanup(error.close)
        with patch.object(bx_check.ph, "_get_json", side_effect=error):
            with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
                self.assertEqual(bx_check.main(["zzz"]), 1)
        self.assertEqual(err.getvalue(), "ZZZ: no price history (HTTPError 404)\n")
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
