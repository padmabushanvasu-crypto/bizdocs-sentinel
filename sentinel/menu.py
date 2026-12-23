"""The owner's everyday buttons and words in the private chat, so that no command has to be remembered.

A tap on a menu button arrives as an ordinary message with the button's text. Everything here only leads to
commands that already exist and is used only for the administrator's private chat; approvals stay on their own cards.
"""
from __future__ import annotations

import re

BUTTONS = [  # (label, command)
    ("👋 What needs me?", "needs"), ("📋 Open tickets", "tickets"),
    ("📊 What's happening?", "now"), ("🚀 Releases", "deploys"),
    ("🧪 Pilot", "pilot"), ("❓ Help", "help"),
    ("🛑 Stop", "stop"), ("▶️ Resume", "resume"),
]
KEYBOARD = {"keyboard": [[{"text": t} for t, _ in BUTTONS[i:i + 2]] for i in range(0, len(BUTTONS), 2)],
            "resize_keyboard": True, "is_persistent": True}
COMMANDS = [  # the blue Menu button and the list that opens when typing "/"
    ("needs", "What is waiting for my decision?"),
    ("tickets", "Which problems are open?"),
    ("now", "Is everything working? What is running?"),
    ("deploys", "What went live recently?"),
    ("pilot", "What is proven, what is still missing?"),
    ("stop", "Something looks wrong: stop everything now"),
    ("resume", "Carry on after a stop"),
    ("help", "What do I use when?"),
]
HELP = (
    "You can mostly just wait: when I need you, I send a card with buttons. Otherwise use the buttons below, or type "
    "the word.\n\n"
    "👋 What needs me? – start here. Shows your open decisions again, with their buttons\n"
    "📋 Open tickets – all reported problems. Send a code such as BD-0004 to see one\n"
    "📊 What's happening? – is it working, what is running\n"
    "🚀 Releases – what went live recently\n"
    "🧪 Pilot – what is proven and what is missing\n"
    "🛑 Stop – something looks wrong: nothing new starts, merges or goes live\n"
    "▶️ Resume – carry on after a stop\n\n"
    "To undo a release, tap ⏪ Undo it on its card.\n"
    "Rarely needed commands: /more"
)
WORDS = {"needs me": "needs", "what needs me": "needs", "needs": "needs", "decisions": "needs", "tickets": "tickets",
         "open tickets": "tickets", "status": "now", "what's happening": "now", "whats happening": "now", "now": "now",
         "releases": "deploys", "pilot": "pilot", "help": "help", "menu": "help", "stop": "stop", "resume": "resume"}
_LABELS = {t.replace("\ufe0f", ""): c for t, c in BUTTONS}
_CODE = re.compile(r"BD-?\s?(\d{1,6})", re.I)
CARDS = ("decision", "fix", "review", "deploy", "send_answer", "confirm_close", "merge_link")
MAX_CARDS = 5


def command_for(text: str | None, is_reply: bool, note_open: bool) -> tuple[str | None, str]:
    """(command, argument) for a button label or keyword. A button always counts, and so does the bare word "stop".
    Other words count only when they cannot be the owner's answer to a question."""
    t = (text or "").strip().replace("\ufe0f", "").replace("’", "'")
    if t in _LABELS:
        return _LABELS[t], ""
    word = t.lower().rstrip("?!. ")
    if is_reply:
        return None, ""
    if word == "stop":
        return "stop", ""
    if note_open:
        return None, ""
    if m := _CODE.fullmatch(word):
        return "ticket", f"BD-{int(m[1]):04d}"
    return WORDS.get(word), ""


def _count(conn, sql: str) -> int:
    return conn.execute(sql).fetchone()[0]


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _working(bot) -> str:
    conn, out = bot.store.conn, []
    if d := bot.deployer.active():
        code = conn.execute("SELECT code FROM tickets WHERE id=?", (d["ticket_id"],)).fetchone()[0]
        out.append(f"{'undoing' if d['kind'] == 'rollback' else 'putting live'} {code}")
    for table, word in (("investigations", "investigating"), ("fixes", "preparing a fix for")):
        for r in conn.execute(f"SELECT t.code FROM {table} x JOIN tickets t ON t.id=x.ticket_id "
                              "WHERE x.status IN ('running','queued') ORDER BY x.id LIMIT 3"):
            out.append(f"{word} {r[0]}")
    return ", ".join(out)


