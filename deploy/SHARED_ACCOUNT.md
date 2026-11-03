# Shared account Telegram UI

`src/shared_account.py` uses the website Account API for linked users. Loaded
before the legacy router from `setup_handlers`. New users create their account
on topvpn.site, then use Account → Telegram → Привязать Telegram. Private chat only.

The same subscription covers up to five named connections across both interfaces.
Native bot controls list/create/rename/delete, give a named vpn:// key or .conf.
Payments open the website, whose referral attribution and billing remain in charge.
No Telegram/website password is passed through the bot. Each API request resolves
the Telegram ID in the shared account database; unlinking revokes subsequent access.

Configuration in server src/.env (never commit values):
- TOPVPN_ACCOUNT_API_URL=http://10.20.0.2:8090/v1
- TOPVPN_BOT_API_TOKEN=<dedicated matching API secret>

The legacy router remains for existing unlinked users who have legacy profile data.
It is not used to issue a second set of keys for linked users. Old payment/platform
callbacks and Mini App messages from linked users are routed to the shared account.

Rollback backup on OVH: /var/backups/topvpn/shared-20261103-234556.
Restore the previous handler hook and both environments/API code; restart API and
bot. Additional tables can stay, avoiding loss of subsequent account activity.
Detailed backend/API notes live in topvpn-api/TELEGRAM.md.
