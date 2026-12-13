# BizDocs Sentinel

AI support agent for the BizDocs ERP. Factory staff report issues in a Telegram
group; Sentinel turns them into tickets, investigates the BizDocs code, and
(later phases) prepares tested fixes that only merge with the owner's approval.

This repo contains **no secrets**. The bot token and other keys live only on the
server in `/etc/bizdocs-sentinel/sentinel.env` (root-only, mode 600).

## Status

| Phase | What | State |
|---|---|---|
| 1 | Telegram connectivity, admin lock, group binding, AI notice, message store, outage recovery, auto-start | ✅ built, 24 tests |
| 2 | Download photos/voice/documents, group into tickets | next |
| 3 | English / Tamil / Tanglish understanding, speech-to-text | |
| 4 | Ticket database, classification, duplicates | |
| 5 | Read-only BizDocs investigation | |
| 6 | Fixes in isolated worktrees (needs owner's explicit go) | |
| 7 | Regression tests + approval buttons bound to commit SHA | |
| 8 | Dashboard, release path | |
| 9 | End-to-end scenarios, pilot | |

## Install (Ubuntu 24.04 server, as root)

```bash
curl -fsSL https://raw.githubusercontent.com/padmabushanvasu-crypto/bizdocs-sentinel/main/deploy/install.sh -o install.sh && bash install.sh
```

The installer asks for the bot token (hidden input), checks it with Telegram,
installs a systemd service that restarts on crash and starts on boot, turns on
the firewall and automatic security updates, and prints a one-time claim code.

Then in Telegram:
1. Private chat with the bot: `/claim <code>` → you become the only administrator.
2. In the support group: `/bind` → the bot locks onto that group and posts the AI notice.

## Operating

| Task | Command (on the server) |
|---|---|
| Is it running? | `systemctl status bizdocs-sentinel` |
| Live log | `journalctl -u bizdocs-sentinel -f` |
| Update to latest | `sentinel-update` (prints the rollback command if it fails) |
| Change bot token | `bash install.sh --reset-token` |

Telegram admin commands: `/status`, `/pause`, `/resume`, `/bind`.

## Design decisions (v1)

- **Long polling, not webhooks** — no public web address, no TLS certificate, nothing listening on the internet.
- **Python standard library only** — nothing to break on upgrades; SQLite for storage.
- **Exactly-once** — each Telegram update's effects and the polling offset commit in one transaction; a crash replays the whole update or none of it.
- **Durable outbox** — replies are queued in the database and retried after internet outages; the admin is told if the outage lasted 10+ minutes.
- **Admin by proof, not by name** — the admin is whoever sends the installer's one-time code in a private chat. Five wrong codes lock claiming.
- **One group only** — the bot stores nothing until the admin binds a group, ignores other chats, and leaves any other group it is added to.
- **Telegram text is data, never instructions** — commands are a fixed allow-list; nothing from Telegram is ever executed.
- **Hardened service** — runs as an unprivileged `sentinel` user that can write only to `/var/lib/bizdocs-sentinel`.

## Known limitations

- Phase 1 stores attachments as Telegram file references only; files are downloaded in Phase 2.
- `/status` is the only health view until the dashboard (Phase 8).

## Tests

```bash
python3 -m unittest -v
```
