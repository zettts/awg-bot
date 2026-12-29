"""Persistent, idempotent ledger for recurring billing; no network operations.

Callers must own the transaction when invoking these functions. This module is
not wired into checkout until provider callbacks and cancellation are ready.
"""

import calendar
import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import urlsplit

TRIAL_SECONDS = 7 * 24 * 60 * 60
PERIODS = frozenset((1, 3, 6, 12))
INTERVALS = {1: 'month', 3: 'quarter', 6: 'half_year', 12: 'year'}


def verify_callback(raw_body, timestamp, signature, signing_secret):
    """Verify the exact bytes sent by RollyPay, before parsing JSON."""
    if not isinstance(raw_body, bytes) or not isinstance(timestamp, str) or not timestamp.isascii() or not timestamp.isdigit():
        return False
    if not isinstance(signature, str) or len(signature) != 64 or not isinstance(signing_secret, str) or not signing_secret:
        return False
    message = timestamp.encode('ascii') + b'.' + raw_body
    expected = hmac.new(signing_secret.encode('utf-8'), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.lower())


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS recurring_subscriptions (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(id),
            provider_id TEXT UNIQUE,
            provider_url TEXT,
            status TEXT NOT NULL CHECK(status IN
                ('binding','trial','active','cancel_pending','cancelled')),
            months INTEGER NOT NULL CHECK(months IN (1,3,6,12)),
            first_amount INTEGER NOT NULL CHECK(first_amount > 0),
            regular_amount INTEGER NOT NULL CHECK(regular_amount >= first_amount),
            promo_code TEXT,
            partner_id TEXT,
            commission_percent INTEGER NOT NULL DEFAULT 0,
            device_name TEXT NOT NULL,
            consent_at INTEGER NOT NULL,
            trial_started_at INTEGER,
            trial_fulfilled_at INTEGER,
            trial_eligible INTEGER NOT NULL DEFAULT 1,
            first_charge_due_at INTEGER,
            next_charge_at INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recurring_debits (
            id TEXT PRIMARY KEY,
            subscription_id TEXT NOT NULL REFERENCES recurring_subscriptions(id),
            due_at INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK(amount > 0),
            idempotency_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK(status IN
                ('reserved','pending','review','paid','failed')),
            provider_payment_id TEXT UNIQUE,
            provider_debit_id TEXT UNIQUE,
            fulfilled_at INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(subscription_id, due_at)
        );
        CREATE INDEX IF NOT EXISTS idx_recurring_due
            ON recurring_subscriptions(status,next_charge_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_recurring_open_account
            ON recurring_subscriptions(account_id) WHERE status != 'cancelled';
        CREATE TABLE IF NOT EXISTS recurring_trial_history (
            account_id TEXT PRIMARY KEY REFERENCES accounts(id),
            started_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recurring_callback_events (
            digest TEXT PRIMARY KEY,
            payment_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            processed_at INTEGER,
            last_error TEXT
        );
    """)
    subscription_columns = {row[1] for row in connection.execute("PRAGMA table_info(recurring_subscriptions)")}
    if "trial_fulfilled_at" not in subscription_columns:
        connection.execute("ALTER TABLE recurring_subscriptions ADD COLUMN trial_fulfilled_at INTEGER")
    if "commission_percent" not in subscription_columns:
        connection.execute("ALTER TABLE recurring_subscriptions ADD COLUMN commission_percent INTEGER NOT NULL DEFAULT 0")
    if "trial_eligible" not in subscription_columns:
        connection.execute("ALTER TABLE recurring_subscriptions ADD COLUMN trial_eligible INTEGER NOT NULL DEFAULT 1")
    if "first_charge_due_at" not in subscription_columns:
        connection.execute("ALTER TABLE recurring_subscriptions ADD COLUMN first_charge_due_at INTEGER")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(recurring_debits)")}
    if "fulfilled_at" not in columns:
        connection.execute("ALTER TABLE recurring_debits ADD COLUMN fulfilled_at INTEGER")
    if "provider_debit_id" not in columns:
        connection.execute("ALTER TABLE recurring_debits ADD COLUMN provider_debit_id TEXT")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_recurring_provider_debit ON recurring_debits(provider_debit_id)")


def confirm_binding(connection, subscription_id, provider_state, billing_status, now):
    """Start trial once, only after the provider confirms binding."""
    if provider_state != "active" or billing_status != "enabled":
        return False
    row = connection.execute("SELECT * FROM recurring_subscriptions WHERE id=? AND status='binding'", (subscription_id,)).fetchone()
    if not row:
        return False
    eligible = bool(row['trial_eligible']) and trial_available(connection, row['account_id'])
    if eligible:
        connection.execute("INSERT INTO recurring_trial_history(account_id,started_at) VALUES(?,?)", (row['account_id'], now))
        result = connection.execute("""UPDATE recurring_subscriptions SET status='trial',trial_started_at=?,
            first_charge_due_at=?,next_charge_at=?,updated_at=? WHERE id=? AND status='binding'""",
            (now, now + TRIAL_SECONDS, now + TRIAL_SECONDS, now, subscription_id))
    else:
        result = connection.execute("""UPDATE recurring_subscriptions SET status='active',trial_eligible=0,
            trial_fulfilled_at=?,first_charge_due_at=?,next_charge_at=?,updated_at=? WHERE id=? AND status='binding'""",
            (now, now, now, now, subscription_id))
    return result.rowcount == 1


def trial_available(connection, account_id):
    return not bool(connection.execute("SELECT 1 FROM recurring_trial_history WHERE account_id=?", (account_id,)).fetchone())


def create_binding(connection, *, subscription_id, account_id, months, first_amount,
                   regular_amount, promo_code, partner_id, device_name, consent, now, commission_percent=0, trial_eligible=True):
    """Save the agreed terms before any provider request is sent."""
    if consent is not True:
        raise ValueError('explicit recurring consent required')
    if months not in PERIODS or type(first_amount) is not int or type(regular_amount) is not int:
        raise ValueError('invalid tariff')
    if first_amount <= 0 or regular_amount < first_amount:
        raise ValueError('invalid tariff amount')
    if first_amount != regular_amount and not promo_code:
        raise ValueError('discount requires a promo code')
    if not isinstance(device_name, str) or not device_name.strip():
        raise ValueError('device name required')
    existing = connection.execute("SELECT * FROM recurring_subscriptions WHERE account_id=? AND status != 'cancelled'", (account_id,)).fetchone()
    if existing:
        return existing, False
    connection.execute("""INSERT INTO recurring_subscriptions
        (id,account_id,status,months,first_amount,regular_amount,promo_code,partner_id,device_name,commission_percent,trial_eligible,
         consent_at,created_at,updated_at)
        VALUES (?,?,'binding',?,?,?,?,?,?,?,?,?,?,?)""",
        (subscription_id, account_id, months, first_amount, regular_amount, promo_code or None,
         partner_id, device_name, commission_percent, int(trial_eligible and trial_available(connection, account_id)), now, now, now))
    return connection.execute("SELECT * FROM recurring_subscriptions WHERE id=?", (subscription_id,)).fetchone(), True


def binding_request(subscription, terminal_id):
    """Build stable provider request from the saved, consented price snapshot."""
    months = subscription['months']
    if months not in PERIODS or not terminal_id:
        raise ValueError('invalid subscription configuration')
    account_id = subscription['account_id']
    if not isinstance(account_id, str) or not account_id:
        raise ValueError('invalid account id')
    # RollyPay recommends a short Latin/alphanumeric payer_id. Internal account
    # ids are UUIDs with hyphens, so derive a stable provider-safe identifier.
    payer_id = 'tv' + hashlib.sha256(account_id.encode('utf-8')).hexdigest()[:24]
    return {
        'terminal_id': terminal_id,
        'payer_id': payer_id,
        'display_amount_rub': f"{subscription['regular_amount']:.2f}",
        'display_interval': INTERVALS[months],
    }, f"topvpn-bind-{subscription['id']}"


def send_binding(subscription, terminal_id, request):
    payload, key = binding_request(subscription, terminal_id)
    return request('POST', 'subscriptions', payload, idempotency_key=key)


def send_debit(subscription, debit, request):
    """Caller must serialize with cancellation and persist reservation first."""
    if subscription['status'] not in ('trial', 'active') or not subscription['provider_id']:
        raise ValueError('subscription cannot be charged')
    if debit['subscription_id'] != subscription['id'] or debit['status'] not in ('reserved', 'pending'):
        raise ValueError('debit cannot be submitted')
    if debit['due_at'] != subscription['next_charge_at']:
        raise ValueError('debit period mismatch')
    return request('POST', 'subscriptions/' + subscription['provider_id'] + '/debits',
                   {'amount': f"{debit['amount']:.2f}"}, idempotency_key=debit['idempotency_key'])


def send_cancellation(subscription, request):
    if subscription['status'] != 'cancel_pending' or not subscription['provider_id']:
        raise ValueError('subscription cannot be cancelled remotely')
    return request('POST', 'subscriptions/' + subscription['provider_id'] + '/stop')


def record_provider_debit(connection, debit_id, subscription, response, now):
    from decimal import Decimal, InvalidOperation
    row = connection.execute("SELECT * FROM recurring_debits WHERE id=?", (debit_id,)).fetchone()
    if not row or row['subscription_id'] != subscription['id'] or not isinstance(response, dict):
        raise ValueError('debit mismatch')
    remote_id = response.get('id')
    if not isinstance(remote_id, str) or not remote_id or response.get('subscription_id') != subscription['provider_id']:
        raise ValueError('provider debit mismatch')
    if row['provider_debit_id'] and row['provider_debit_id'] != remote_id:
        raise ValueError('provider debit identifier mismatch')
    try:
        amount = Decimal(str(response.get('amount_rub')))
    except InvalidOperation as exc:
        raise ValueError('invalid debit amount') from exc
    if amount != Decimal(row['amount']):
        raise ValueError('debit amount mismatch')
    remote_status = response.get('status')
    statuses = {'requested': 'pending', 'pending': 'pending', 'succeeded': 'pending',
                'failed': 'failed', 'review': 'review'}
    if remote_status not in statuses:
        raise ValueError('unknown debit status')
    payment_id = response.get('payment_id') if remote_status == 'succeeded' else None
    if remote_status == 'succeeded' and (not isinstance(payment_id, str) or not payment_id):
        raise ValueError('successful debit missing payment id')
    if row['status'] != 'paid':
        connection.execute("""UPDATE recurring_debits SET provider_debit_id=?,status=?,updated_at=? WHERE id=?""",
                           (remote_id, statuses[remote_status], now, debit_id))
    return payment_id


def save_binding_response(connection, subscription_id, response, now):
    """Save provider identifier and URL; never restart an existing trial."""
    provider_id = response.get('id') if isinstance(response, dict) else None
    url = response.get('pay_url') if isinstance(response, dict) else None
    if not isinstance(provider_id, str) or not provider_id:
        raise ValueError('missing provider identifier')
    if not isinstance(url, str) or urlsplit(url).scheme != 'https' or not urlsplit(url).hostname:
        raise ValueError('invalid provider URL')
    row = connection.execute("SELECT * FROM recurring_subscriptions WHERE id=?", (subscription_id,)).fetchone()
    if not row or row['status'] not in ('binding', 'cancel_pending'):
        raise ValueError('subscription not awaiting binding')
    if row['provider_id'] and row['provider_id'] != provider_id:
        raise ValueError('provider identifier mismatch')
    connection.execute("""UPDATE recurring_subscriptions SET provider_id=?,provider_url=?,updated_at=?
        WHERE id=? AND status IN ('binding','cancel_pending')""", (provider_id, url, now, subscription_id))


def reserve_due_debit(connection, subscription_id, debit_id, now):
    """Reserve one debit for the current period. Must run in a write transaction."""
    subscription = connection.execute(
        "SELECT * FROM recurring_subscriptions WHERE id=?", (subscription_id,)
    ).fetchone()
    if not subscription or subscription["status"] not in ("trial", "active"):
        return None
    due = subscription["next_charge_at"]
    if due is None or due > now:
        return None
    amount = subscription["first_amount"] if due == subscription["first_charge_due_at"] else subscription["regular_amount"]
    key = f"topvpn-{subscription_id}-{due}"
    connection.execute("""
        INSERT OR IGNORE INTO recurring_debits
            (id,subscription_id,due_at,amount,idempotency_key,status,created_at,updated_at)
        VALUES(?,?,?,?,?,'reserved',?,?)
    """, (debit_id, subscription_id, due, amount, key, now, now))
    return connection.execute(
        "SELECT * FROM recurring_debits WHERE subscription_id=? AND due_at=?",
        (subscription_id, due),
    ).fetchone()


def request_cancellation(connection, subscription_id, now):
    """Prevent further reservations before requesting cancellation remotely."""
    return connection.execute("""
        UPDATE recurring_subscriptions SET status='cancel_pending',updated_at=?
         WHERE id=? AND status IN ('binding','trial','active')
    """, (now, subscription_id)).rowcount == 1


def record_provider_payment(connection, debit_id, payment, expected_subscription_id, now):
    """Accept only a matching, verified provider payment; caller verifies via API.

    Entitlement provisioning is deliberately separate. Marking a debit paid must
    never itself extend a subscription or schedule the next debit.
    """
    debit = connection.execute("""
        SELECT d.*, s.provider_id FROM recurring_debits d
        JOIN recurring_subscriptions s ON s.id=d.subscription_id WHERE d.id=?
    """, (debit_id,)).fetchone()
    if not isinstance(expected_subscription_id, str) or not expected_subscription_id or not debit or debit["provider_id"] != expected_subscription_id:
        raise ValueError("subscription mismatch")
    if not isinstance(payment, dict) or payment.get("subscription_id") != expected_subscription_id:
        raise ValueError("provider subscription mismatch")
    payment_id = payment.get("payment_id") or payment.get("id")
    if not isinstance(payment_id, str) or not payment_id:
        raise ValueError("missing payment identifier")
    if str(payment.get("status", "")).lower() != "paid":
        return False
    currency = payment.get("payment_currency") or payment.get("currency")
    if currency != "RUB":
        raise ValueError("payment currency mismatch")
    from decimal import Decimal, InvalidOperation
    try:
        amount = Decimal(str(payment.get("amount")))
    except InvalidOperation as exc:
        raise ValueError("invalid payment amount") from exc
    if amount != Decimal(debit["amount"]):
        raise ValueError("payment amount mismatch")
    if debit["provider_payment_id"] and debit["provider_payment_id"] != payment_id:
        raise ValueError("payment identifier mismatch")
    if debit["status"] == "paid":
        return False
    connection.execute("""UPDATE recurring_debits
        SET status='paid',provider_payment_id=?,updated_at=? WHERE id=?""",
        (payment_id, now, debit_id))
    return True


def complete_fulfillment(connection, debit_id, new_expiry, now):
    """Advance billing only after access provisioning has succeeded.

    Both the entitlement update and this function must commit in the same
    transaction. A cancelled subscription is never reactivated by late success.
    """
    debit = connection.execute("SELECT * FROM recurring_debits WHERE id=?", (debit_id,)).fetchone()
    if not debit or debit["status"] != "paid":
        raise ValueError("payment not verified")
    if debit["fulfilled_at"] is not None:
        return False
    if not isinstance(new_expiry, int) or new_expiry <= debit["due_at"]:
        raise ValueError("invalid entitlement expiry")
    connection.execute("UPDATE recurring_debits SET fulfilled_at=?,updated_at=? WHERE id=?",
                       (now, now, debit_id))
    connection.execute("""UPDATE recurring_subscriptions
        SET status='active',next_charge_at=?,updated_at=?
        WHERE id=? AND status IN ('trial','active') AND next_charge_at=?""",
        (new_expiry, now, debit["subscription_id"], debit["due_at"]))
    return True


def add_months(timestamp, months):
    if months not in PERIODS:
        raise ValueError("invalid tariff period")
    dt = datetime.fromtimestamp(timestamp, timezone.utc)
    month_index = dt.year * 12 + dt.month - 1 + months
    year, month0 = divmod(month_index, 12)
    day = min(dt.day, calendar.monthrange(year, month0 + 1)[1])
    return int(dt.replace(year=year, month=month0 + 1, day=day).timestamp())
