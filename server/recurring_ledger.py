"""Persistent, idempotent ledger for recurring billing; no network operations.

Callers must own the transaction when invoking these functions. This module is
not wired into checkout until provider callbacks and cancellation are ready.
"""

import calendar
from datetime import datetime, timezone

TRIAL_SECONDS = 7 * 24 * 60 * 60
PERIODS = frozenset((1, 3, 6, 12))


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS recurring_subscriptions (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL UNIQUE REFERENCES accounts(id),
            provider_id TEXT UNIQUE,
            provider_url TEXT,
            status TEXT NOT NULL CHECK(status IN
                ('binding','trial','active','cancel_pending','cancelled')),
            months INTEGER NOT NULL CHECK(months IN (1,3,6,12)),
            first_amount INTEGER NOT NULL CHECK(first_amount > 0),
            regular_amount INTEGER NOT NULL CHECK(regular_amount >= first_amount),
            promo_code TEXT,
            partner_id TEXT,
            device_name TEXT NOT NULL,
            consent_at INTEGER NOT NULL,
            trial_started_at INTEGER,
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
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(subscription_id, due_at)
        );
        CREATE INDEX IF NOT EXISTS idx_recurring_due
            ON recurring_subscriptions(status,next_charge_at);
    """)


def confirm_binding(connection, subscription_id, provider_state, billing_status, now):
    """Start trial once, only after the provider confirms binding."""
    if provider_state != "active" or billing_status != "enabled":
        return False
    result = connection.execute("""
        UPDATE recurring_subscriptions
           SET status='trial', trial_started_at=?, next_charge_at=?, updated_at=?
         WHERE id=? AND status='binding' AND trial_started_at IS NULL
    """, (now, now + TRIAL_SECONDS, now, subscription_id))
    return result.rowcount == 1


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
    amount = subscription["first_amount"] if subscription["status"] == "trial" else subscription["regular_amount"]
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


def add_months(timestamp, months):
    if months not in PERIODS:
        raise ValueError("invalid tariff period")
    dt = datetime.fromtimestamp(timestamp, timezone.utc)
    month_index = dt.year * 12 + dt.month - 1 + months
    year, month0 = divmod(month_index, 12)
    day = min(dt.day, calendar.monthrange(year, month0 + 1)[1])
    return int(dt.replace(year=year, month=month0 + 1, day=day).timestamp())
