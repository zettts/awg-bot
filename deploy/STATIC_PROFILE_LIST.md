# Static profile list fix — 2026-12-19

The Telegram callback `static_profile_list` was failing because the bot sent the full AWG config inside a Markdown photo caption. Config strings contain Markdown control characters and exceeded Telegram's caption parsing constraints; Telegram returned `can't parse entities` from `handlers.py`.

The handler now sends each profile QR with an HTML-escaped name, then sends the matching `.conf` as a separate document. Filenames are sanitized, and the callback is acknowledged before profile lookup. Existing static profiles remain in `users.db`.

- Code commit: `30fcf13` (`Fix static profile listing markup`).
- Deployed to Oracle `/home/ubuntu/awg-bot/src/handlers.py` on 2026-12-19; `awgbot.service` restarted and is active.
- Pre-deploy handler backup: `/home/ubuntu/awg-bot/src/handlers.py.bak-20261219`.
- No secrets or profile configuration contents are stored in this note.
