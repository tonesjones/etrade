"""Tests for fetch integrity: paging, reconciliation, lots, retries, auth, policy."""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests

import build_briefing_prompt as briefing
import get_portfolio as portfolio
import portfolio_policy
from etrade_auth import update_env_tokens

ET = ZoneInfo("America/New_York")


class PartialReportCliTests(unittest.TestCase):
    def test_cash_includes_reported_margin_debit(self):
        balance = {"BalanceResponse": {
            "Cash": {"moneyMktBalance": 1155.08},
            "Computed": {"cashBalance": 0, "marginBalance": -1082.939777,
                         "netCash": 484055.529223},
        }}
        self.assertAlmostEqual(
            portfolio.parse_account_cash(balance, account_mode="MARGIN"),
            72.140223,
        )

    def test_partial_cli_saves_text_without_replacing_complete_report(self):
        as_of = datetime(2026, 10, 7, 12, tzinfo=ET)
        formatted = "**INCOMPLETE DATA — do not use for trade sizing.**\nFailed account"
        results = [{"error": "valuation mismatch"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "briefings").mkdir()
            latest = root / "briefings" / "portfolio_latest.txt"
            latest.write_text("complete report", encoding="utf-8")
            with patch.object(portfolio, "PROJECT_ROOT", root), patch.object(
                portfolio, "fetch_portfolio_block",
                return_value=(formatted, 0, 0, results, as_of),
            ), patch.object(portfolio, "copy_to_clipboard") as clipboard, patch("builtins.print"):
                self.assertEqual(portfolio.main(["--allow-partial"]), 0)
            partial = root / "briefings" / "portfolio_partial_2026-10-07.txt"
            self.assertEqual(partial.read_text(encoding="utf-8"), formatted + "\n")
            self.assertEqual(latest.read_text(encoding="utf-8"), "complete report")
            clipboard.assert_not_called()


def _position(symbol: str, qty: float = 1.0, value: float = 10.0) -> dict:
    return {"Product": {"symbol": symbol}, "quantity": qty, "marketValue": value}


def _page(positions: list[dict], total_pages: int | None = None) -> dict:
    account = {"Position": positions}
    if total_pages is not None:
        account["totalPages"] = total_pages
    return {"PortfolioResponse": {"AccountPortfolio": [account]}}


def _http_error(status: int) -> requests.HTTPError:
    return requests.HTTPError(response=SimpleNamespace(status_code=status))


class FakeAccounts:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get_account_portfolio(self, key, **kwargs):
        self.calls.append(kwargs)
        page = self.pages[kwargs["page_number"] - 1]
        if isinstance(page, Exception):
            raise page
        return page


class PagingTests(unittest.TestCase):
    def test_follows_total_pages(self):
        api = FakeAccounts([
            _page([_position("A")], total_pages=3),
            _page([_position("B")], total_pages=3),
            _page([_position("C")], total_pages=3),
        ])
        response = portfolio.get_portfolio("key", api)
        holdings, total = portfolio.extract_holdings(response)
        self.assertEqual({h["symbol"] for h in holdings}, {"A", "B", "C"})
        self.assertEqual(total, 30.0)
        self.assertEqual([c["page_number"] for c in api.calls], [1, 2, 3])

    def test_full_page_without_count_fetches_next_page(self):
        size = portfolio.PORTFOLIO_PAGE_SIZE
        first = [_position(f"S{i}") for i in range(size)]
        api = FakeAccounts([_page(first), _page([_position("LAST")])])
        holdings, _ = portfolio.extract_holdings(portfolio.get_portfolio("key", api))
        self.assertEqual(len(holdings), size + 1)

    def test_short_page_stops(self):
        api = FakeAccounts([_page([_position("A")])])
        portfolio.get_portfolio("key", api)
        self.assertEqual(len(api.calls), 1)

    def test_lots_fallback_only_for_request_errors(self):
        api = FakeAccounts([_page([_position("A")])])
        original = api.get_account_portfolio
        calls = {"n": 0}

        def flaky(key, **kwargs):
            calls["n"] += 1
            if kwargs["lots_required"]:
                raise _http_error(400)
            return original(key, **kwargs)

        api.get_account_portfolio = flaky
        portfolio.get_portfolio("key", api)
        self.assertEqual(calls["n"], 2)

        api.get_account_portfolio = lambda key, **kw: (_ for _ in ()).throw(KeyError("bug"))
        with self.assertRaises(KeyError):
            portfolio.get_portfolio("key", api)


class ReconciliationTests(unittest.TestCase):
    def test_missing_positions_fail(self):
        holdings = [{"symbol": "A", "market_value": 60_000.0}]
        with self.assertRaisesRegex(portfolio.PortfolioDataError, "do not reconcile"):
            portfolio.reconcile_account("Acct", holdings, 100_000.0, source="Live portfolio")

    def test_a_difference_just_over_the_limit_fails(self):
        holdings = [{"symbol": "A", "market_value": 99_940.0}]  # the limit is $50
        with self.assertRaisesRegex(portfolio.PortfolioDataError, "do not reconcile"):
            portfolio.reconcile_account("Acct", holdings, 100_000.0, source="Live portfolio")

    def test_small_timing_difference_passes(self):
        holdings = [{"symbol": "A", "market_value": 99_960.0}]
        portfolio.reconcile_account("Acct", holdings, 100_000.0, source="Live portfolio")

    def test_lot_quantity_mismatch_fails(self):
        holding = {"symbol": "A", "quantity": 10.0, "lots": [{"qty": 4.0}, {"qty": 5.0}]}
        with self.assertRaisesRegex(portfolio.PortfolioDataError, "lots 9 vs position 10"):
            portfolio.check_lot_quantities("Acct", [holding])

    def test_lot_quantities_matching_within_rounding_pass(self):
        holding = {"symbol": "A", "quantity": 10.0, "lots": [{"qty": 4.99999}, {"qty": 5.0}]}
        portfolio.check_lot_quantities("Acct", [holding])


class RetryTests(unittest.TestCase):
    def test_programming_errors_are_not_retried(self):
        calls = []

        def boom():
            calls.append(1)
            raise KeyError("parse bug")

        with self.assertRaises(KeyError):
            portfolio._retry_read(boom)
        self.assertEqual(len(calls), 1)

    @patch.object(portfolio.time, "sleep")
    def test_server_errors_are_retried(self, _sleep):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise _http_error(503)
            return "ok"

        with self.assertLogs(portfolio.LOGGER, "WARNING") as logs:
            self.assertEqual(portfolio._retry_read(flaky), "ok")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("HTTPError — HTTP 503", logs.output[0])

    def test_401_becomes_reauth_message(self):
        def expired():
            raise _http_error(401)

        with self.assertRaisesRegex(portfolio.AuthExpiredError, "etrade_auth.py"):
            portfolio._retry_read(expired)

    @patch("get_portfolio.get_portfolio", side_effect=portfolio.AuthExpiredError())
    @patch("get_portfolio.list_accounts")
    @patch("get_portfolio.get_accounts_api")
    def test_expired_token_is_not_swallowed_as_partial(self, get_api, list_accounts, _gp):
        get_api.return_value = (object(), {"account_id_key": None})
        list_accounts.return_value = {
            "AccountListResponse": {"Accounts": {"Account": {
                "accountIdKey": "key", "accountStatus": "ACTIVE", "accountType": "INDIVIDUAL",
            }}}
        }
        with self.assertRaises(portfolio.AuthExpiredError):
            portfolio.fetch_portfolio_block(verbose=False, allow_partial=True)


class AuthDateTests(unittest.TestCase):
    today = datetime(2026, 9, 28, 9, 0, tzinfo=ET)

    def test_stale_date_fails_fast(self):
        with patch.dict(os.environ, {"ETRADE_AUTH_DATE": "2026-09-27"}):
            with self.assertRaisesRegex(portfolio.AuthExpiredError, "2026-09-27"):
                portfolio.check_auth_date(self.today)

    def test_same_day_and_missing_date_pass(self):
        with patch.dict(os.environ, {"ETRADE_AUTH_DATE": "2026-09-28"}):
            portfolio.check_auth_date(self.today)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ETRADE_AUTH_DATE", None)
            portfolio.check_auth_date(self.today)

    def test_env_update_handles_export_and_records_date(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "# ETRADE_ACCESS_TOKEN=comment stays\n"
                "export ETRADE_ACCESS_TOKEN=old\n"
                "ETRADE_ACCESS_TOKEN_SECRET = 'old'\n",
                encoding="utf-8",
            )
            update_env_tokens(path, "new", "secret", auth_date="2026-09-28")
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, [
                "# ETRADE_ACCESS_TOKEN=comment stays",
                "ETRADE_ACCESS_TOKEN=new",
                "ETRADE_ACCESS_TOKEN_SECRET=secret",
                "ETRADE_AUTH_DATE=2026-09-28",
            ])


