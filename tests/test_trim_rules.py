"""Owner trim rules: price history, signals, stretch checks, and sell order."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import trim_rules as tr
from market_data import Technicals
from portfolio_policy import active_policy, load_policy, set_active_policy

ET = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 11, 5, 9, 30, tzinfo=ET)
ROOT = Path(__file__).resolve().parents[1]


def snap(day, total=1_000_000.0, cluster=30.0, **prices):
    return {
        "date": day,
        "grand_total": total,
        "cluster_w": cluster,
        "holdings": [
            {"symbol": s, "price": p, "market_value": p * 100, "weight": 1.0}
            for s, p in prices.items()
        ],
    }


def days(n, start=1):
    return [f"2026-10-{d:02d}" for d in range(start, start + n)]


def lot(qty, cost, acquired):
    return {"qty": qty, "total_cost": cost, "acquired": datetime.fromisoformat(acquired)}


def account(label, bucket, *holdings):
    return {"label": label, "tax_bucket": bucket, "holdings": list(holdings)}


def position(symbol, qty, price, lots=()):
    return {
        "symbol": symbol, "quantity": qty, "price": price,
        "market_value": qty * price, "lots": list(lots),
    }


class TrimRuleTestCase(unittest.TestCase):
    def setUp(self):
        previous = set_active_policy(load_policy())
        self.addCleanup(set_active_policy, previous)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class PolicyTests(TrimRuleTestCase):
    def test_trim_rules_load_and_are_optional(self):
        rules = active_policy().trim_rules
        self.assertEqual(rules.single_name_hard_cap_pct, 20.0)
        self.assertEqual(rules.stretch_rsi, 70.0)
        raw = json.loads((ROOT / "portfolio_policy.json").read_text(encoding="utf-8"))
        path = self.root / "policy.json"
        path.write_text(json.dumps({k: v for k, v in raw.items() if k != "trim_rules"}))
        self.assertIsNone(load_policy(path).trim_rules)

    def test_bad_trim_rule_values_are_rejected(self):
        raw = json.loads((ROOT / "portfolio_policy.json").read_text(encoding="utf-8"))
        path = self.root / "policy.json"
        bad = [
            ("single_name_hard_cap_pct", "20"),
            ("single_name_hard_cap_pct", 0),
            ("single_name_hard_cap_pct", 150),
            ("single_name_hard_cap_pct", True),
        ]
        for key, value in bad:
            with self.subTest(key=key, value=value):
                rules = dict(raw["trim_rules"], **{key: value})
                path.write_text(json.dumps(raw | {"trim_rules": rules}))
                with self.assertRaisesRegex(ValueError, key):
                    load_policy(path)
        rules = dict(raw["trim_rules"], stretch={"rsi": 120, "above_sma50_pct": 20,
                                                "above_sma200_pct": 40})
        path.write_text(json.dumps(raw | {"trim_rules": rules}))
        with self.assertRaisesRegex(ValueError, "rsi"):
            load_policy(path)


class SignalTests(TrimRuleTestCase):
    def test_price_series_follows_history(self):
        prices = [100, 120, 150, 140, 130, 120, 90]
        history = [snap(d, AAA=p) for d, p in zip(days(7), prices, strict=True)]
        series = tr.price_series(history, "AAA")
        self.assertEqual([p for _d, p in series], [float(p) for p in prices])
        self.assertEqual(series[-1][0], "2026-10-07")
        self.assertEqual(tr.price_series(history, "ZZZ"), [])

    def test_split_and_reverse_split_restart_the_series(self):
        for before, after in ((300.0, 100.0), (20.0, 60.0)):
            with self.subTest(before=before, after=after):
                history = [snap("2026-10-01", AAA=before), snap("2026-10-02", AAA=before)]
                history.append(snap("2026-10-03", AAA=after))
                history[-1]["holdings"][0]["market_value"] = before * 100
                self.assertEqual(tr.price_series(history, "AAA"), [("2026-10-03", after)])

    def test_a_crash_with_falling_value_is_not_a_split(self):
        history = [snap("2026-10-01", AAA=100.0), snap("2026-10-02", AAA=40.0)]
        self.assertEqual([p for _d, p in tr.price_series(history, "AAA")], [100.0, 40.0])

    def test_portfolio_peak_and_streak(self):
        totals = [1.0, 1.3, 1.2, 1.04]
        clusters = [39.0, 41.0, 45.0, 42.0]
        rows = zip(days(4), totals, clusters, strict=True)
        history = [snap(d, total=t * 1e6, cluster=c) for d, t, c in rows]
        signal = tr.portfolio_signal(history)
        self.assertEqual(signal.peak_date, "2026-10-02")
        self.assertAlmostEqual(signal.drawdown_pct, -20.0)
        self.assertIsNone(signal.change_20)
        self.assertEqual(tr.sleeve_breach_streak(history, 40.0), 3)
        self.assertEqual(tr.sleeve_breach_streak(history[:1], 40.0), 0)

    def test_history_reads_only_earlier_dated_snapshots(self):
        for name, day in (("weights_2026-10-01.json", "2026-10-01"),
                          ("weights_2026-10-02-abcd1234.json", "2026-10-02"),
                          ("weights_latest.json", "2026-10-03"),
                          ("weights_2026-11-05.json", "2026-11-05")):
            (self.root / name).write_text(json.dumps(snap(day)), encoding="utf-8")
        (self.root / "weights_2026-10-04.json").write_text("{broken", encoding="utf-8")
        today = snap("2026-11-05", total=5.0)
        history = tr.load_snapshot_history(self.root, today)
        self.assertEqual([s["date"] for s in history], ["2026-10-01", "2026-11-05"])
        self.assertIs(history[-1], today)


def tech(symbol, rsi=50.0, vs50=0.0, vs200=0.0):
    return Technicals(symbol, 100.0, "2026-11-04", vs50, vs200, rsi, -5.0, 1.0, 2.0)


class StretchTests(TrimRuleTestCase):
    def test_hits_need_a_threshold_and_report_each_one(self):
        rules = active_policy().trim_rules
        self.assertEqual(tr.stretch_hits(tech("A", rsi=69.9, vs50=19.9, vs200=39.9), rules), [])
        hits = tr.stretch_hits(tech("A", rsi=75, vs200=45), rules)
        self.assertEqual(hits, ["RSI 75 (≥ 70)", "+45% vs 200-day (≥ 40%)"])
        self.assertEqual(
            tr.stretch_hits(tech("A", vs50=21), rules), ["+21% vs 50-day (≥ 20%)"]
        )
        self.assertEqual(tr.stretch_hits(replace(tech("A"), rsi14=None, vs_sma50=None,
                                                 vs_sma200=None), rules), [])


class SellOrderTests(TrimRuleTestCase):
    def results(self):
        taxable = account(
            "Brokerage (…1111)", "taxable",
            position("AAA", 30, 100.0, [
                lot(10, 500.0, "2024-01-02T12:00:00-05:00"),   # LT gain 500
                lot(10, 900.0, "2026-09-01T12:00:00-04:00"),   # ST gain 100
                lot(10, 1500.0, "2026-08-01T12:00:00-04:00"),  # ST loss -500
            ]),
        )
        roth = account("Roth IRA (…2222)", "roth", position("AAA", 5, 100.0))
        ira = account("IRA (…3333)", "traditional", position("AAA", 5, 100.0))
        return [taxable, roth, ira]

    def test_untaxed_then_losses_then_cheapest_tax(self):
        legs = tr.candidate_legs(self.results(), ["AAA"], AS_OF, active_policy().trim_rules)
        self.assertEqual(
            [(leg.tax_bucket, leg.lot_acquired) for leg in legs],
            # Tax per dollar sold: loss -16.7%, ST lot 3.3%, LT lot 12.2%.
            [("traditional", None), ("roth", None), ("taxable", "2026-08-01"),
             ("taxable", "2026-09-01"), ("taxable", "2024-01-02")],
        )
        self.assertAlmostEqual(legs[2].tax, -500 * 0.333)
        self.assertAlmostEqual(legs[4].tax, 500 * 0.243)

    def test_unknown_basis_goes_last_with_no_tax(self):
        results = [account("Brokerage (…1111)", "taxable", position("AAA", 10, 100.0, [
            lot(5, 400.0, "2024-01-02T12:00:00-05:00"),
            lot(5, 0.0, "2024-02-02T12:00:00-05:00"),
        ]))]
        legs = tr.candidate_legs(results, ["AAA"], AS_OF, active_policy().trim_rules)
        self.assertEqual([leg.lot_acquired for leg in legs], ["2024-01-02", "2024-02-02"])
        self.assertIsNone(legs[1].tax)


if __name__ == "__main__":
    unittest.main()
