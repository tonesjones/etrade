"""Regressions for issues found in the final review of the reply contract."""

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import build_briefing_prompt as briefing
import get_portfolio as portfolio
from briefing_formatting import fmt_qty

ET = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 9, 18, 16, 0, tzinfo=ET)


def _account(label, bucket, holdings, total):
    return {"label": label, "tax_bucket": bucket, "holdings": holdings, "total_value": total}


class ExactQuantityTests(unittest.TestCase):
    def test_lot_quantities_are_exact(self):
        self.assertEqual(fmt_qty(2.3456), "2.3456")
        self.assertEqual(fmt_qty(12_345.0), "12,345")
        self.assertEqual(fmt_qty(0.123456789), "0.123457")

    def test_focus_lot_table_shows_exact_quantity(self):
        lot = {"qty": 2.3456, "total_cost": 200.0, "total_gain": 34.56,
               "acquired": datetime(2025, 1, 2, tzinfo=ET), "term_code": None}
        results = [_account("Brokerage (…1111)", "taxable", [
            {"symbol": "AAA", "quantity": 2.3456, "lots": [lot]}], 300.0)]
        table = briefing.format_focus_lots(results, ["AAA"], AS_OF)
        self.assertIn("| 2.3456 |", table)


class AccountNameFallbackTests(unittest.TestCase):
    def test_underscored_and_restored_markers(self):
        bucket = portfolio.tax_bucket_from_account
        with self.assertLogs("get_portfolio", level="WARNING") as logs:
            self.assertEqual(bucket({"accountType": "X", "accountName": "ROTH_IRA"}), "roth")
            self.assertEqual(
                bucket({"accountType": "BENEFICIARY_SEP", "accountDesc": "SEP Plan"}),
                "traditional",
            )
            self.assertEqual(bucket({"accountType": "X", "accountDesc": "Coverdell ESA"}),
                             "traditional")
            self.assertEqual(
                bucket({"accountType": "PRIME", "accountDesc": "Sept Savings Brokerage"}),
                "taxable",
            )
        self.assertTrue(all("Unrecognized" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