class PolicySwapTests(unittest.TestCase):
    def test_active_policy_can_be_replaced(self):
        base = portfolio_policy.active_policy()
        tighter = portfolio_policy.PortfolioPolicy(
            **{**base.__dict__, "single_name_cap_pct": 1.0}
        )
        previous = portfolio_policy.set_active_policy(tighter)
        try:
            self.assertIn("**1%**", briefing.render_instructions({}))
            self.assertIs(portfolio_policy.active_policy(), tighter)
        finally:
            portfolio_policy.set_active_policy(previous)


class LiveFetchWiringTests(unittest.TestCase):
    """The live fetch must actually run the lot and reconciliation checks."""

    def _fetch(self, position, total, *, account_mode=None, balance=None):
        account = {
            "accountIdKey": "key",
            "accountStatus": "ACTIVE",
            "accountType": "INDIVIDUAL",
        }
        if account_mode is not None:
            account["accountMode"] = account_mode
        accounts = {"AccountListResponse": {"Accounts": {"Account": account}}}
        balance = balance or {"BalanceResponse": {"Computed": {
            "RealTimeValues": {"totalAccountValue": total}, "cashBalance": 0.0,
        }}}
        with (
            patch(
                "get_portfolio.get_accounts_api",
                return_value=(object(), {"account_id_key": None}),
            ),
            patch("get_portfolio.list_accounts", return_value=accounts),
            patch("get_portfolio.get_portfolio", return_value=_page([position])),
            patch("get_portfolio.get_account_balance", return_value=balance),
        ):
            return portfolio.fetch_portfolio_block(verbose=False)

    def test_matching_lots_and_totals_pass(self):
        position = {**_position("AMD", qty=10, value=1000.0),
                    "PositionLot": [{"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}]}
        _text, total, *_ = self._fetch(position, 1000.0)
        self.assertEqual(total, 1000.0)

    def test_live_fetch_passes_selected_account_type_and_mode_to_cash_parser(self):
        position = {**_position("AMD", qty=10, value=1000.0),
                    "PositionLot": [{"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}]}
        with patch("get_portfolio.parse_account_cash", return_value=0.0) as parse_cash:
            self._fetch(position, 1000.0, account_mode="MARGIN")
        self.assertEqual(parse_cash.call_args.kwargs["account_type"], "INDIVIDUAL")
        self.assertEqual(parse_cash.call_args.kwargs["account_mode"], "MARGIN")

    def test_live_fetch_margin_mode_applies_negative_debit(self):
        position = {
            **_position("AMD", qty=10, value=1000.0),
            "PositionLot": [
                {"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}
            ],
        }
        balance = {"BalanceResponse": {
            "Cash": {"moneyMktBalance": 1155.08},
            "Computed": {
                "cashBalance": 0.0,
                "marginBalance": -1082.939777,
                "RealTimeValues": {"totalAccountValue": 1072.140223},
            },
        }}
        _text, _total, _count, results, _as_of = self._fetch(
            position,
            1072.140223,
            account_mode="MARGIN",
            balance=balance,
        )
        cash = next(h for h in results[0]["holdings"] if h["symbol"] == "CASH")
        self.assertAlmostEqual(cash["market_value"], 72.140223)

    def test_live_fetch_cash_mode_ignores_negative_debit(self):
        position = {
            **_position("AMD", qty=10, value=1000.0),
            "PositionLot": [
                {"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}
            ],
        }
        balance = {"BalanceResponse": {
            "Cash": {"moneyMktBalance": 1155.08},
            "Computed": {
                "cashBalance": 0.0,
                "marginBalance": -1082.939777,
                "RealTimeValues": {"totalAccountValue": 2155.08},
            },
        }}
        with self.assertLogs(portfolio.LOGGER, "WARNING"):
            _text, _total, _count, results, _as_of = self._fetch(
                position,
                2155.08,
                account_mode="CASH",
                balance=balance,
            )
        cash = next(h for h in results[0]["holdings"] if h["symbol"] == "CASH")
        self.assertAlmostEqual(cash["market_value"], 1155.08)

    def test_live_fetch_cash_mode_counts_margin_credit_as_cash(self):
        position = {
            **_position("AMD", qty=10, value=1000.0),
            "PositionLot": [
                {"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}
            ],
        }
        balance = {"BalanceResponse": {
            "Cash": {"moneyMktBalance": 25.0},
            "Computed": {
                "cashBalance": 0.0,
                "marginBalance": 100.0,
                "cashAvailableForWithdrawal": 125.0,
                "RealTimeValues": {"totalAccountValue": 1125.0, "netMv": 1000.0},
            },
        }}
        _text, _total, _count, results, _as_of = self._fetch(
            position, 1125.0, account_mode="CASH", balance=balance,
        )
        cash = next(h for h in results[0]["holdings"] if h["symbol"] == "CASH")
        self.assertAlmostEqual(cash["market_value"], 125.0)

    def test_lot_mismatch_stops_the_run(self):
        position = {**_position("AMD", qty=10, value=1000.0),
                    "PositionLot": [{"remainingQty": 7, "marketValue": 700.0, "termCode": 1}]}
        with self.assertRaisesRegex(portfolio.IncompletePortfolioError, "AMD"):
            self._fetch(position, 1000.0)

    def test_missing_positions_stop_the_run(self):
        position = {**_position("AMD", qty=10, value=1000.0),
                    "PositionLot": [{"remainingQty": 10, "marketValue": 1000.0, "termCode": 1}]}
        with self.assertRaisesRegex(portfolio.IncompletePortfolioError, "do not reconcile"):
            self._fetch(position, 5000.0)


if __name__ == "__main__":
    unittest.main()
