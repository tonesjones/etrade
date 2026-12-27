"""Behavioral coverage for the October 2026 audited workflow improvements."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import build_briefing_prompt as briefing
import get_portfolio as portfolio

ET = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 10, 21, 9, 30, tzinfo=ET)


def manual_document() -> str:
    return """# Manual Synopsys stock-plan holdings

| Symbol | Acquired | Benefit type | Shares | Estimated basis/share | Gains status |
|---|---|---|---:|---:|---|
| SNPS | 2023-02-28 | ESPP | 35 | $332.49 | Long term |
| SNPS | 2023-08-31 | ESPP | 35 | $332.49 | Long term |
| SNPS | 2023-09-15 | Restricted stock | 6 | $451.93 | Long term |
| SNPS | 2023-09-15 | Restricted stock | 58 | $451.93 | Long term |
| SNPS | 2024-08-30 | ESPP | 35 | $332.49 | Long term |

Total: 169 shares.

## Dated reference quote

The owner supplied SNPS $472.59 on October 1, 2026. Historical reference only.
"""


def api_results(*holdings):
    return [{
        "label": "Brokerage (…1111)",
        "tax_bucket": "taxable",
        "holdings": list(holdings),
        "total_value": sum(h["market_value"] for h in holdings),
    }]


def holding(symbol, quantity, price, lots=None):
    return {
        "symbol": symbol,
        "quantity": quantity,
        "price": price,
        "market_value": quantity * price,
        "total_cost": quantity * price,
        "total_gain": 0.0,
        "lots": lots or [],
    }


class ManualSupplementTests(unittest.TestCase):
    def test_five_lots_and_combined_denominator_when_current_price_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.md"
            path.write_text(manual_document(), encoding="utf-8")
            manual = briefing.load_manual_holdings(path)
        self.assertEqual([lot["shares"] for lot in manual["lots"]], [35, 35, 6, 58, 35])
        self.assertEqual(manual["total_shares"], 169)

        results = api_results(holding("SNPS", 10, 500), holding("CASH", 1000, 1))
        text, identity = briefing.format_manual_supplement(manual, results, 6000, AS_OF)
        self.assertIn("169", text)
        self.assertIn("$84,500", text)
        self.assertIn("$90,500", text)
        self.assertIn("98.9%", text)
        self.assertIn("unverified", text.lower())
        self.assertEqual(identity["price"], 500)
        self.assertEqual(identity["price_as_of"], AS_OF.isoformat())
        self.assertNotIn("| Acquired |", text)
        with_lots, _ = briefing.format_manual_supplement(
            manual, results, 6000, AS_OF, with_lots=True
        )
        self.assertIn("| 2023-09-15 | Restricted stock | 58 |", with_lots)
        self.assertLessEqual(len(text.splitlines()), 3)
        self.assertEqual(briefing.format_manual_supplement(None, results, 6000, AS_OF)[0], "")

    def test_missing_current_price_marks_combined_exposure_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.md"
            path.write_text(manual_document(), encoding="utf-8")
            manual = briefing.load_manual_holdings(path)
        text, identity = briefing.format_manual_supplement(
            manual, api_results(holding("CASH", 1000, 1)), 1000, AS_OF
        )
        self.assertIn("combined exposure incomplete", text.lower())
        self.assertIn("no current snps price", text.lower())
        self.assertNotIn("$472.59", text)
        self.assertIsNone(identity["price"])

    def test_exact_api_coverage_prevents_double_counting(self):
        lots = [
            {"qty": 35, "acquired": datetime(2023, 2, 28, tzinfo=ET)},
            {"qty": 35, "acquired": datetime(2023, 8, 31, tzinfo=ET)},
            {"qty": 6, "acquired": datetime(2023, 9, 15, tzinfo=ET)},
            {"qty": 58, "acquired": datetime(2023, 9, 15, tzinfo=ET)},
            {"qty": 35, "acquired": datetime(2024, 8, 30, tzinfo=ET)},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.md"
            path.write_text(manual_document(), encoding="utf-8")
            manual = briefing.load_manual_holdings(path)
        text, identity = briefing.format_manual_supplement(
            manual, api_results(holding("SNPS", 169, 500, lots)), 84_500, AS_OF
        )
        self.assertIn("already covered", text.lower())
        self.assertEqual(identity["coverage"], "api")
        self.assertNotIn("$169,000", text)

    def test_market_quote_read_uses_market_client_and_retry(self):
        response = {"QuoteResponse": {"quoteData": [{
            "dateTimeUTC": 1792593000,
            "all": {"lastTrade": 501.25},
        }]}}
        market = Mock()
        market.get_quote.return_value = response
        with (patch.object(portfolio, "_credentials", return_value={
                  "consumer_key": "key", "consumer_secret": "secret",
                  "access_token": "token", "access_token_secret": "token-secret",
                  "dev": False,
              }),
              patch.object(portfolio, "check_auth_date") as auth_check,
              patch.object(portfolio.pyetrade, "ETradeMarket", return_value=market) as market_ctor,
              patch.object(portfolio, "_retry_read", side_effect=lambda call: call()) as retry):
            price, timestamp = portfolio.fetch_snps_quote()
        market_ctor.assert_called_once_with("key", "secret", "token", "token-secret", dev=False)
        auth_check.assert_called_once_with()
        market.get_quote.assert_called_once_with(["SNPS"], resp_format="json")
        retry.assert_called_once()
        self.assertEqual(price, 501.25)
        self.assertEqual(timestamp, datetime.fromtimestamp(1792593000, tz=ET))

    def test_quote_parser_accepts_single_quote_data_and_rejects_invalid_values(self):
        parsed = portfolio.parse_snps_quote({"QuoteResponse": {"quoteData": {
            "dateTime": "2026-10-21T09:30:00-04:00",
            "intraday": {"lastTrade": "501.25"},
        }}})
        self.assertEqual(parsed, (501.25, AS_OF))
        legacy_time = datetime(2026, 10, 21, 15, 17, tzinfo=ET)
        parsed = portfolio.parse_snps_quote({"QuoteResponse": {"quoteData": {
            "dateTime": "15:17:00 EDT 10-21-2026",
            "fundamental": {"lastTrade": 502},
        }}})
        self.assertEqual(parsed, (502.0, legacy_time))
        for data in (
            {"QuoteResponse": {"quoteData": {"dateTimeUTC": 1792593000,
                                                "all": {"lastTrade": 0}}}},
            {"QuoteResponse": {"quoteData": {"dateTime": "bad-date",
                                                "fundamental": {"lastTrade": 501}}}},
            {"QuoteResponse": {"quoteData": {"dateTime": "2026-10-21",
                                                "all": {"lastTrade": 501}}}},
            {"QuoteResponse": {"quoteData": {"all": {"lastTrade": 501}}}},
        ):
            with self.assertRaises(portfolio.PortfolioDataError):
                portfolio.parse_snps_quote(data)

    def _build_with_quote(self, results=None, quote_result=None, quote_error=None,
                          live_build=True):
        holdings = [holding("CASH", 1000, 1) | {"weight": 100}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            patches = [
                patch.object(briefing, "BRIEFINGS_DIR", root / "briefings"),
                patch.object(briefing, "OUT_DIR", root / "prompts"),
                patch.object(briefing, "CONTEXT_PATH", root / "context.json"),
                patch.object(briefing, "SETUP_LOTS_PATH", root / "lots.json"),
                patch.object(briefing, "load_manual_holdings", return_value={
                    "lots": [{"symbol": "SNPS", "acquired": "2024-01-01",
                              "benefit_type": "ESPP", "shares": 169,
                              "estimated_basis_per_share": 300}],
                    "total_shares": 169,
                }),
            ]
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                 patch.object(briefing, "fetch_quotes", return_value=({}, [])), \
                 patch.object(briefing, "fetch_history", return_value=({}, [])), \
                 patch.object(briefing, "fetch_sectors", return_value={}), \
                 patch.object(briefing, "fetch_snps_quote", return_value=quote_result,
                              side_effect=quote_error) as fetch_quote:
                result = briefing.build_briefing(
                    holdings, [], 1000, AS_OF, "",
                    results=results or api_results(holding("CASH", 1000, 1)),
                    live_build=live_build,
                )
        return result, fetch_quote

    def test_live_quote_updates_combined_totals_weight_and_identity_timestamp(self):
        quote_time = datetime(2026, 10, 21, 9, 15, tzinfo=ET)
        result, fetch_quote = self._build_with_quote(quote_result=(500, quote_time))
        fetch_quote.assert_called_once_with()
        self.assertIn("$84,500", result.packet)
        self.assertIn("$85,500", result.packet)
        self.assertIn("98.8%", result.packet)
        self.assertIn("2026-10-21 09:15 EDT", result.packet)

    def test_quote_failure_is_nonfatal_and_keeps_exposure_incomplete_with_reason(self):
        result, fetch_quote = self._build_with_quote(
            quote_error=portfolio.AuthExpiredError("expired token"),
        )
        fetch_quote.assert_called_once_with()
        self.assertIn("quote failed: combined exposure incomplete", result.packet.lower())
        self.assertIn("expired token", result.packet.lower())
        self.assertIn("AuthExpiredError", result.packet)

    def test_api_price_precedes_quote_and_offline_build_skips_quote(self):
        results = api_results(holding("SNPS", 10, 500), holding("CASH", 1000, 1))
        api_result, fetch_quote = self._build_with_quote(results=results)
        fetch_quote.assert_not_called()
        self.assertIn("$500.00", api_result.packet)

        covered = api_results(holding(
            "SNPS", 169, 500,
            [{"qty": 169, "acquired": datetime(2024, 1, 1, tzinfo=ET)}],
        ))
        covered_result, fetch_quote = self._build_with_quote(results=covered)
        fetch_quote.assert_not_called()
        self.assertIn("already covered", covered_result.packet.lower())

        offline_result, fetch_quote = self._build_with_quote(
            quote_result=(500, AS_OF), live_build=False,
        )
        fetch_quote.assert_not_called()
        self.assertIn("incomplete", offline_result.packet.lower())


if __name__ == "__main__":
    unittest.main()
