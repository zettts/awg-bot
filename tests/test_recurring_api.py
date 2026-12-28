import http.client
import hashlib
import hmac
import json
import pathlib
import runpy
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch


class RecurringApiTests(unittest.TestCase):
    def test_one_off_callback_verifies_invoice_and_grants_once(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path)); process = namespace['process_rollypay_event']; g = process.__globals__
        clients = {}
        def get_client(email): return {'client':clients[email]} if email in clients else None
        def xui_request(method, route, payload=None):
            client=payload['client'];clients[client['email']]=client.copy()
        def update(email, **changes):
            if email not in clients:return False
            clients[email].update(changes);return True
        payment = {'payment_id':'provider-payment','order_id':'order','amount':'300.00','payment_currency':'RUB','status':'paid','test':False}
        with tempfile.TemporaryDirectory() as directory:
            g['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db');g['initialize']()
            g['xui_get_client']=get_client;g['xui_request']=xui_request;g['update_xui_client']=update
            g['rollypay_request']=lambda *args,**kwargs: payment.copy()
            with g['db']() as db:
                db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at) VALUES('a','username','token','active',1,1)")
                db.execute("""INSERT INTO payments(id,account_id,provider_id,order_id,months,platform,amount,status,test,created_at,updated_at,device_name)
                    VALUES('p','a','provider-payment','order',1,'universal',300,'created',0,1,1,'phone')""")
                db.executemany("INSERT INTO recurring_callback_events(digest,payment_id,event_type,created_at) VALUES(?,'provider-payment','payment.paid',1)", [('e1',),('e2',)])
            payment['amount']='301.00'
            with self.assertRaises(ValueError):process('e1')
            payment['amount']='300.00'
            process('e1')
            with g['db']() as db: expiry=db.execute("SELECT subscription_expires_at FROM accounts WHERE id='a'").fetchone()[0]
            process('e2')
            with g['db']() as db:
                self.assertEqual(db.execute("SELECT subscription_expires_at FROM accounts WHERE id='a'").fetchone()[0],expiry)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM devices").fetchone()[0],1)

    def test_pending_debit_is_reconciled_after_cancellation_without_resending(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        process = namespace['process_recurring_subscription']
        g = process.__globals__
        calls, settled = [], []
        def provider(method, route, payload=None, **kwargs):
            calls.append((method, route))
            if '/debits?' in route:
                return {'items':[{'id':'remote-debit', 'subscription_id':'provider-sub', 'amount_rub':'300.00', 'status':'succeeded', 'payment_id':'payment'}]}
            if route == 'payments/payment':
                return {'id':'payment', 'subscription_id':'provider-sub', 'status':'paid', 'amount':'300.00', 'currency':'RUB'}
            raise AssertionError(route)
        with tempfile.TemporaryDirectory() as directory:
            g['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db')
            g['initialize']()
            g['rollypay_request'] = provider
            g['refresh_recurring_binding'] = lambda _: None
            g['settle_recurring_debit'] = lambda sub, debit: settled.append(debit['id']) or True
            ledger = g['recurring_ledger']
            with g['db']() as db:
                db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at) VALUES('a','username','token','active',1,1)")
                ledger.create_binding(db, subscription_id='s', account_id='a', months=1,
                    first_amount=300, regular_amount=300, promo_code=None, partner_id=None,
                    device_name='phone', consent=True, now=100)
                db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub' WHERE id='s'")
                ledger.confirm_binding(db, 's', 'active', 'enabled', 1000)
                ledger.reserve_due_debit(db, 's', 'debit', 1000 + 7 * 86400)
                db.execute("UPDATE recurring_debits SET provider_debit_id='remote-debit',status='pending'")
                db.execute("UPDATE recurring_subscriptions SET status='cancelled' WHERE id='s'")
            process('s')
            self.assertEqual(settled, ['debit'])
            self.assertTrue(all(method == 'GET' for method, _ in calls))

    def test_callback_rejects_bad_signature_and_deduplicates(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        handler = namespace['Handler']
        g = handler._rollypay_callback.__globals__
        with tempfile.TemporaryDirectory() as directory:
            g['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db')
            g['RECURRING_ENABLED'] = True
            g['ROLLYPAY_CALLBACK_ENABLED'] = True
            g['ROLLYPAY_WEBHOOK_SECRET'] = 'secret'
            g['initialize']()
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            raw = b'{"event_type":"payment.paid","payment_id":"pay-1","test":false}'
            signature = hmac.new(b'secret', b'123.' + raw, hashlib.sha256).hexdigest()
            def send(signature_value):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                connection.request('POST', '/v1/rollypay/callback', raw,
                                   {'X-Timestamp': '123', 'X-Signature': signature_value})
                response = connection.getresponse()
                status = response.status
                response.read()
                connection.close()
                return status
            try:
                self.assertEqual(send('0' * 64), 403)
                self.assertEqual(send(signature), 200)
                self.assertEqual(send(signature), 200)
                with g['db']() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM recurring_callback_events').fetchone()[0], 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_simulated_first_debit_extends_once(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        process = namespace['process_recurring_subscription']
        g = process.__globals__
        clients, calls = {}, []
        def get_client(email):
            return {'client': clients[email]} if email in clients else None
        def xui_request(method, route, payload=None):
            client = payload['client']
            clients[client['email']] = client.copy()
        def update(email, **changes):
            if email not in clients:
                return False
            clients[email].update(changes)
            return True
        def provider(method, route, payload=None, **kwargs):
            calls.append((method, route))
            if route.endswith('/debits'):
                second = payload['amount'] == '300.00'
                return {'id': 'provider-debit-2' if second else 'provider-debit', 'subscription_id': 'provider-sub',
                        'amount_rub': payload['amount'], 'status': 'succeeded',
                        'payment_id': 'provider-payment-2' if second else 'provider-payment'}
            if route == 'payments/provider-payment':
                return {'id': 'provider-payment', 'subscription_id': 'provider-sub', 'status': 'paid', 'amount': '270.00', 'currency': 'RUB'}
            if route == 'payments/provider-payment-2':
                return {'id': 'provider-payment-2', 'subscription_id': 'provider-sub', 'status': 'paid', 'amount': '300.00', 'currency': 'RUB'}
            raise AssertionError(route)
        with tempfile.TemporaryDirectory() as directory:
            g['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db')
            g['initialize']()
            g['xui_get_client'] = get_client
            g['xui_request'] = xui_request
            g['update_xui_client'] = update
            g['rollypay_request'] = provider
            ledger = g['recurring_ledger']
            start = int(time.time()) - 7 * 86400 - 60
            with g['db']() as db:
                db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           ('a', 'username', 'token', 'active', 1, 1))
                ledger.create_binding(db, subscription_id='s', account_id='a', months=1,
                    first_amount=270, regular_amount=300, promo_code='SALE', partner_id=None,
                    device_name='phone', consent=True, now=start)
                db.execute("UPDATE recurring_subscriptions SET provider_id='provider-sub' WHERE id='s'")
                ledger.confirm_binding(db, 's', 'active', 'enabled', start)
            self.assertTrue(g['provision_recurring_trial']('s'))
            process('s')
            with g['db']() as db:
                expiry = db.execute("SELECT subscription_expires_at FROM accounts WHERE id='a'").fetchone()[0]
                debit = db.execute('SELECT * FROM recurring_debits').fetchone()
                payment = db.execute('SELECT * FROM payments').fetchone()
                self.assertEqual((debit['status'], payment['amount']), ('paid', 270))
                self.assertIsNotNone(debit['fulfilled_at'])
            process('s')
            with g['db']() as db:
                self.assertEqual(db.execute("SELECT subscription_expires_at FROM accounts WHERE id='a'").fetchone()[0], expiry)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM recurring_debits').fetchone()[0], 1)
            self.assertEqual(calls.count(('POST', 'subscriptions/provider-sub/debits')), 1)
            with g['db']() as db:
                db.execute("UPDATE recurring_subscriptions SET next_charge_at=? WHERE id='s'", (int(time.time()) - 1,))
            process('s')
            with g['db']() as db:
                amounts = [row[0] for row in db.execute('SELECT amount FROM payments ORDER BY created_at,rowid')]
                self.assertEqual(amounts, [270, 300])
            self.assertEqual(calls.count(('POST', 'subscriptions/provider-sub/debits')), 2)

    def test_trial_provision_is_retryable_and_not_extended_twice(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        func = namespace['provision_recurring_trial']
        globals_ = func.__globals__
        clients = {}
        def get_client(email):
            return {'client': clients[email]} if email in clients else None
        def request(method, route, payload=None):
            client = payload['client']
            clients[client['email']] = client.copy()
        def update(email, **changes):
            if email not in clients:
                return False
            clients[email].update(changes)
            return True
        with tempfile.TemporaryDirectory() as directory:
            globals_['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db')
            globals_['initialize']()
            globals_['xui_get_client'] = get_client
            globals_['xui_request'] = request
            globals_['update_xui_client'] = update
            ledger = globals_['recurring_ledger']
            with globals_['db']() as db:
                db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           ('a', 'username', 'token', 'active', 1, 1))
                ledger.create_binding(db, subscription_id='s', account_id='a', months=1,
                    first_amount=300, regular_amount=300, promo_code=None, partner_id=None,
                    device_name='phone', consent=True, now=100)
                ledger.confirm_binding(db, 's', 'active', 'enabled', 1000)
            self.assertTrue(func('s'))
            self.assertTrue(func('s'))
            self.assertEqual(clients['username']['expiryTime'], (1000 + 7 * 86400) * 1000)
            with globals_['db']() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM devices').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT subscription_expires_at FROM accounts').fetchone()[0], 1000 + 7 * 86400)

    def test_binding_and_cancellation_using_fake_provider(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        handler = namespace['Handler']
        globals_ = handler._recurring_create.__globals__
        calls = []
        remote = {'state': 'active', 'billing_status': 'enabled'}
        def provider(method, route, payload=None, **kwargs):
            calls.append((method, route, payload, kwargs))
            if route == 'subscriptions':
                return {'id': 'provider-sub', 'pay_url': 'https://pay.example/bind'}
            if route.endswith('/stop'):
                remote.update(state='stop', billing_status='stopped')
                return {'ok': True}
            return remote.copy()
        with tempfile.TemporaryDirectory() as directory:
            globals_['DB_PATH'] = str(pathlib.Path(directory) / 'accounts.db')
            globals_['RECURRING_ENABLED'] = True
            globals_['ROLLYPAY_CALLBACK_ENABLED'] = True
            globals_['ROLLYPAY_WEBHOOK_SECRET'] = 'test-secret'
            globals_['ROLLYPAY_TERMINAL_ID'] = 'terminal'
            globals_['rollypay_request'] = provider
            globals_['provision_recurring_trial'] = lambda _: True
            globals_['initialize']()
            token = 'a' * 40
            with globals_['db']() as db:
                db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           ('account', 'username', globals_['token_digest'](token), 'active', 1, 1))
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def post(route, data):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                connection.request('POST', route, json.dumps(data), {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
                response = connection.getresponse()
                result = response.status, json.loads(response.read())
                connection.close()
                return result
            try:
                status, body = post('/v1/recurring', {'months': 1, 'deviceName': 'phone', 'consent': True,
                                                       'expectedFirstAmount': 300, 'expectedRegularAmount': 300, 'expectedTrialAvailable': True})
                self.assertEqual(status, 200)
                self.assertEqual(body['subscription']['firstAmount'], 300)
                self.assertEqual(body['subscription']['payUrl'], 'https://pay.example/bind')
                self.assertEqual(calls[0][2]['display_amount_rub'], '300.00')
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                connection.request('GET', '/v1/recurring', headers={'Authorization': 'Bearer ' + token})
                response = connection.getresponse()
                body = json.loads(response.read())
                connection.close()
                self.assertEqual(body['subscription']['status'], 'trial')
                self.assertEqual(body['subscription']['nextChargeAt'] - body['subscription']['trialStartedAt'], 7 * 86400)
                status, body = post('/v1/recurring/cancel', {})
                self.assertEqual(status, 200)
                self.assertEqual(body['subscription']['status'], 'cancelled')
                self.assertEqual(len(calls), 4)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_unfinished_recurring_endpoints_are_disabled(self):
        path = pathlib.Path(__file__).resolve().parents[1] / 'server' / 'topvpn-account-api'
        namespace = runpy.run_path(str(path))
        server = ThreadingHTTPServer(('127.0.0.1', 0), namespace['Handler'])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch('urllib.request.urlopen') as provider:
                for method, route in [('GET', '/v1/recurring'), ('POST', '/v1/recurring'), ('POST', '/v1/recurring/cancel')]:
                    connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                    connection.request(method, route, body='{}' if method == 'POST' else None)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 503)
                    self.assertIn(b'recurring_not_ready', response.read())
                    connection.close()
                provider.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
