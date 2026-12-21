# Shared account database migration

Oracle now uses `/var/lib/topvpn-account/accounts.db` as the one active SQLite
database for the site account API and Telegram bot ORM. `awgbot` receives
`TOPVPN_BOT_DATABASE_URL=sqlite:////var/lib/topvpn-account/accounts.db` from a
systemd drop-in and joins the `topvpn-account` group. The directory is setgid
and group-writable; both services use `UMask=0007`.

The migration imported 16 current Telegram users and 6 users found only in the
older bot database. They received separate passwordless Telegram accounts in
the shared account system; no old Telegram user was matched to an existing
website login. Fourteen current AWG profiles were matched uniquely to live
3x-ui clients and imported as devices. Two historical VLESS profile records
remain only in the legacy `users` table as archived data, not active devices.
Three static profiles and four pricing rows were copied into the shared file.

Post-migration counts: 32 site accounts total, 22 Telegram links, 25 devices,
22 bot compatibility rows, 3 static profiles, and 4 pricing rows. Both
`topvpn-account-api` and `awgbot` were active after the switch; no startup or
SQLite lock errors appeared in the bot journal during verification.

The active bot database files `users.db` and `users.db.old` were removed after
verification. Root-only rollback backups are retained under
`/var/backups/topvpn-unified/` on Oracle. They contain private VPN profile data
and must not be committed to Git.

The migration utility is `tools/migrate_bot_users_to_account_db.py`. It is
transactional, preserves existing linked accounts, matches AWG devices against
the live panel, and accepts an optional archive database. The current API
source from Oracle is kept at `server/topvpn-account-api`.

## Operational note

The bot's compatibility tables (`users`, `static_profiles`, `pricing_tiers`)
remain inside the same physical database for existing admin and handler code.
New bot account flows use the shared account API and `telegram_links`; they do
not create a second SQLite file. Old Telegram users were imported as Telegram
accounts without website passwords. Their existing bot login should continue
through the shared bot API; a website password can be created using the current
one-time registration flow.
