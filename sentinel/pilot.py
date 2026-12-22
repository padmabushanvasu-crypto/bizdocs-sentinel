"""The live pilot: proof, collected from what really happened on the server, that each part works.

While the pilot runs, nothing is done on Claude's word alone: preparing any fix and sending any "this is not a
fault" answer needs the owner's tap. /auto on works only after /pilot finish, and that only when every line below
has real evidence. The evidence is read from Sentinel's own records; it cannot be ticked by hand.
"""
from __future__ import annotations

import time

E = "FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE COALESCE(t.category,'')<>'drill' AND e.event"
STAFF = "m.user_id<>(SELECT CAST(value AS INTEGER) FROM settings WHERE key='admin_user_id')"
ITEMS = [
    ("Ordinary conversation left alone", "SELECT ts FROM audit_log WHERE event='thread_unrelated'"),
    ("Screenshot without explanation: asked with buttons",
     "SELECT p.created_at FROM prompts p JOIN messages m ON m.thread_id=p.thread_id WHERE p.kind='intake' AND m.media_kind='photo'"),
    ("Tamil voice note understood", "SELECT x.done_at FROM transcripts x JOIN attachments a ON a.id=x.attachment_id "
     f"JOIN messages m ON m.id=a.message_row_id JOIN tickets t ON t.thread_id=m.thread_id WHERE x.status='done' AND x.language_code LIKE 'ta%' AND {STAFF}"),
    ("Tanglish report became a ticket", "SELECT created_at FROM tickets WHERE original_language IN ('tanglish','mixed') AND category<>'drill'"),
    ("Follow-up joined its ticket", f"SELECT e.ts {E}='messages_added'"),
    ("Employee answered with a button", "SELECT answered_at FROM prompts WHERE kind IN ('clarify','intake','pick') AND status='answered' "
     "AND answered_by<>(SELECT CAST(value AS INTEGER) FROM settings WHERE key='admin_user_id')"),
    ("Same Claude session resumed", f"SELECT e.ts {E}='session_resumed'"),
    ("Fix prepared and tested", "SELECT f.finished_at FROM fixes f JOIN tickets t ON t.id=f.ticket_id WHERE f.status IN "
     "('ready','replaced') AND t.category<>'drill'"),
    ("Approved in Telegram", f"SELECT e.ts {E}='deploy_approved'"),
    ("Deployed and verified", f"SELECT e.ts {E}='deploy_verified'"),
    ("Employee confirmed or reopened", f"SELECT e.ts {E} IN ('verified','still_broken','reopened')"),
    ("Someone else's button press refused", "SELECT ts FROM audit_log WHERE event='button_refused'"),
    ("Old or expired button refused", "SELECT ts FROM audit_log WHERE event='button_stale'"),
    ("Work continued after a restart", "SELECT s.ts FROM audit_log s WHERE s.event='startup' AND EXISTS (SELECT 1 FROM "
     "ticket_events a JOIN ticket_events b ON a.ticket_id=b.ticket_id AND a.ts<s.ts AND b.ts>s.ts)"),
    ("Bad release stopped (/drill bad)", "SELECT finished_at FROM deployments WHERE status IN ('blocked','build_failed','unhealthy') "
     "AND error LIKE '%check%'"),
    ("Undo worked (/drill, then Undo)", "SELECT finished_at FROM deployments WHERE kind='rollback' AND status='verified'"),
    ("Emergency stop and resume", "SELECT a.ts FROM audit_log a WHERE a.event='emergency_stop' AND EXISTS (SELECT 1 FROM audit_log b "
     "WHERE b.event='resumed' AND b.id>a.id)"),
]


def active(store) -> bool:
    return store.get("pilot", "on") == "on"


def results(store) -> list[tuple[str, float | None]]:
    return [(name, store.conn.execute(f"SELECT MAX(x) FROM (SELECT ({sql.split(' FROM ', 1)[0].split('SELECT ', 1)[1]}) AS x FROM "
                                      f"{sql.split(' FROM ', 1)[1]})").fetchone()[0]) for name, sql in ITEMS]


def command(store, conn, arg: str) -> str:
    rows = results(store)
    missing = [n for n, ts in rows if not ts]
    if arg == "finish" and active(store):
        if missing:
            return "The pilot cannot finish yet. Still without real evidence:\n" + "\n".join(f"• {n}" for n in missing)
        store.set("pilot", "off", conn)
        store.audit("pilot_finished", store.get_int("admin_user_id"), conn=conn)
        return "✅ Pilot finished: every part has worked for real. You can now use /auto on. Going live always needs your approval."
    if arg == "restart":
        store.set("pilot", "on", conn)
        store.set("autofix", "0", conn)
        store.audit("pilot_restarted", store.get_int("admin_user_id"), conn=conn)
    lines = [f"{'✅' if ts else '⬜'} {n}" + (time.strftime(" · %d %b %H:%M", time.gmtime(ts + 14400)) if ts else "") for n, ts in rows]
    head = "running" if active(store) else "finished"
    return (f"🧪 Live pilot: {head} · {len(rows) - len(missing)} of {len(rows)} proven on this server\n\n" + "\n".join(lines)
            + ("\n\nWhen all are ✅: /pilot finish" if active(store) else ""))
