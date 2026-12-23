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
| 6 | Owner-requested fixes on `sentinel/*` branches, tested free on GitHub Actions, never merged | ✅ built (124 tests total) |
| 7a | Conversational intake and inline buttons | ✅ built (162 tests total) |
| 7b | Resumable Claude sessions, owner decisions, low-risk fixes prepared alone, approved deployments with checks and undo | ✅ built (219 tests total) |
| 8 | Dashboard | |
| 9 | End-to-end scenarios, pilot | |

## Everyday buttons (v0.8.1)

`sentinel/menu.py`. The owner's private chat has a fixed keyboard (What needs me, Open tickets, What's happening,
Releases, Pilot, Help, Stop, Resume), the same words can be typed, and Telegram's Menu button lists them with when to
use each. A ticket code alone shows the ticket and what can be done next. They only lead to existing commands, work only
for the administrator in private, and never approve anything: "What needs me?" posts the open decision cards again and
the older copies stop working. All other commands: `/more`.

## Phase 7b: autonomous work, decisions and deployments (v0.8.0)

**Sessions.** Each ticket has one investigation session and one development session in Claude Code
(`--session-id`, then `--resume`). The ids are saved before Claude starts, so replies, decisions, restarts and
reboots continue the same conversation. If a session is gone (Claude keeps them 30 days) a new one starts with
the full case and the last report.

**What happens without the owner**
- Claude asks the reporter for missing facts (at most 3 times per ticket) and continues with the answer.
- User mistakes and expected behaviour are explained to the reporter (from 70% confidence).
- A fix is prepared and tested alone only if ALL hold, checked in code (`may_prepare_alone`): code bug, frontend
  only, low risk, at least 70% confidence, no protected area, nothing about stock, money, BOM, conversions,
  numbering or permissions in the files or database objects, no injection flag, first fix for the ticket.
  `/auto off` turns this off.

**What needs the owner's tap** (private chat): preparing any other fix; putting any fix live; undoing one.
Buttons: Prepare fix or Approve and put live, Explain further, Request changes (text, voice or screenshot; replying to
the card with words does the same), Defer, Reject.

**Going live** (`deployer.py`, the only code that can merge)
1. The approval is one row: administrator, fix, exact commit. A fix can be approved once.
2. Checks: same commit, pull request open, same files as shown, only `src/`, `tests/`, `e2e/`, on the current main, Vercel
   preview built, BizDocs healthy. If main moved, the change is re-tested on it and needs a new approval.
3. Squash merge with GitHub's `sha` guard. If GitHub allows only the owner to merge, the owner gets a link and
   Sentinel notices the merge.
4. Vercel's result is read from the commit on GitHub (no Vercel key). Then the app page and its program file are loaded and
   the program file must have changed.
5. The reporter is asked: working / still a problem / check later. `/done` is only for changes made elsewhere.
6. A failed build or unhealthy app is reported with an Undo button. Undo restores main's files exactly as before.

Database changes are never deployed. They come out as SQL for the owner.

**Who can do what on GitHub** (`deploy/github/rulesets.py`)

