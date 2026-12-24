import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subscription_audit import (  # noqa: E402
    AuditError, Store, Subscription, add_months, build_report, due_within,
    export_csv, export_html, export_json, forecast, format_money, import_csv,
    next_renewal, occurrences, parse_money, totals_by_category,
    totals_by_currency, trials_ending, unused_savings, write_output,
)

REF = date(2026, 12, 24)


def make(name="Music", amount="9.99", cycle="monthly", anchor=date(2026, 1, 15), **kw):
    return Subscription(name=name, amount_cents=parse_money(amount),
                        currency=kw.pop("currency", "USD"), cycle=cycle,
                        anchor_date=anchor, **kw)


class MoneyTests(unittest.TestCase):
    def test_parse_money(self):
        self.assertEqual(parse_money("9.99"), 999)
        self.assertEqual(parse_money("1,200"), 120000)
        self.assertEqual(parse_money("0.5"), 50)

    def test_parse_money_rejects(self):
        for bad in ("", "abc", "-1", "1.234"):
            with self.assertRaises(AuditError):
                parse_money(bad)

    def test_format_money(self):
        self.assertEqual(format_money(123456, "USD"), "1,234.56 USD")
        self.assertEqual(format_money(-50), "-0.50")


class DateTests(unittest.TestCase):
    def test_add_months_clamps(self):
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(add_months(date(2024, 1, 31), 1), date(2024, 2, 29))

    def test_anchor_day_preserved(self):
        # Jan 31 monthly: Feb 28, then back to Mar 31 (no drift).
        self.assertEqual(next_renewal(date(2026, 1, 31), "monthly", None,
                                      date(2026, 2, 1)), date(2026, 2, 28))
        self.assertEqual(next_renewal(date(2026, 1, 31), "monthly", None,
                                      date(2026, 3, 1)), date(2026, 3, 31))

    def test_next_renewal_future_anchor(self):
        self.assertEqual(next_renewal(date(2027, 5, 1), "yearly", None, REF),
                         date(2027, 5, 1))

    def test_next_renewal_weekly_and_custom(self):
        self.assertEqual(next_renewal(date(2026, 12, 1), "weekly", None, REF),
                         date(2026, 12, 29))
        self.assertEqual(next_renewal(date(2026, 12, 1), "custom", 10, REF),
                         date(2026, 12, 31))

    def test_next_renewal_exact_day(self):
        self.assertEqual(next_renewal(date(2026, 11, 24), "monthly", None, REF), REF)

    def test_occurrences_yearly_once(self):
        got = occurrences(date(2026, 3, 10), "yearly", None,
                          date(2026, 12, 24), date(2027, 12, 23))
        self.assertEqual(got, [date(2027, 3, 10)])

    def test_occurrences_monthly_count(self):
        got = occurrences(date(2026, 1, 15), "monthly", None,
                          date(2026, 12, 24), date(2027, 12, 23))
        self.assertEqual(len(got), 12)
        self.assertEqual(got[0], date(2027, 1, 15))


class NormalizationTests(unittest.TestCase):
    def test_monthly_equivalents(self):
        self.assertEqual(make(amount="120", cycle="yearly").monthly_cents(), 1000)
        self.assertEqual(make(amount="30", cycle="quarterly").monthly_cents(), 1000)
        self.assertEqual(make(amount="12", cycle="weekly").monthly_cents(), 5200)

    def test_yearly_equivalents(self):
        self.assertEqual(make(amount="9.99").yearly_cents(), 11988)
        self.assertEqual(make(amount="12", cycle="weekly").yearly_cents(), 62400)
        self.assertEqual(make(amount="10", cycle="custom", cycle_days=30).yearly_cents(),
                         12175)

    def test_custom_requires_days(self):
        with self.assertRaises(AuditError):
            make(cycle="custom").validate()

    def test_totals_keep_currencies_separate(self):
        subs = [make(name="A", amount="10"), make(name="B", amount="20", currency="EUR"),
                make(name="C", amount="99", status="cancelled")]
        totals = totals_by_currency(subs)
        self.assertEqual(totals["USD"]["monthly"], 1000)
        self.assertEqual(totals["EUR"]["monthly"], 2000)
        self.assertEqual(totals["USD"]["count"], 1)

    def test_totals_by_category(self):
        subs = [make(name="A", category="music"), make(name="B", category="music")]
        self.assertEqual(totals_by_category(subs)[("USD", "music")], 1998)