def _idle(conn) -> list:
    """Tickets that stand still: at the owner, but without an open question, a run or a release."""
    return conn.execute(
        "SELECT t.code, t.title, t.status FROM tickets t WHERE t.status IN ('awaiting_owner','investigated','fix_ready') "
        "AND NOT EXISTS (SELECT 1 FROM prompts p WHERE p.ticket_id=t.id AND p.status IN ('open','deferred','waiting') "
        f"AND p.kind IN ({','.join('?' * (len(CARDS) + 1))})) "
        "AND NOT EXISTS (SELECT 1 FROM investigations i WHERE i.ticket_id=t.id AND i.status IN ('queued','running')) "
        "AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.ticket_id=t.id AND f.status IN ('queued','running')) "
        "AND NOT EXISTS (SELECT 1 FROM deployments d WHERE d.ticket_id=t.id AND d.finished_at IS NULL) "
        "ORDER BY t.id LIMIT 10", (*CARDS, "note")).fetchall()


def needs(bot, conn) -> None:
    """Say what waits for the owner, then post those cards again so that their buttons are at the bottom of the chat."""
    marks = ",".join("?" * len(CARDS))
    cards = [p for p in conn.execute(f"SELECT * FROM prompts WHERE chat_id=? AND status='open' AND kind IN ({marks}) "
                                     "AND expires_at>? ORDER BY id", (bot.admin_id, *CARDS, bot.clock())).fetchall()
             if bot.buttons._still_valid(conn, p)]
    notes = conn.execute("SELECT t.code FROM prompts p JOIN tickets t ON t.id=p.ticket_id WHERE p.kind='note' "
                         "AND p.status='open'").fetchall()
    later = _count(conn, "SELECT COUNT(*) FROM prompts WHERE status='deferred' AND kind<>'verify'")
    team, idle = _count(conn, "SELECT COUNT(*) FROM tickets WHERE status IN ('needs_info','awaiting_verification')"), _idle(conn)
    out = []
    if bot.paused:
        out.append("🛑 I am stopped, so nothing moves. Tap ▶️ Resume to carry on.")
    if cards:
        more = f" The first {MAX_CARDS} are below." if len(cards) > MAX_CARDS else ""
        out.append(f"👋 {_n(len(cards), 'decision is', 'decisions are')} waiting for you.{more}")
    for r in notes:
        out.append(f"✏️ {r['code']}: I am waiting for your words about the change. Just type them.")
    if not cards and not notes:
        out.append("✅ No decision is waiting for you.")
    if idle:
        out.append("Open, but standing still (send the code to see what you can do):\n"
                   + "\n".join(f"• {r['code']} {r['title']}" for r in idle))
    if later:
        out.append(f"⏰ Postponed by you: {later}. I will ask again by myself.")
    if team:
        out.append(f"💬 {_n(team, 'ticket is', 'tickets are')} waiting for the team. Nothing for you to do.")
    if w := _working(bot):
        out.append(f"⚙️ Now: {w}.")
    bot.store.enqueue(conn, "send", chat_id=bot.admin_id, text="\n\n".join(out)[:3800], keys=True)
    for p in cards[:MAX_CARDS]:
        bot.buttons._repeat(conn, p, p["reminders"])


def now(bot) -> str:
    conn = bot.store.conn
    team = _count(conn, "SELECT COUNT(*) FROM tickets WHERE status IN ('needs_info','awaiting_verification')")
    opened = _count(conn, "SELECT COUNT(*) FROM tickets WHERE status NOT IN ('closed','duplicate')")
    waiting = _count(conn, f"SELECT COUNT(*) FROM prompts WHERE status='open' AND kind IN {CARDS}")
    if bot.paused:
        head = "🛑 Stopped. Messages are still saved. Tap ▶️ Resume to carry on."
    elif not bot.triage.enabled:
        head = "⚠️ Running, but Claude is off, so reports are only saved."
    else:
        head = "✅ Running normally."
    return (f"{head}\n\n⚙️ Working on: {_working(bot) or 'nothing right now'}\n"
            f"👋 Waiting for you: {waiting}\n"
            f"💬 Waiting for the team: {team}\n📋 Open tickets: {opened}\n\n"
            "All technical details: /status")


def next_steps(t) -> str:
    """What the owner can send about this ticket, by where it stands."""
    code, s = t["code"], t["status"]
    steps = []
    if s in ("triaged", "reopened", "awaiting_owner"):
        steps.append(f"/investigate {code} – let Claude look into it")
    if s in ("investigated", "fix_ready"):
        steps.append(f"/report {code} – read what Claude found")
        steps.append(f"/fix {code} – prepare {'the fix again' if s == 'fix_ready' else 'a fix'}")
    if s == "fix_ready":
        steps.append(f"/done {code} – it is already live: ask the reporter to check")
    if s not in ("closed", "duplicate"):
        steps.append(f"/close {code} – finished or not needed; the group is not told")
    return "\n\nWhat you can send:\n" + "\n".join(steps) if steps else ""


def install(api, admin_id: int) -> None:
    """The list behind Telegram's Menu button, only in the owner's private chat."""
    api.set_commands([{"command": c, "description": d} for c, d in COMMANDS], {"type": "chat", "chat_id": admin_id})