| Identity | Can | Cannot |
|---|---|---|
| Claude | nothing; it has no GitHub login | |
| `bizdocs-sentinel-bot` (branch account) | push `sentinel/*` branches, open pull requests | touch main, change workflows, give a valid approval |
| Deploy app (owner's own GitHub App, bizdocs-V2 only, 1-hour tokens) | mark a commit approved, merge a pull request | push to main, pass the two required checks, change settings, rules, workflows |
| Owner | everything, as before | |

main accepts a merge by the deploy app only when that exact commit has both "Sentinel verdict" (GitHub runs the
tests, types, build and folder rules itself, with the script taken from main) and "sentinel/approval" (counted only from
the deploy app, set only after the owner's tap). A new commit has neither. "For pull requests only" lifts one
rule for the app, "restrict updates"; the required checks live in a second ruleset that it cannot bypass.
Set up with `sentinel-deploy-setup`. Without the app, the owner gets a link and merges on GitHub.

**Claude's own Linux user** (`claude_gate.py`): Claude runs as `sentinel-claude` behind a local socket. It holds only the
Claude login. It cannot read keys, the database, approvals or the deploy key, or see Sentinel's process. The gate also
refuses any Claude command line with a shell, web access or folders outside `/var/lib/bizdocs-work`.

**Live check**: Vercel says production is this commit; the live page carries this commit; the app starts; then GitHub
opens the main screens in a real browser (`.github/sentinel/smoke.mjs` in bizdocs-V2). Signed-in screens are opened too if
the repository secrets `SMOKE_EMAIL` and `SMOKE_PASSWORD` exist. Live and healthy is reported apart from solved.

**App errors** (optional): BizDocs already reports errors to Sentry with personal data removed. With
`sentinel-secret SENTRY_TOKEN` (an internal integration with only Issue & Event: Read) Claude sees recent errors, and new
errors after a deployment are reported. No Supabase or Vercel key is used.

**Pilot**: `/pilot` lists 17 things and ticks each one from Sentinel's own records. Until `/pilot finish`, preparing any fix
and telling an employee "nothing is broken" need the owner's tap. `/drill` and `/drill bad` practise a release.

**Emergency**: `/stop` ends Claude and holds everything. `/resume` continues.
**Cost**: messages are sorted by a light model (`SENTINEL_CLAUDE_TRIAGE_MODEL`, haiku); doubtful ones are read again by the
main model. `/status` shows today's runs.
**Not covered**: Sentinel cannot read Supabase logs. It never runs SQL.

## Phase 7a: conversational intake and buttons (v0.7.0)

- Claude classifies each conversation: new issue, feature request, follow-up, extra evidence, clarification,
  recurring issue, confirmation that it works, explanation of expected behaviour, general talk,
  acknowledgment, or unclear. It also sees up to 15 surrounding group messages (last 6 hours, masked).
- General talk and thanks: nothing is posted and no ticket is touched. A bare "ok" / "thanks" / 👍 does not
  use a Claude run.
- News about a ticket joins that ticket. If the ticket was solved in the last 30 days it is reopened. If it is
  not clear which ticket is meant, the sender picks from a list.
- Unclear, or under 40% confidence: one question with buttons (new issue / existing issue / general). No ticket
  and no investigation until it is answered. It is asked once per conversation.
- Clarification questions carry 2-4 answer buttons when the answers are predictable. Text and voice replies
  always work too.
- Owner buttons (private chat): go ahead / don't change for business-rule changes; prepare fix / don't change
  after an investigation. "Prepare fix" is the same as `/fix`: it never merges.
- `/done BD-0001` asks the reporter in the group whether the change works. Yes closes the ticket. No asks what
  is wrong, and the reply starts a new investigation. `/close BD-0001` closes silently.
- Only the person asked, or the owner, can answer. First tap wins. Buttons stop working after 7 days, when the
  question is replaced, or when the ticket has moved on.
- While Claude reads a message (up to 4 minutes on the small server) a tap is processed late, not lost.

## Phase 6: fixes (when the owner asks)

`/fix BD-0001 [note]` in the private chat with the bot. Needs a finished investigation.

**Where the checks run (default: GitHub, free).** BizDocs is a public repo, so GitHub Actions runners
(4 CPU, 16 GB RAM) are free and unlimited. Sentinel pushes the `sentinel/*` branch and the workflow
`deploy/github/sentinel-checks.yml` (copy it to bizdocs-V2 `.github/workflows/` on main) runs the tests,
the type check and the full build on the branch and on main, and uploads the results. Sentinel reads them
(the token goes only to api.github.com, never to the download host), compares, and gives Claude one more
round if needed. A branch whose checks fail twice is deleted. No RAM upgrade needed.
`SENTINEL_FIX_CHECKS=local` runs the checks on the server instead (needs ~4 GB; steps 1–2 below).

1. A fresh git worktree of BizDocs on branch `sentinel/bd-0001-f<N>`; packages installed with `npm ci --ignore-scripts`.
2. Baseline checks on main (cached per commit): `npm test` and `tsc --noEmit -p tsconfig.app.json`.
   main already has type errors, so the rule is **no new** type errors, no new test failures, no fewer passing tests.
3. Claude edits files (Read/Grep/Glob/Edit/Write only — **no shell, no web, no sub-agents**).
4. Safety guard rejects changes to `supabase/`, `*.sql`, package/lock files, build/deploy config, CI, `.claude/`,
   `CLAUDE.md`, governance docs, `.env*`, `public/`, `index.html`; deleted or renamed files; symlinks;
   more than 15 files or 800 lines. Database changes come out as SQL for the owner — never run.
5. Sentinel runs the checks itself. If they fail, Claude gets one more round with the output.
6. Commit as "BizDocs Sentinel", push **only** `HEAD:refs/heads/sentinel/...` (the token is given only to that
   `git push`, through the environment). The full `vite build` needs ~4.5 GB RAM, so on a 4 GB server it is left
   to Vercel's preview build of the branch.
7. Report to the owner: what changed, files, checks, risk, protected areas, compare link. Nothing is merged.

Commands: `/fix BD-0001 [note]`, `/fixes`, `/diff F3` (or `/diff BD-0001`).
Settings: `GITHUB_TOKEN` (secret), `SENTINEL_FIXES_DAILY` (3), `SENTINEL_FIX_TIMEOUT_SEC` (3600),
`SENTINEL_FIX_MIN_RAM_MB` (3500), `SENTINEL_FIX_FULL_BUILD` (auto|always|never).

GitHub token: a token created by the owner's own account acts as the owner, so any rule the owner
bypasses, the token bypasses too. Use a separate GitHub account for Sentinel (machine user):
add it to `bizdocs-V2` as a collaborator (Write), create a **classic** token on that account with only
`public_repo` (fine-grained tokens cannot reach another person's repository), and protect `main` with a ruleset
(restrict updates, block force pushes and deletions) that only the repository admin (the owner) bypasses.
Then Sentinel can push `sentinel/*` branches and GitHub itself refuses any push to `main`.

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
| Update to latest | `sentinel-update` (copies the database first) |
| Check the server | `sentinel-selfcheck` (also runs after every update) |
| Go back one version | `sentinel-rollback` (add `--database` to restore the copy too) |
| Change bot token | `bash install.sh --reset-token` |
| Set a key or setting | `sentinel-secret NAME` (e.g. `SARVAM_API_KEY`) |

Telegram admin commands: `/status`, `/pause`, `/resume`, `/bind`.
(Since v0.8.1 the everyday ones are buttons, see below.)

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
* `sentinel-usage check` – tests the widget's whole path (meter against finished
  transcripts, API service, token, Tailscale address, phone); `--repair` also
  starts the API and puts its private Tailscale address back
* `sentinel-usage test` – one real 5-second Sarvam request (about Rs 0.04) through
  the bot's own client and meter, then checks that `/v1/usage` moved

A meter write that fails never stops a transcription; the usage is added
afterwards from the finished transcript. A dashboard reading above the previous
one is a top-up: it raises the total credit and leaves "used" intact. In the
API, `credit.remaining` is always an estimate; `credit.provider_reported` is the
last figure Sarvam's dashboard showed (null = never entered).

The widget reads `GET /v1/usage` (Bearer token) from a separate, read-only
service (`bizdocs-usage-api`, 127.0.0.1:8787). It holds no bot keys and returns
aggregate numbers only. `deploy/usage-https-setup.sh` puts Caddy with a free
Let's Encrypt certificate in front of it (opens ports 80/443; run it once).
The Scriptable script is `widget/biz-usage.js`.

Settings: `SARVAM_CREDIT_INR` (100), `SARVAM_STT_RATE_PER_MIN` (0.49), `SENTINEL_TZ` (Asia/Kolkata).
A future provider (e.g. Groq) needs a rate in `usage.PRICES` and one `meter.record(...)` call.
