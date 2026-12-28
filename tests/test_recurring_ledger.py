import importlib.util
import hashlib
import hmac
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

    def test_new_binding_requires_consent_and_explicit_discount(self):
        self.db.execute("DELETE FROM recurring_subscriptions")
        kwargs = dict(subscription_id='s', account_id='account', months=1,
                      first_amount=300, regular_amount=300, promo_code=None,
                      partner_id=None, device_name='phone', consent=True, now=100)
        with self.assertRaises(ValueError):
            ledger.create_binding(self.db, **{**kwargs, 'consent': False})
        with self.assertRaises(ValueError):
            ledger.create_binding(self.db, **{**kwargs, 'first_amount': 270})
        row, created = ledger.create_binding(self.db, **kwargs)
        self.assertTrue(created)
        self.assertEqual(row['first_amount'], 300)
        same, created = ledger.create_binding(self.db, **{**kwargs, 'subscription_id': 'other'})
        self.assertFalse(created)
        self.assertEqual(same['id'], 's')

    def test_rebinding_after_cancellation_does_not_repeat_trial(self):
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        self.db.execute("UPDATE recurring_subscriptions SET status='cancelled' WHERE id='sub'")
        row, created = ledger.create_binding(self.db, subscription_id='second', account_id='account', months=1,
            first_amount=270, regular_amount=300, promo_code='SALE', partner_id=None,
            device_name='phone', consent=True, now=2000)
        self.assertTrue(created)
        self.assertEqual(row['trial_eligible'], 0)
        ledger.confirm_binding(self.db, 'second', 'active', 'enabled', 3000)
        row = self.db.execute("SELECT * FROM recurring_subscriptions WHERE id='second'").fetchone()
        self.assertEqual((row['status'], row['next_charge_at']), ('active', 3000))
        debit = ledger.reserve_due_debit(self.db, 'second', 'second-debit', 3000)
        self.assertEqual(debit['amount'], 270)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recurring_trial_history').fetchone()[0], 1)

    def test_binding_request_is_stable_and_shows_regular_price(self):
        sub = self.db.execute("SELECT * FROM recurring_subscriptions").fetchone()
        request, key = ledger.binding_request(sub, 'terminal')
        self.assertEqual(request['display_amount_rub'], '850.00')
        self.assertEqual(request['display_interval'], 'quarter')
        self.assertEqual(key, 'topvpn-bind-sub')
        with self.assertRaises(ValueError):
            ledger.save_binding_response(self.db, 'sub', {'id': 'provider', 'pay_url': 'http://example.com'}, 101)
        ledger.save_binding_response(self.db, 'sub', {'id': 'provider', 'pay_url': 'https://pay.example/path'}, 101)
        with self.assertRaises(ValueError):
            ledger.save_binding_response(self.db, 'sub', {'id': 'other', 'pay_url': 'https://pay.example/path'}, 102)

    def test_callback_signature_uses_raw_bytes(self):
        raw = b'{"status": "paid"}'
        signature = hmac.new(b'secret', b'123.' + raw, hashlib.sha256).hexdigest()
        self.assertTrue(ledger.verify_callback(raw, '123', signature, 'secret'))
        self.assertFalse(ledger.verify_callback(b'{"status":"paid"}', '123', signature, 'secret'))
        self.assertFalse(ledger.verify_callback(raw, '124', signature, 'secret'))
        self.assertFalse(ledger.verify_callback(raw, '123', signature, ''))

    def test_debit_submission_reuses_persisted_key_and_refuses_cancellation(self):
        self.db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub'")
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        debit = ledger.reserve_due_debit(self.db, 'sub', 'debit', 1000 + 7 * 86400)
        sub = self.db.execute("SELECT * FROM recurring_subscriptions").fetchone()
        calls = []
        def request(*args, **kwargs):
            calls.append((args, kwargs))
            return {'status': 'pending'}
        ledger.send_debit(sub, debit, request)
        ledger.send_debit(sub, debit, request)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][0][2], {'amount': '765.00'})
        ledger.request_cancellation(self.db, 'sub', 2000)
        cancelled = self.db.execute("SELECT * FROM recurring_subscriptions").fetchone()
        with self.assertRaises(ValueError):
            ledger.send_debit(cancelled, debit, request)

    def test_provider_debit_requires_matching_subscription_amount_and_payment(self):
        self.db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub'")
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        ledger.reserve_due_debit(self.db, 'sub', 'debit', 1000 + 7 * 86400)
        sub = self.db.execute("SELECT * FROM recurring_subscriptions").fetchone()
        remote = {'id': 'remote', 'subscription_id': 'provider-sub', 'amount_rub': '765.00', 'status': 'pending'}
        self.assertIsNone(ledger.record_provider_debit(self.db, 'debit', sub, remote, 1))
        with self.assertRaises(ValueError):
            ledger.record_provider_debit(self.db, 'debit', sub, {**remote, 'amount_rub': '850'}, 2)
        with self.assertRaises(ValueError):
            ledger.record_provider_debit(self.db, 'debit', sub, {**remote, 'status': 'succeeded'}, 2)
        self.assertEqual(ledger.record_provider_debit(self.db, 'debit', sub, {**remote, 'status': 'succeeded', 'payment_id': 'paid-id'}, 3), 'paid-id')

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
        payment = {'id': 'payment', 'subscription_id': 'provider-sub', 'status': 'paid', 'amount': '765.00', 'currency': 'RUB'}
        with self.assertRaises(ValueError):
            ledger.record_provider_payment(self.db, 'd', {**payment, 'amount': '850.00'}, 'provider-sub', 9)
        with self.assertRaises(ValueError):
            ledger.record_provider_payment(self.db, 'd', {**payment, 'subscription_id': 'another'}, 'provider-sub', 9)
        self.assertFalse(ledger.record_provider_payment(self.db, 'd', {**payment, 'status': 'pending'}, 'provider-sub', 9))
        self.assertTrue(ledger.record_provider_payment(self.db, 'd', payment, 'provider-sub', 10))
        self.assertFalse(ledger.record_provider_payment(self.db, 'd', payment, 'provider-sub', 11))
        self.assertEqual(self.db.execute("SELECT status FROM recurring_subscriptions").fetchone()[0], 'trial')

    def test_late_payment_does_not_reverse_cancellation(self):
        self.db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub'")
        ledger.confirm_binding(self.db, 'sub', 'active', 'enabled', 1000)
        due = 1000 + 7 * 86400
        ledger.reserve_due_debit(self.db, 'sub', 'd', due)
        ledger.request_cancellation(self.db, 'sub', due)
        payment = {'id': 'payment', 'subscription_id': 'provider-sub', 'status': 'paid', 'amount': '765', 'currency': 'RUB'}
        ledger.record_provider_payment(self.db, 'd', payment, 'provider-sub', due)
        self.assertTrue(ledger.complete_fulfillment(self.db, 'd', due + 86400, due))
        self.assertFalse(ledger.complete_fulfillment(self.db, 'd', due + 86400, due))
        self.assertEqual(self.db.execute("SELECT status FROM recurring_subscriptions").fetchone()[0], 'cancel_pending')


if __name__ == '__main__':
    unittest.main()
