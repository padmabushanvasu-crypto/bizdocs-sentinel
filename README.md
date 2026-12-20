# BizDocs Sentinel

AI support agent for the BizDocs ERP. Factory staff report issues in a Telegram
group; Sentinel turns them into tickets, investigates the BizDocs code, and
(later phases) prepares tested fixes that only merge with the owner's approval.

This repo contains **no secrets**. The bot token and other keys live only on the
server in `/etc/bizdocs-sentinel/sentinel.env` (root-only, mode 600).

## Status

| Phase | What | State |
|---|---|---|
| 1 | Telegram connectivity, admin lock, group binding, AI notice, message store, outage recovery, auto-start | ✅ live |
| 2 | Download photos/voice/documents, group related messages into draft tickets | ✅ built (41 tests total) |
| 3a | Voice notes → text with Sarvam (Tamil / Tanglish / English) | ✅ built (50 tests total) |
| 3b–4 | Claude reads each draft (text, transcripts, screenshots) → ticket BD-0001, type, priority, duplicates, clarification questions | ✅ built (66 tests total) |
| 5 | Read-only investigation of the BizDocs code → private report | ✅ built (77 tests total) |
| 6 | Fixes in isolated worktrees (needs owner's go + 4 GB server) | next |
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
| Set a key or setting | `sentinel-secret NAME` (e.g. `SARVAM_API_KEY`) |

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

## Phase 2: files and draft tickets

- Photos, voice notes, audio, documents and short videos are downloaded to
  `/var/lib/bizdocs-sentinel/attachments/YYYY/MM/`, named by Sentinel (never by the
  sender), with a SHA-256 hash. Stickers and GIFs are ignored.
- Telegram bots cannot download files over 20 MB; those are marked `too_large`.
- Downloads stop when attachments reach `SENTINEL_STORAGE_CAP_MB` (default 2000).
- Messages are grouped into draft tickets: edits and replies join their original;
  album photos stay together; the same person posting again within 5 minutes
  (`SENTINEL_THREAD_WINDOW_SEC`) continues their ticket. After 3 minutes of
  silence (`SENTINEL_THREAD_QUIET_SEC`) a draft is marked ready. A reply to a
  ready draft reopens it.
- Different people reporting the same problem without replying are linked in
  Phase 4 (duplicate detection), because that needs language understanding.

## Phase 3a: voice notes to text

- Uses Sarvam AI `saaras:v4` in `codemix` mode: Tamil words stay in Tamil script,
  English terms (GRN, DC, qty) stay in English. Language is auto-detected.
- Notes over 28 s are cut into 25 s pieces with ffmpeg (Sarvam's live API limit is 30 s).
- The original audio is kept unchanged; the transcript is stored alongside it.
- Spending cap: `SENTINEL_STT_MONTHLY_MINUTES` (default 600 ≈ ₹300/month). When hit,
  transcription pauses and the admin is told once.
- A rejected key never loses notes: they wait and the admin is told once a day.
- Admin command `/voice` (private chat only) shows the last 3 transcripts.
- Set the key on the server with `sentinel-secret SARVAM_API_KEY` (hidden input,
  checked live with Sarvam before saving).

## Phase 3b–4: Claude triage and tickets

- Each ready draft goes to Claude Code (`claude -p`, Sonnet) on the owner's Claude plan
  (`CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`). `--bare` is not used because it
  ignores the plan token.
- Locked down: only the Read tool, only inside a fresh folder holding copies of that
  draft's screenshots; shell, edits, web and sub-agents are blocked; permission mode
  `dontAsk`. Only allow-listed environment variables reach Claude.
- Before sending: phone numbers, emails, bank/IFSC/PAN/GSTIN/UPI are masked; names are
  replaced by "Employee A/B". Document numbers, item codes and quantities are kept.
  Screenshots are sent as they are (they cannot be masked).
- Claude answers with JSON (validated against a schema and again by Sentinel):
  type, priority, severity, English title/summary, affected module, document numbers,
  defect vs business change, duplicate of, clarification question, injection flag.
- Outcomes: unrelated chat → nothing posted; unclear → one question in the reporter's
  style (reply to it to answer, which re-runs triage); duplicate → linked; business
  change → "needs your decision"; otherwise → "📝 Logged BD-0001".
- Anything Claude writes for the group is stripped of links, @mentions and markup.
- Limits: `SENTINEL_AI_DAILY_RUNS` (default 40). Login problems or plan limits pause
  triage for an hour and tell the owner once a day; nothing is lost.
- Owner commands (private chat): `/tickets`, `/ticket BD-0001`, `/retry N`.

## Phase 5: read-only investigation

- Every logged ticket (and every "needs your decision" ticket) is investigated once.
- A shallow copy of `bizdocs-V2` lives in `/var/lib/bizdocs-sentinel/repos/`; it is
  refreshed before each run and its files are made read-only. Claude gets only Read,
  Grep and Glob inside it (plus read access to that ticket's screenshots). No shell,
  no edits, no web, no database.
- Runs in the background so Telegram keeps working; one Claude process at a time on
  small servers (`SENTINEL_PARALLEL_AI=1` after upgrading to 4 GB). Time limit
  `SENTINEL_INVESTIGATION_TIMEOUT_SEC` (30 min), daily limit `SENTINEL_INVESTIGATIONS_DAILY` (10).
- The owner gets a report: code bug / data problem / business rule / user mistake,
  root cause, files and lines, DB objects, proposed fix and its risk, protected areas
  touched, and one read-only SELECT to confirm. SQL is only shown if it is a single
  SELECT that calls no functions (BizDocs `rpc_*` functions change stock).
- The exact code version (commit) investigated is recorded.
- Owner commands: `/report BD-0001`, `/investigate BD-0001`.

## Known limitations

- Files over 20 MB cannot be fetched by a Telegram bot.
- `/status` is the only health view until the dashboard (Phase 8).

## Tests

```bash
python3 -m unittest -v
```

## Usage meter and the Biz Usage widget (v0.6)

Sarvam has no balance API, so Sentinel meters its own spend: every successful
Sarvam request is written to the `api_usage` table at the moment it succeeds
(audio seconds rounded **up** per request × Rs 0.49/min, keyed by Sarvam's
`request_id` so nothing is counted twice). Long notes are billed per 25 s piece.

* `/usage` (admin, private chat) – spend, today, audio time, estimated credit left
* `sentinel-usage show` – the same as JSON
* `sentinel-usage sync sarvam 99.93` – copy "Credits Left" from the Sarvam
  dashboard; estimates continue from that figure (this also absorbs costs the
  meter cannot see, such as the 1 s test call `sentinel-secret SARVAM_API_KEY` makes)
* `sentinel-usage token` – create/replace the widget token (shown once)

The widget reads `GET /v1/usage` (Bearer token) from a separate, read-only
service (`bizdocs-usage-api`, 127.0.0.1:8787). It holds no bot keys and returns
aggregate numbers only. `deploy/usage-https-setup.sh` puts Caddy with a free
Let's Encrypt certificate in front of it (opens ports 80/443; run it once).
The Scriptable script is `widget/biz-usage.js`.

Settings: `SARVAM_CREDIT_INR` (100), `SARVAM_STT_RATE_PER_MIN` (0.49), `SENTINEL_TZ` (Asia/Kolkata).
A future provider (e.g. Groq) needs a rate in `usage.PRICES` and one `meter.record(...)` call.
