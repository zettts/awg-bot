#!/usr/bin/env python3
"""One-time, transactional import of legacy Telegram users into TopVPN account DB."""
import argparse
import datetime as dt
import hashlib
import json
import secrets
import sqlite3
import uuid


def ts(value):
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    parsed = dt.datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp())


def parse_profile(raw):
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def config_value(config, key):
    prefix = key + " ="
    for line in config.splitlines():
        if line.startswith(prefix):
            return line.split("=", 1)[1].strip()
    return ""


def create_guest_account(db, tid, registration_date, subscription_end):
    account_id = str(uuid.uuid4())
    username = f"tg_{tid}"
    suffix = 0
    while db.execute("SELECT 1 FROM accounts WHERE username=? COLLATE NOCASE", (username,)).fetchone():
        suffix += 1
        username = f"tg_{tid}_{suffix}"
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    token_hash = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
    db.execute("INSERT INTO accounts(id,username,token_hash,status,created_at,updated_at,subscription_expires_at) VALUES(?,?,?,?,?,?,?)",
               (account_id, username, token_hash, "active", ts(registration_date) or now,
                now, ts(subscription_end)))
    db.execute("INSERT INTO telegram_links(telegram_id,account_id,created_at) VALUES(?,?,?)", (tid, account_id, now))
    return account_id


def run(account_path, bot_path, panel_path, archive_bot_path=None):
    db = sqlite3.connect(account_path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("ATTACH DATABASE ? AS legacy", (bot_path,))
    panel = sqlite3.connect(f"file:{panel_path}?mode=ro", uri=True)
    panel.row_factory = sqlite3.Row
    clients = panel.execute("SELECT email,wg_public_key,wg_allowed_ips,uuid FROM clients").fetchall()
    imported = linked = devices = 0
    try:
        db.execute("BEGIN IMMEDIATE")
        existing_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ("users", "static_profiles", "pricing_tiers"):
            if name not in existing_tables:
                ddl = db.execute("SELECT sql FROM legacy.sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
                if not ddl:
                    continue
                db.execute(ddl[0])
            cols = [r[1] for r in db.execute(f"PRAGMA legacy.table_info({name})")]
            quoted = ",".join('"' + c.replace('"', '""') + '"' for c in cols)
            db.execute(f"INSERT OR IGNORE INTO main.{name} ({quoted}) SELECT {quoted} FROM legacy.{name}")

        users = db.execute("SELECT * FROM legacy.users ORDER BY id").fetchall()
        user_columns = {r[1] for r in db.execute("PRAGMA table_info(users)")}
        for column in ("vless_profile_id", "vless_profile_data"):
            if column not in user_columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
        for user in users:
            tid = int(user["telegram_id"])
            link = db.execute("SELECT account_id FROM telegram_links WHERE telegram_id=?", (tid,)).fetchone()
            if link:
                account_id = link["account_id"]
                linked += 1
            else:
                account_id = create_guest_account(db, tid, user["registration_date"], user["subscription_end"])
                imported += 1

            profile = parse_profile(user["awg_profile_data"])
            config = profile.get("config", "") if isinstance(profile, dict) else ""
            if not config:
                continue
            peer = config_value(config, "PublicKey")
            address = config_value(config, "Address").split(",", 1)[0].strip()
            client_id = str(profile.get("client_id", ""))
            matches = [c for c in clients if (peer and c["wg_public_key"] == peer)
                       or (address and address in (c["wg_allowed_ips"] or ""))
                       or (client_id and c["uuid"] == client_id)]
            unique = {c["email"]: c for c in matches}
            if len(unique) != 1:
                raise RuntimeError(f"Telegram user profile mapping is not unique (user row {user['id']})")
            email = next(iter(unique))
            if not db.execute("SELECT 1 FROM devices WHERE xui_email=?", (email,)).fetchone():
                name = (user["full_name"] or "Telegram")[:40]
                name = name or "Telegram"
                # Device names must be unique within the new account.
                if db.execute("SELECT 1 FROM devices WHERE account_id=? AND display_name=? COLLATE NOCASE", (account_id, name)).fetchone():
                    name = f"Telegram {tid}"
                now = int(dt.datetime.now(dt.timezone.utc).timestamp())
                db.execute("INSERT INTO devices(id,account_id,xui_email,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           (str(uuid.uuid4()), account_id, email, name, now, now))
                devices += 1

        if archive_bot_path:
            db.execute("ATTACH DATABASE ? AS archive", (archive_bot_path,))
            archive_columns = {r[1] for r in db.execute("PRAGMA archive.table_info(users)")}
            if "telegram_id" not in archive_columns:
                raise RuntimeError("Archive bot database has no telegram_id column")
            for user in db.execute("SELECT * FROM archive.users").fetchall():
                tid = int(user["telegram_id"])
                current_user = db.execute("SELECT 1 FROM legacy.users WHERE telegram_id=?", (tid,)).fetchone()
                archive_data = {key: user[key] for key in ("vless_profile_id", "vless_profile_data") if key in archive_columns}
                if current_user:
                    if archive_data:
                        db.execute("UPDATE users SET vless_profile_id=COALESCE(vless_profile_id,?), vless_profile_data=COALESCE(vless_profile_data,?) WHERE telegram_id=?",
                                   (archive_data.get("vless_profile_id"), archive_data.get("vless_profile_data"), tid))
                    continue
                if not db.execute("SELECT 1 FROM users WHERE telegram_id=?", (tid,)).fetchone():
                    db.execute("INSERT INTO users(telegram_id,full_name,username,registration_date,subscription_end,awg_profile_data,is_admin,notified) VALUES(?,?,?,?,?,NULL,?,?)",
                               (tid, user["full_name"], user["username"], user["registration_date"],
                                user["subscription_end"], int(user["is_admin"] or 0), int(user["notified"] or 0)))
                if archive_data:
                    db.execute("UPDATE users SET vless_profile_id=COALESCE(vless_profile_id,?), vless_profile_data=COALESCE(vless_profile_data,?) WHERE telegram_id=?",
                               (archive_data.get("vless_profile_id"), archive_data.get("vless_profile_data"), tid))
                if not db.execute("SELECT 1 FROM telegram_links WHERE telegram_id=?", (tid,)).fetchone():
                    create_guest_account(db, tid, user["registration_date"], user["subscription_end"])
                    imported += 1

        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        panel.close()
        db.close()
    return len(users), imported, linked, devices


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", required=True)
    parser.add_argument("--bot", required=True)
    parser.add_argument("--panel", required=True)
    parser.add_argument("--archive-bot")
    args = parser.parse_args()
    print("legacy_users,accounts_created,already_linked,devices_imported", *run(args.accounts, args.bot, args.panel, args.archive_bot), sep=",")