class AuditLogicTests(unittest.TestCase):
    def test_due_within_sorted_and_excludes_paused(self):
        subs = [make(name="Late", anchor=date(2026, 1, 10)),
                make(name="Soon", anchor=date(2026, 1, 2)),
                make(name="Paused", anchor=date(2026, 1, 3), status="paused"),
                make(name="NoRenew", anchor=date(2026, 1, 4), auto_renew=False)]
        names = [s.name for _, s in due_within(subs, REF, 30)]
        self.assertEqual(names, ["Soon", "Late"])

    def test_trials_ending(self):
        subs = [make(name="Trial", trial_end=date(2026, 12, 30)),
                make(name="Far", trial_end=date(2027, 6, 1))]
        self.assertEqual([s.name for _, s in trials_ending(subs, REF, 30)], ["Trial"])

    def test_unused_detection(self):
        old = make(name="Old", last_used=date(2026, 9, 1))
        fresh = make(name="Fresh", last_used=date(2026, 12, 20))
        never_old = make(name="Never", anchor=date(2026, 1, 15))
        self.assertTrue(old.is_unused(REF))
        self.assertFalse(fresh.is_unused(REF))
        self.assertTrue(never_old.is_unused(REF))

    def test_unused_savings(self):
        subs = [make(name="Old", amount="10", last_used=date(2026, 1, 1))]
        self.assertEqual(unused_savings(subs, REF), {"USD": 12000})

    def test_forecast_real_dates(self):
        subs = [make(name="Yearly", amount="120", cycle="yearly",
                     anchor=date(2026, 3, 10)),
                make(name="Monthly", amount="10", anchor=date(2026, 1, 15))]
        result = forecast(subs, REF, 12)
        self.assertEqual(result[("USD", "2027-03")], 12000 + 1000)
        self.assertEqual(result[("USD", "2027-01")], 1000)
        self.assertEqual(sum(result.values()), 12000 + 12 * 1000)

    def test_forecast_rejects_bad_months(self):
        with self.assertRaises(AuditError):
            forecast([], REF, 0)


class StoreAndIoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "subs.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_add_list_duplicate(self):
        self.store.add(make())
        self.assertEqual(len(self.store.all()), 1)
        with self.assertRaises(AuditError):
            self.store.add(make())

    def test_status_and_used(self):
        self.store.add(make())
        self.store.set_status("Music", "paused")
        self.assertEqual(self.store.all()[0].status, "paused")
        self.store.mark_used("Music", REF)
        self.assertEqual(self.store.all()[0].last_used, REF)
        with self.assertRaises(AuditError):
            self.store.set_status("Missing", "paused")

    def test_import_csv_all_or_nothing(self):
        good = self.dir / "good.csv"
        good.write_text(
            "name,amount,currency,cycle,anchor_date,category\n"
            "Music,9.99,USD,monthly,2026-01-15,music\n"
            "Cloud,120,USD,yearly,2026-03-10,storage\n", encoding="utf-8")
        self.assertEqual(import_csv(self.store, good), 2)
        bad = self.dir / "bad.csv"
        bad.write_text(
            "name,amount,currency,cycle,anchor_date\n"
            "New,5,USD,monthly,2026-01-01\n"
            "Broken,notmoney,USD,monthly,2026-01-01\n", encoding="utf-8")
        with self.assertRaises(AuditError) as ctx:
            import_csv(self.store, bad)
        self.assertIn("line 3", str(ctx.exception))
        self.assertEqual(len(self.store.all()), 2)  # nothing partial added

    def test_export_roundtrip_and_no_overwrite(self):
        self.store.add(make(name="A<B>", category="x&y"))
        subs = self.store.all()
        csv_text = export_csv(subs)
        self.assertIn("A<B>", csv_text)
        self.assertIn("next_renewal", export_json(subs, REF))
        html_text = export_html(subs, REF)
        self.assertIn("A&lt;B&gt;", html_text)  # escaped, not raw markup
        out = self.dir / "out.csv"
        write_output(out, csv_text, force=False)
        with self.assertRaises(AuditError):
            write_output(out, csv_text, force=False)
        write_output(out, csv_text, force=True)

    def test_report_mentions_savings(self):
        subs = [make(name="Old", amount="10", last_used=date(2026, 1, 1))]
        report = build_report(subs, REF)
        self.assertIn("Cancelling all of them saves 120.00 USD/year", report)
        self.assertIn("Zeraig Amine", report)


if __name__ == "__main__":
    unittest.main()
