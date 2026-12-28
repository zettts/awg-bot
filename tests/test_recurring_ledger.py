import importlib.util
import pathlib
import sqlite3
import unittest
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location(
    "recurring_ledger", pathlib.Path(__file__).resolve().parents[1] / "server" / "recurring_ledger.py")
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)


class RecurringLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY)")
        self.db.execute("INSERT INTO accounts VALUES ('account')")
        ledger.initialize(self.db)
        self.db.execute("""INSERT INTO recurring_subscriptions
            (id,account_id,status,months,first_amount,regular_amount,device_name,
             consent_at,created_at,updated_at)
            VALUES ('sub','account','binding',3,765,850,'phone',100,100,100)""")

    def tearDown(self):
        self.db.close()

    def test_trial_starts_once_after_confirmed_binding(self):
        self.assertFalse(ledger.confirm_binding(self.db, 'sub', 'active', 'pending', 1000))
        self.assertTrue(ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000))
        self.assertFalse(ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 2000))
        sub = self.db.execute("SELECT * FROM recurring_subscriptions").fetchone()
        self.assertEqual(sub['next_charge_at'], 1000 + 7 * 86400)

    def test_reservations_are_idempotent_and_use_first_price(self):
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        due = 1000 + 7 * 86400
        self.assertIsNone(ledger.reserve_due_debit(self.db, 'sub', 'debit1', due - 1))
        first = ledger.reserve_due_debit(self.db, 'sub', 'debit1', due)
        second = ledger.reserve_due_debit(self.db, 'sub', 'debit2', due)
        self.assertEqual((first['id'], first['amount']), ('debit1', 765))
        self.assertEqual(first['idempotency_key'], second['idempotency_key'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM recurring_debits").fetchone()[0], 1)

    def test_cancel_prevents_new_debit(self):
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        self.assertTrue(ledger.request_cancellation(self.db, 'sub', 2000))
        self.assertIsNone(ledger.reserve_due_debit(self.db, 'sub', 'd', 9999999))

    def test_calendar_months(self):
        start = int(datetime(2027, 1, 31, tzinfo=timezone.utc).timestamp())
        expected = int(datetime(2027, 2, 28, tzinfo=timezone.utc).timestamp())
        self.assertEqual(ledger.add_months(start, 1), expected)

    def test_only_matching_confirmed_payment_is_recorded_once(self):
        self.db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub'")
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        ledger.reserve_due_debit(self.db, 'sub', 'd', 1000 + 7 * 86400)
        payment = {'id': 'payment', 'subscription_id': 'provider-sub', 'status': 'paid', 'amount': '765.00'}
        with self.assertRaises(ValueError):
            ledger.record_provider_payment(self.db, 'd', {**payment, 'amount': '850.00'}, 'provider-sub', 9)
        with self.assertRaises(ValueError):
            ledger.record_provider_payment(self.db, 'd', {**payment, 'subscription_id': 'another'}, 'provider-sub', 9)
        self.assertFalse(ledger.record_provider_payment(self.db, 'd', {**payment, 'status': 'pending'}, 'provider-sub', 9))
        self.assertTrue(ledger.record_provider_payment(self.db, 'd', payment, 'provider-sub', 10))
        self.assertFalse(ledger.record_provider_payment(self.db, 'd', payment, 'provider-sub', 11))
        self.assertEqual(self.db.execute("SELECT status FROM recurring_subscriptions").fetchone()[0], 'trial')


if __name__ == '__main__':
    unittest.main()
