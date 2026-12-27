"""Alerts and ongoing conditions: each kind fires and stays quiet, and NEW vs ongoing."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import alerts
import build_briefing_prompt as briefing
from market_data import Quote
from portfolio_policy import active_policy, load_policy, set_active_policy

ET = ZoneInfo("America/New_York")
NOV = datetime(2026, 11, 5, 9, 30, tzinfo=ET)
DEC = datetime(2026, 12, 19, 9, 30, tzinfo=ET)


def holding(symbol, value=50_000.0, weight=5.0, gain=0.0, price=100.0):
    return {
        "symbol": symbol, "market_value": value, "weight": weight, "price": price,
        "total_gain": gain,
    }


def lot(qty, gain, acquired):
    return {
        "qty": qty, "total_gain": gain, "total_cost": qty * 100.0 - gain,
        "acquired": datetime.fromisoformat(acquired).replace(tzinfo=ET),
    }


def position(symbol, qty, price, lots=()):
    return {
        "symbol": symbol, "quantity": qty, "price": price, "market_value": qty * price,
        "lots": list(lots),
    }


def account(label, bucket, *positions):
    return {"label": label, "tax_bucket": bucket, "holdings": list(positions)}


def taxable(*lots, symbol="AAA"):
    return [account("Brokerage (…1111)", "taxable", position(symbol, 10, 100.0, lots))]


def snap(day, total=1_000_000.0, cluster=10.0, **prices):
    return {
        "date": day, "grand_total": total, "cluster_w": cluster,
        "holdings": [
            {"symbol": s, "price": p, "market_value": p * 100, "weight": 1.0}
            for s, p in prices.items()
        ],
    }


class AlertTestCase(unittest.TestCase):
    def setUp(self):
        previous = set_active_policy(load_policy())
        self.addCleanup(set_active_policy, previous)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def compute(self, holdings=(), results=(), as_of=NOV, history=None,
                prior=None, today_obs=None, prior_obs=None, quotes=None,
                accepted=frozenset()):
        history = history if history is not None else [snap(as_of.date().isoformat())]
        return alerts.compute_alerts(
            list(holdings), list(results), as_of, history, prior,
            today_obs, prior_obs, quotes, accepted,
        )

    def kinds(self, found):
        return [a.kind for a in found.alerts]


class LotAlertTests(AlertTestCase):
    def test_loss_lot_turning_long_term_soon_fires_once_per_lot(self):
        # Acquired 2025-11-12 turns long-term on 2026-11-13, eight days after NOV.
        results = taxable(lot(10, -1_500.0, "2025-11-12T12:00:00"))
        found = self.compute(results=results)
        [alert] = found.alerts
        self.assertEqual(alert.kind, "loss_lt_soon")
        self.assertEqual(alert.key, "loss_lt_soon:…1111:AAA:2025-11-12")
        self.assertIn("2026-11-13", alert.text)
        self.assertFalse(alert.sell_candidate)

    def test_loss_lot_stays_quiet_when_small_far_off_or_sheltered(self):
        cases = {
            "small loss": taxable(lot(10, -900.0, "2025-11-12T12:00:00")),
            "turns long-term later": taxable(lot(10, -1_500.0, "2025-12-01T12:00:00")),
            "already long-term": taxable(lot(10, -1_500.0, "2024-01-02T12:00:00")),
            "ira": [account("IRA (…3333)", "traditional", position(
                "AAA", 10, 100.0, [lot(10, -1_500.0, "2025-11-12T12:00:00")]))],
        }
        for name, results in cases.items():
            with self.subTest(name):
                self.assertEqual(self.compute(results=results).alerts, ())

    def test_threshold_is_inclusive(self):
        results = taxable(lot(10, active_policy().harvest_loss_dollars, "2025-11-12T12:00:00"))
        self.assertEqual(self.kinds(self.compute(results=results)), ["loss_lt_soon"])

    def test_gain_lot_turning_long_term_soon_says_wait_and_estimates_saving(self):
        results = taxable(lot(10, 2_500.0, "2025-11-12T12:00:00"))
        [alert] = self.compute(results=results).alerts
        self.assertEqual(alert.kind, "gain_lt_soon")
        self.assertIn("Wait until 2026-11-13", alert.text)
        self.assertIn("$225", alert.text)  # 2,500 x (0.333 - 0.243)

    def test_gain_lot_stays_quiet_when_small_or_far_off(self):
        for gain, acquired in ((1_500.0, "2025-11-12T12:00:00"), (2_500.0, "2025-12-01T12:00:00"),
                               (2_500.0, "2024-01-02T12:00:00")):
            with self.subTest(gain=gain, acquired=acquired):
                self.assertEqual(self.compute(results=taxable(lot(10, gain, acquired))).alerts, ())

    def test_december_window_fires_in_december_not_november(self):
        results = taxable(
            lot(5, -600.0, "2026-03-02T12:00:00"), lot(5, -700.0, "2026-04-02T12:00:00"),
            lot(5, 900.0, "2026-05-02T12:00:00"),
        )
        [alert] = self.compute(results=results, as_of=DEC).alerts
        self.assertEqual(alert.kind, "year_end_harvest")
        self.assertEqual(alert.key, "year_end_harvest:…1111:AAA:2026")
        self.assertIn("8 trading days left after today to book them in 2026.", alert.text)
        self.assertIn("2026-03-02", alert.text)
        self.assertIn("2026-04-02", alert.text)
        self.assertEqual(self.compute(results=results, as_of=NOV).alerts, ())

    def test_year_end_countdown_skips_the_holiday_and_the_weekend(self):
        results = taxable(lot(10, -5_000.0, "2026-06-01T12:00:00"))
        for day, expected in ((24, "4 trading days left after today"),
                              (30, "1 trading day left after today"),
                              (31, "Today is the last trading day to book them in 2026.")):
            with self.subTest(day=day):
                as_of = datetime(2026, 12, day, 9, 30, tzinfo=ET)
                [alert] = self.compute(results=results, as_of=as_of).alerts
                self.assertIn(expected, alert.text)
        text = briefing.format_act_today(self.compute(results=results, as_of=as_of), {}, [], as_of)
        self.assertIn("**NEW · last trading day · AAA:**", text)

    def test_year_end_harvest_stops_after_the_last_trading_day(self):
        # December 31, 2028 is a Sunday, so Friday the 29th is the last session.
        results = taxable(lot(10, -5_000.0, "2028-06-01T12:00:00"))
        for day, count in ((29, 1), (30, 0)):
            as_of = datetime(2028, 12, day, 9, 30, tzinfo=ET)
            self.assertEqual(len(self.compute(results=results, as_of=as_of).alerts), count)

    def test_year_end_harvest_needs_enough_loss(self):
        results = taxable(lot(5, -400.0, "2026-03-02T12:00:00"),
                          lot(5, -500.0, "2026-04-02T12:00:00"))
        self.assertEqual(self.compute(results=results, as_of=DEC).alerts, ())

    def test_year_end_harvest_does_not_repeat_a_lot_already_alerted(self):
        # The big lot turns long-term in ten days; the rest is too small on its own.
        results = taxable(lot(5, -1_500.0, "2025-12-28T12:00:00"),
                          lot(5, -400.0, "2026-03-02T12:00:00"))
        found = self.compute(results=results, as_of=DEC)
        self.assertEqual(self.kinds(found), ["loss_lt_soon"])
        results = taxable(lot(5, -1_500.0, "2025-12-28T12:00:00"),
                          lot(5, -1_200.0, "2026-03-02T12:00:00"))
        found = self.compute(results=results, as_of=DEC)
        self.assertEqual(sorted(self.kinds(found)), ["loss_lt_soon", "year_end_harvest"])
        harvest = next(a for a in found.alerts if a.kind == "year_end_harvest")
        self.assertNotIn("2025-12-28", harvest.text)

    def test_year_end_harvest_counts_a_small_lot_bought_on_an_alerted_lots_day(self):
        results = taxable(lot(5, -1_500.0, "2025-12-28T12:00:00"),
                          lot(5, -900.0, "2025-12-28T12:00:00"),
                          lot(5, -300.0, "2026-03-02T12:00:00"))
        found = self.compute(results=results, as_of=DEC)
        harvest = next(a for a in found.alerts if a.kind == "year_end_harvest")
        self.assertIn("-$1,200", harvest.text)

    def test_lot_alerts_ask_for_the_lot_table(self):
        found = self.compute(results=taxable(lot(10, 2_500.0, "2025-11-12T12:00:00")))
        self.assertEqual(found.symbols_needing_lots(), {"AAA"})


class ConcentrationAlertTests(AlertTestCase):
    def test_hard_cap_is_inclusive_and_a_sell_candidate(self):
        [alert] = self.compute([holding("AAA", 200_000, 20.0)]).alerts
        self.assertEqual((alert.kind, alert.key, alert.sell_candidate),
                         ("hard_cap", "hard_cap:AAA", True))
        found = self.compute([holding("AAA", 199_000, 19.9)])
        self.assertEqual(found.alerts, ())

    def test_soft_breach_is_ongoing_not_an_alert(self):
        found = self.compute([holding("AAA", 180_000, 18.0)])
        self.assertEqual(found.alerts, ())
        [condition] = found.conditions
        self.assertEqual((condition.kind, condition.key), ("soft_cap", "soft_cap:AAA"))
        self.assertIn("AAA 18.0% is above the 15% soft limit", condition.text)
        self.assertEqual(self.compute([holding("AAA", 149_000, 14.9)]).conditions, ())

    def test_an_accepted_name_is_quiet_until_the_hard_cap(self):
        accepted = frozenset({"AAA"})
        rows = [holding("AAA", 199_000, 19.9), holding("BBB", 160_000, 16.0)]
        found = self.compute(rows, accepted=accepted)
        self.assertEqual((found.alerts, [c.key for c in found.conditions]),
                         ((), ["soft_cap:BBB"]))
        found = self.compute([holding("AAA", 200_000, 20.0)], accepted=accepted)
        self.assertEqual(self.kinds(found), ["hard_cap"])
        # Without a hard cap nothing would ever speak up, so the line stays.
        set_active_policy(replace(active_policy(), trim_rules=None))
        found = self.compute(rows[:1], accepted=accepted)
        self.assertEqual([c.key for c in found.conditions], ["soft_cap:AAA"])

    def test_share_classes_count_together_and_index_and_cash_are_exempt(self):
        found = self.compute([holding("GOOGL", 120_000, 12.0), holding("GOOG", 90_000, 9.0)])
        [alert] = found.alerts
        self.assertEqual((alert.key, alert.symbols), ("hard_cap:GOOGL", ("GOOGL", "GOOG")))
        self.assertIn("GOOGL+GOOG", alert.text)
        quiet = self.compute([holding("VOO", 300_000, 30.0), holding("SGOV", 400_000, 40.0)])
        self.assertEqual((quiet.alerts, quiet.conditions), ((), ()))

    def test_without_trim_rules_there_is_no_hard_cap_or_stretch_alert(self):
        set_active_policy(replace(active_policy(), trim_rules=None))
        found = self.compute([holding("AAA", 300_000, 30.0, gain=5_000.0)])
        self.assertEqual(found.alerts, ())
        self.assertEqual([c.kind for c in found.conditions], ["soft_cap"])

    def test_sleeve_ceiling_reports_the_streak(self):
        rows = [holding("AMD", 190_000, 19.0), holding("NVDA", 190_000, 19.0),
                holding("MU", 30_000, 3.0)]
        history = [snap(f"2026-11-0{d}", cluster=41.0) for d in (1, 2, 3, 4, 5)]
        [alert] = self.compute(rows, history=history).alerts
        self.assertEqual((alert.kind, alert.key, alert.sell_candidate),
                         ("sleeve_ceiling", "sleeve_ceiling", True))
        self.assertIn("41.0%", alert.text)
        self.assertIn("5 snapshots in a row", alert.text)
        self.assertEqual(alert.symbols, active_policy().sleeves["direct_ai_semi"])

    def test_sleeve_between_no_add_and_ceiling_is_ongoing(self):
        rows = [holding("AMD", 190_000, 19.0), holding("NVDA", 190_000, 19.0)]
        found = self.compute(rows)
        self.assertNotIn("sleeve_ceiling", self.kinds(found))
        self.assertIn("sleeve_no_add", [c.key for c in found.conditions])
        below = self.compute([holding("AMD", 190_000, 19.0), holding("NVDA", 170_000, 17.0)])
        self.assertNotIn("sleeve_no_add", [c.key for c in below.conditions])


class SignalAlertTests(AlertTestCase):
    def test_there_is_no_stretched_alert_kind(self):
        self.assertNotIn("stretched", alerts.KIND_ORDER)
        found = self.compute([holding("UP", 50_000, 5.0, gain=10_000)])
        self.assertEqual(found.alerts, ())

    def test_big_move_uses_the_prior_snapshot_price(self):
        prior = snap("2026-11-04", AAA=100.0, BBB=100.0, CCC=100.0)
        rows = [holding("AAA", 50_000, 5.0, price=108.0), holding("BBB", 50_000, 5.0, price=106.9),
                holding("CCC", 50_000, 5.0, price=92.0), holding("DDD", 50_000, 5.0, price=50.0)]
        found = self.compute(rows, prior=prior)
        self.assertEqual([(a.symbol, a.key) for a in found.alerts],
                         [("AAA", "big_move:AAA:2026-11-05"), ("CCC", "big_move:CCC:2026-11-05")])
        self.assertIn("+8.0%", found.alerts[0].text)
        self.assertIn("-8.0%", found.alerts[1].text)

    def test_big_move_adds_the_day_change_only_from_a_quote_dated_today(self):
        prior = snap("2026-11-04", AAA=100.0)
        rows = [holding("AAA", 50_000, 5.0, price=88.0)]
        today = " Today's change from the prior close: -1.2%."
        for when, change, shown in ((NOV, -1.2, True), (NOV - timedelta(days=1), -1.2, False),
                                    (NOV, None, False)):
            with self.subTest(when=when, change=change):
                quotes = {"AAA": Quote("AAA", 88.0, change, 120.0, None, None, None, when)}
                [alert] = self.compute(rows, prior=prior, quotes=quotes).alerts
                self.assertIn("moved -12.0% since 2026-11-04 ($100.00 to $88.00).", alert.text)
                self.assertEqual(alert.text.endswith(today), shown)

    def test_big_move_falls_back_to_the_snapshot_history_and_skips_splits(self):
        history = [snap("2026-11-03", AAA=100.0, SPL=300.0), snap("2026-11-05")]
        rows = [holding("AAA", 50_000, 5.0, price=110.0),
                holding("SPL", 50_000, 5.0, price=100.0)]
        history[0]["holdings"][1]["market_value"] = 50_000  # value held: a 3-for-1 split
        prior = snap("2026-11-04", SPL=300.0)
        prior["holdings"][0]["market_value"] = 50_000
        found = self.compute(rows, history=history, prior=prior)
        self.assertEqual([a.symbol for a in found.alerts], ["AAA"])
        self.assertIn("since 2026-11-03", found.alerts[0].text)

    def test_big_move_ignores_small_positions_and_missing_history(self):
        prior = snap("2026-11-04", AAA=100.0)
        tiny = self.compute([holding("AAA", 3_000, 0.3, price=150.0)], prior=prior)
        self.assertEqual(tiny.alerts, ())
        self.assertEqual(self.compute([holding("NEW", 50_000, 5.0, price=150.0)]).alerts, ())

    def test_drawdown_reports_only_the_deepest_crossed_step(self):
        def history(now):
            return [snap("2026-10-01", total=1_000_000.0), snap("2026-11-05", total=now)]

        cases = {950_000.0: None, 880_000.0: "drawdown:10", 790_000.0: "drawdown:20",
                 600_000.0: "drawdown:30"}
        for total, key in cases.items():
            with self.subTest(total=total):
                found = self.compute(history=history(total))
                self.assertEqual([a.key for a in found.alerts], [key] if key else [])
        [alert] = self.compute(history=history(790_000.0)).alerts
        self.assertIn("21.0% below", alert.text)

    def test_position_change_reuses_the_observation_comparison(self):
        def obs(qty, value=50_000.0, symbol="AAA"):
            return {"positions": [{"account_ref": "r1", "account": "…1111", "symbol": symbol,
                                   "quantity": qty, "market_value": value, "lots": []}]}

        found = self.compute(today_obs=obs(120.0), prior_obs=obs(100.0))
        [alert] = found.alerts
        self.assertEqual(alert.key, "position:…1111:AAA:QUANTITY_INCREASE:2026-11-05")
        self.assertIn("qty 100 to 120", alert.text)
        self.assertEqual(self.compute(today_obs=obs(100.0), prior_obs=obs(100.0)).alerts, ())
        self.assertEqual(self.compute(today_obs=obs(120.0)).alerts, ())  # no prior snapshot
        small = self.compute(today_obs=obs(120.0, 3_000.0), prior_obs=obs(100.0, 2_500.0))
        self.assertEqual(small.alerts, ())  # under the market-value floor on both days
        gone = self.compute(today_obs={"positions": []}, prior_obs=obs(100.0))
        self.assertEqual([a.key for a in gone.alerts],
                         ["position:…1111:AAA:POSITION_DISAPPEARED:2026-11-05"])
        # The same kind of change on the next day is NEW again.
        seen = alerts.track_first_seen(found, {}, NOV.date())
        next_day = NOV + timedelta(days=1)
        again = self.compute(today_obs=obs(150.0), prior_obs=obs(120.0), as_of=next_day)
        seen = alerts.track_first_seen(again, seen, next_day.date())
        self.assertIn("**NEW · AAA:**", briefing.format_act_today(again, seen, [], next_day))
        cash = self.compute(today_obs=obs(2.0, 90_000.0, "SGOV"),
                            prior_obs=obs(1.0, 90_000.0, "SGOV"))
        self.assertEqual(cash.alerts, ())


class SellLineTests(AlertTestCase):
    def results(self):
        return [
            account("Brokerage (…1111)", "taxable", position("AAA", 30, 100.0, [
                lot(10, 500.0, "2024-01-02T12:00:00"),
                lot(10, 100.0, "2026-09-01T12:00:00"),
                lot(10, -500.0, "2026-08-01T12:00:00"),
            ])),
            account("Roth IRA (…2222)", "roth", position("AAA", 5, 100.0)),
            account("IRA (…3333)", "traditional", position("AAA", 5, 100.0)),
        ]

    def test_first_three_legs_in_tax_order_without_sizing(self):
        alert = alerts.Alert("hard_cap:AAA", "hard_cap", "AAA", "x", True, ("AAA",))
        legs = alerts.sell_legs(alert, self.results(), NOV)
        self.assertEqual(len(legs), 3)
        line = alerts.format_sell_line(legs)
        self.assertTrue(
            line.startswith("  Cheapest shares to sell first: IRA …3333, 5 sh, no tax;"))
        self.assertIn("Roth …2222, 5 sh, no tax", line)
        self.assertIn("taxable …1111 lot 2026-08-01, 10 sh, tax -16.7% of proceeds", line)
        self.assertNotIn("2026-09-01", line)  # only three legs
        self.assertEqual(alerts.format_sell_line([]), "")

    def test_the_sell_line_names_tickers_when_the_alert_covers_several(self):
        rows = [holding("AMD", 210_000, 21.0), holding("NVDA", 200_000, 20.0)]
        results = [account("Brokerage (…1111)", "taxable", *(
            position(s, 10, 100.0, [lot(10, gain, "2026-08-01T12:00:00")])
            for s, gain in (("AMD", -100.0), ("NVDA", -300.0))))]
        text = briefing.format_act_today(self.compute(rows, results=results), {}, results, NOV)
        self.assertIn("NVDA taxable …1111 lot 2026-08-01, 10 sh, tax -10.0% of proceeds; "
                      "AMD taxable …1111 lot 2026-08-01", text)
        self.assertIn("first: taxable …1111", text)  # a single-name alert doesn't repeat it

    def test_only_a_new_sell_candidate_gets_a_sell_line(self):
        rows = [holding("AAA", 210_000, 21.0)]
        found = self.compute(rows, results=self.results())
        text = briefing.format_act_today(found, {}, self.results(), NOV)
        self.assertIn("- **NEW · AAA:**", text)
        self.assertIn("  Cheapest shares to sell first:", text)
        old = {a.key: "2026-10-20" for a in found.alerts}
        text = briefing.format_act_today(found, old, self.results(), NOV)
        self.assertIn("- ongoing since 2026-10-20 · AAA:", text)
        self.assertNotIn("Cheapest shares", text)
        self.assertNotIn("NEW", text)
        empty = self.compute([holding("AAA", 50_000, 5.0)])
        self.assertEqual(briefing.format_act_today(empty, {}, [], NOV), "_No alerts today._")


class AlertStateTests(AlertTestCase):
    def found(self, *symbols):
        return alerts.AlertSet(
            tuple(alerts.Alert(f"hard_cap:{s}", "hard_cap", s, "x") for s in symbols),
            (alerts.Alert("soft_cap:ZZZ", "soft_cap", "ZZZ", "y"),),
        )

    def test_new_then_ongoing_across_two_builds_and_dropped_keys(self):
        path = self.root / "alert_state.json"
        self.assertEqual(alerts.load_alert_state(path), {})
        first = alerts.track_first_seen(self.found("AAA"), {}, date(2026, 11, 5))
        self.assertEqual(first, {"hard_cap:AAA": "2026-11-05", "soft_cap:ZZZ": "2026-11-05"})
        alerts.save_alert_state(path, first)
        self.assertEqual(json.loads(path.read_text())["first_seen"], first)

        second = alerts.track_first_seen(
            self.found("AAA", "BBB"), alerts.load_alert_state(path), date(2026, 11, 6)
        )
        self.assertEqual(second["hard_cap:AAA"], "2026-11-05")  # ongoing
        self.assertEqual(second["hard_cap:BBB"], "2026-11-06")  # NEW
        self.assertEqual(second["soft_cap:ZZZ"], "2026-11-05")
        alerts.save_alert_state(path, second)

        third = alerts.track_first_seen(
            self.found("BBB"), alerts.load_alert_state(path), date(2026, 11, 7)
        )
        self.assertNotIn("hard_cap:AAA", third)  # no longer present, so dropped
        self.assertEqual(third["hard_cap:BBB"], "2026-11-06")

    def test_a_lot_alert_is_new_again_in_its_last_three_days(self):
        # Long-term dates: 2026-11-13 (loss) and 2026-11-14 (gain).
        results = taxable(lot(10, -5_000.0, "2025-11-12T12:00:00"),
                          lot(10, 5_000.0, "2025-11-13T12:00:00"))
        as_of = datetime(2026, 11, 10, 9, 30, tzinfo=ET)
        found = self.compute(results=results, as_of=as_of)
        seen = {alert.key: "2026-11-05" for alert in found.alerts}
        text = briefing.format_act_today(found, seen, results, as_of)
        self.assertIn("- **NEW · 3 days left · AAA:** AAA lot 2025-11-12", text)
        self.assertIn("- ongoing since 2026-11-05 · AAA: AAA lot 2025-11-13", text)
        as_of += timedelta(days=2)
        found = self.compute(results=results, as_of=as_of)
        text = briefing.format_act_today(found, seen, results, as_of)
        self.assertIn("**NEW · 1 day left · AAA:** AAA lot 2025-11-12", text)
        self.assertIn("**NEW · 2 days left · AAA:** AAA lot 2025-11-13", text)

    def test_the_year_end_harvest_alert_is_new_again_from_december_28(self):
        results = taxable(lot(10, -5_000.0, "2026-06-01T12:00:00"))
        for day, expected in ((27, "ongoing since 2026-12-01"),
                              (28, "**NEW · 3 trading days left")):
            as_of = datetime(2026, 12, day, 9, 30, tzinfo=ET)
            found = self.compute(results=results, as_of=as_of)
            seen = {alert.key: "2026-12-01" for alert in found.alerts}
            self.assertIn(expected, briefing.format_act_today(found, seen, results, as_of))

    def test_same_day_rebuild_stays_new(self):
        state = alerts.track_first_seen(self.found("AAA"), {}, date(2026, 11, 5))
        again = alerts.track_first_seen(self.found("AAA"), state, date(2026, 11, 5))
        self.assertEqual(again, state)
        text = briefing.format_act_today(self.found("AAA"), again, [], NOV)
        self.assertIn("**NEW · AAA:**", text)

    def test_broken_or_odd_state_files_mean_nothing_seen(self):
        path = self.root / "alert_state.json"
        for content in ("{broken", "[]", '{"first_seen": []}', '{"first_seen": {"a": 3}}'):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                self.assertEqual(alerts.load_alert_state(path), {})


if __name__ == "__main__":
    unittest.main()
