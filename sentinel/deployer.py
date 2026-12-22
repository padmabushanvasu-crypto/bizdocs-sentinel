"""Phase 7b: put an approved fix live, check that it is live, and undo it if asked.

The only code in Sentinel that can merge. The rules are enforced here, not by Claude:
  * a merge needs a `deployments` row made by the owner's own button tap (approved_by is
    checked against the administrator again at merge time);
  * the approval is for one commit. GitHub is told that exact SHA and refuses anything else;
  * the commit must be the one Sentinel tested, touch only the files the owner was shown, and
    sit on the current main. If main moved, the fix is re-tested and needs a new approval;
  * one deployment at a time, never while paused, and each step is written down before it is
    taken, so a restart continues it and never repeats it.

BizDocs goes live by merging to main: Vercel builds main and reports back on the commit
through GitHub. So no Vercel key is needed. A failed build leaves the old version live.
Database changes are never deployed: fixes cannot contain them.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request

from .fixer import ALLOWED, PROTECTED, github_slug

log = logging.getLogger("sentinel.deployer")

ACTIVE = ("approved", "merging", "owner_merge", "building", "checking")
ACTIVE_SQL = "(" + ",".join(f"'{s}'" for s in ACTIVE) + ")"
STEP_SEC = 20                 # pause between looks at GitHub / the app
PREVIEW_WAIT_SEC = 900
BUILD_WAIT_SEC = 1200
HEALTH_TRIES = 6
PR_POLL_SEC = 300
_BUNDLE = re.compile(r'<script[^>]+type="module"[^>]+src="([^"]+\.js)"')


class Unreachable(Exception):
    """No answer. Try the same step again later."""


class GitHub:
    def __init__(self, cfg):
        self.token = cfg.github_token
        self.base = cfg.github_api.rstrip("/") + f"/repos/{cfg.github_repo or github_slug(cfg.repo_url)}"

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers={
                                         "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                                         "Accept": "application/vnd.github+json", "User-Agent": "bizdocs-sentinel",
                                         "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.code >= 500 or e.code == 429:
                raise Unreachable(f"GitHub HTTP {e.code}") from None
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {}
        except (OSError, ValueError) as e:
            raise Unreachable(f"GitHub: {type(e).__name__}") from None

    def get(self, path: str):
        code, data = self.call("GET", path)
        if code != 200:
            raise Unreachable(f"GitHub HTTP {code} on {path.split('?')[0]}")
        return data


def health(url: str) -> tuple[bool, str, str]:
    """Is the app being served? Returns (ok, main bundle path, problem)."""
    def fetch(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "bizdocs-sentinel"}),
                                    timeout=20) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(3_000_000)
    try:
        code, ctype, body = fetch(url)
        page = body.decode("utf-8", "replace")
        if code != 200 or "html" not in ctype or 'id="root"' not in page:
            return False, "", "the app page did not load properly"
        m = _BUNDLE.search(page)
        if not m:
            return False, "", "the app page has no program file"
        code, ctype, js = fetch(url.rstrip("/") + "/" + m[1].lstrip("/"))
        # vercel.json answers unknown paths with the page itself, so a 200 alone proves nothing
        if code != 200 or "javascript" not in ctype or len(js) < 100:
            return False, m[1], "the app's program file did not load"
        return True, m[1], ""
    except urllib.error.HTTPError as e:
        return False, "", f"the app answered HTTP {e.code}"
    except OSError as e:
        return False, "", f"the app could not be reached ({type(e).__name__})"


class Deployer:
    def __init__(self, store, cfg, fixer, buttons, clock=time.time):
        self.store, self.cfg, self.fixer, self.buttons, self.clock = store, cfg, fixer, buttons, clock
        self.gh = GitHub(cfg)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.github_token) and self.fixer.github

    def active(self):
        return self.store.conn.execute(
            f"SELECT * FROM deployments WHERE status IN {ACTIVE_SQL} ORDER BY id LIMIT 1").fetchone()

    # ------------------------------------------------------------------ approval
    def approve(self, conn, fix_id: int, user_id: int) -> str | None:
        """The owner tapped Approve for this fix. Returns a refusal, or None when accepted."""
        if user_id != self.store.get_int("admin_user_id"):
            return "Only the administrator can approve this."
        f = conn.execute("SELECT f.*, t.code FROM fixes f JOIN tickets t ON t.id=f.ticket_id WHERE f.id=?",
                         (fix_id,)).fetchone()
        if not self.enabled:
            return "Deploying needs GITHUB_TOKEN on the server."
        if f is None or f["status"] != "ready" or not f["pushed"] or not f["head_sha"]:
            return "This fix is not ready any more."
        if conn.execute(f"SELECT 1 FROM deployments WHERE (fix_id=? OR head_sha=?) AND status IN {ACTIVE_SQL[:-1]}"
                        ",'verified')", (fix_id, f["head_sha"])).fetchone():
            return "Already approved."
        conn.execute("INSERT INTO deployments(kind, fix_id, ticket_id, head_sha, pr_number, branch, status, approved_by, "
                     "approved_at, created_at, updated_at) VALUES('deploy',?,?,?,?,?,'approved',?,?,?,?)",
                     (fix_id, f["ticket_id"], f["head_sha"], f["pr_number"], f["branch"], user_id, self.clock(),
                      self.clock(), self.clock()))
        self.store.audit("deploy_approved", user_id, detail={"fix": fix_id, "sha": f["head_sha"]}, conn=conn)
        self.buttons.event(conn, f["ticket_id"], "deploy_approved", {"fix": fix_id, "sha": f["head_sha"]})
        return None

    # ------------------------------------------------------------------ loop
    def tick(self, paused: bool) -> None:
        if not self.enabled:
            return
        d = self.active()
        try:
            if d is None:
                if not paused:
                    self._open_pull_request()
                    self._close_old_pull_requests()
                    self._watch_pull_requests()
            elif d["next_at"] <= self.clock() and not (paused and d["status"] in ("approved", "merging")):
                getattr(self, "_" + d["status"])(d)
        except Unreachable as e:
            log.warning("deploy step postponed: %s", e)
            if d is None:
                self.store.set("pr_retry_at", self.clock() + 120)
            else:
                self._set(d, next_at=self.clock() + 60, error=str(e))

    def _set(self, d, conn=None, **kw) -> None:
        kw.setdefault("next_at", self.clock())
        kw["updated_at"] = self.clock()
        (conn or self.store.conn).execute(f"UPDATE deployments SET {','.join(k + '=?' for k in kw)} WHERE id=?",
                                          (*kw.values(), d["id"]))

    def _wait(self, d, **kw) -> None:
        self._set(d, next_at=self.clock() + STEP_SEC, **kw)

    def _ticket(self, d):
        return self.store.conn.execute("SELECT * FROM tickets WHERE id=?", (d["ticket_id"],)).fetchone()

    def _name(self, d) -> str:
        return ("rollback of " if d["kind"] == "rollback" else "") + self._ticket(d)["code"]

    def _end(self, d, status: str, text: str, ask_again: bool = False, options=None) -> None:
        """Finish a deployment and tell the owner."""
        if status == "blocked" and d["kind"] != "rollback" and not ask_again:
            text += f"\nTo prepare it again: /fix {self._ticket(d)['code']}"
        with self.store.tx() as conn:
            self._set(d, conn, status=status, error=text[:500], finished_at=self.clock())
            t = self._ticket(d)
            self.buttons.event(conn, t["id"], f"deploy_{status}", {"deployment": d["id"], "why": text[:300]})
            self.store.audit(f"deploy_{status}", detail={"deployment": d["id"], "sha": d["head_sha"]}, conn=conn)
            if options:
                self.buttons.owner_ask(conn, "after_deploy", t, text, options, ref=d["id"])
            elif ask_again:
                self.buttons.ask_deploy(conn, t, d["fix_id"], text)
            else:
                self.buttons.tell_owner(conn, text)

    # ------------------------------------------------------------------ pull requests
    def _open_pull_request(self) -> None:
        if float(self.store.get("pr_retry_at", "0")) > self.clock():
            return
        f = self.store.conn.execute(
            "SELECT f.*, t.code, t.title, t.status AS t_status FROM fixes f JOIN tickets t ON t.id=f.ticket_id "
            "WHERE f.status='ready' AND f.pushed=1 AND f.pr_number IS NULL AND t.status NOT IN ('closed','duplicate') "
            "AND f.id=(SELECT MAX(id) FROM fixes x WHERE x.ticket_id=f.ticket_id) ORDER BY f.id LIMIT 1").fetchone()
        if f is None:
            return
        owner = self.gh.base.split("/repos/")[1].split("/")[0]
        done = next((p for p in self.gh.get(f"/pulls?state=closed&head={owner}:{f['branch']}") if p.get("merged_at")), None)
        if done:   # already merged through an earlier pull request: only check and ask the reporter
            self.store.conn.execute("UPDATE fixes SET pr_number=? WHERE id=?", (done["number"], f["id"]))
            self.store.set("pr_poll_at", "0")
            return
        pr = self._pull_request(f["branch"], f"{f['code']}: {f['title']}",
                                "Prepared and tested by BizDocs Sentinel. Goes live only with the owner's approval.")
        with self.store.tx() as conn:
            conn.execute("UPDATE fixes SET pr_number=? WHERE id=?", (pr, f["id"]))
            t = conn.execute("SELECT * FROM tickets WHERE id=?", (f["ticket_id"],)).fetchone()
            text = self.fixer.report_text(conn.execute(
                "SELECT f.*, t.code, t.title FROM fixes f JOIN tickets t ON t.id=f.ticket_id WHERE f.id=?",
                (f["id"],)).fetchone(), json.loads(f["result_json"]))
            self.buttons.ask_deploy(conn, t, f["id"], text)

    def _pull_request(self, branch: str, title: str, body: str) -> int:
        owner = self.gh.base.split("/repos/")[1].split("/")[0]
        found = self.gh.get(f"/pulls?state=open&head={owner}:{branch}")
        if found:
            return found[0]["number"]
        code, pr = self.gh.call("POST", "/pulls", {"title": title[:200], "head": branch,
                                                   "base": self.cfg.repo_branch, "body": body})
        if code != 201:
            raise Unreachable(f"could not open a pull request (HTTP {code})")
        return pr["number"]

    def _close_old_pull_requests(self) -> None:
        f = self.store.conn.execute("SELECT id, pr_number FROM fixes WHERE status IN ('replaced','refused') AND pr_number "
                                    "IS NOT NULL AND pr_closed=0 LIMIT 1").fetchone()
        if f is not None:
            self.gh.call("PATCH", f"/pulls/{f['pr_number']}", {"state": "closed"})
            self.store.conn.execute("UPDATE fixes SET pr_closed=1 WHERE id=?", (f["id"],))

    def _watch_pull_requests(self) -> None:
        """Notice a fix that the owner merged on GitHub himself: no /done needed."""
        if float(self.store.get("pr_poll_at", "0")) > self.clock():
            return
        self.store.set("pr_poll_at", self.clock() + PR_POLL_SEC)
        for f in self.store.conn.execute(
                "SELECT f.* FROM fixes f JOIN tickets t ON t.id=f.ticket_id WHERE f.status='ready' AND f.pr_number "
                "IS NOT NULL AND t.status='fix_ready' AND NOT EXISTS (SELECT 1 FROM deployments d WHERE d.fix_id=f.id "
                "AND d.merge_sha IS NOT NULL) ORDER BY f.id DESC LIMIT 5").fetchall():
            pr = self.gh.get(f"/pulls/{f['pr_number']}")
            if not pr.get("merged"):
                continue
            with self.store.tx() as conn:
                conn.execute("INSERT INTO deployments(kind, fix_id, ticket_id, head_sha, pr_number, branch, status, merge_sha, "
                             "created_at, updated_at) VALUES('external',?,?,?,?,?,'building',?,?,?)",
                             (f["id"], f["ticket_id"], pr["head"]["sha"], f["pr_number"], f["branch"],
                              pr["merge_commit_sha"], self.clock(), self.clock()))
                self.buttons.retire(conn, "ticket_id=? AND kind='deploy'", (f["ticket_id"],))
            return

    # ------------------------------------------------------------------ steps
    def _approved(self, d) -> None:
        """Checks before anything changes."""
        pr = self.gh.get(f"/pulls/{d['pr_number']}")
        name = self._name(d)
        if pr["head"]["sha"] != d["head_sha"]:
            return self._end(d, "blocked", f"🛑 {name}: the change on GitHub is not the one you approved. Not deployed.")
        if pr.get("merged"):
            return self._set(d, status="building", merge_sha=pr["merge_commit_sha"])
        if pr["state"] != "open" or pr["base"]["ref"] != self.cfg.repo_branch:
            return self._end(d, "blocked", f"🛑 {name}: its pull request was closed on GitHub. Not deployed.")
        main = self.gh.get(f"/commits/{self.cfg.repo_branch}")["sha"]
        if self.gh.get(f"/compare/{main}...{d['head_sha']}").get("behind_by"):
            if d["kind"] == "rollback":
                return self._end(d, "blocked", f"🛑 {name}: BizDocs changed again since, so it cannot be undone "
                                               "automatically. Please look at it with Claude.")
            with self.store.tx() as conn:
                self._set(d, conn, status="superseded", finished_at=self.clock())
                new = self.fixer.refresh(conn, d["fix_id"])
                self.buttons.tell_owner(conn, f"🔄 {name}: BizDocs has changed since this fix was tested. I am testing it "
                                              f"again on the current version (F{new}) and will ask you once more.")
            return None
        if d["kind"] != "rollback":
            shown = {x["path"] for x in json.loads(self.store.conn.execute(
                "SELECT result_json FROM fixes WHERE id=?", (d["fix_id"],)).fetchone()[0]).get("files") or []}
            files = {x["filename"] for x in self.gh.get(f"/pulls/{d['pr_number']}/files?per_page=100")}
            if files != shown or any(not ALLOWED.match(p) or any(r.search(p) for r in PROTECTED) for p in files):
                return self._end(d, "blocked", f"🛑 {name}: the files on GitHub differ from the ones you were shown. "
                                               "Not deployed.")
            state = self._vercel(d["head_sha"])
            if state == "failure":
                return self._end(d, "blocked", f"🛑 {name}: Vercel could not build a preview of it. Not deployed.")
            if state == "pending" and self.clock() - d["approved_at"] < PREVIEW_WAIT_SEC:
                return self._wait(d)
        ok, bundle, why = health(self.cfg.app_url)
        if not ok and d["kind"] != "rollback":
            return self._end(d, "blocked", f"🛑 {name}: BizDocs itself is not healthy right now ({why}), so I did not "
                                           "deploy on top of that. Approve again when it is.", ask_again=True)
        # The version to go back to is written down before anything changes.
        return self._set(d, status="merging", rollback_sha=main, before_bundle=bundle)

    def _merging(self, d) -> None:
        pr = self.gh.get(f"/pulls/{d['pr_number']}")   # after a restart or a lost answer it may be done already
        if pr.get("merged"):
            return self._set(d, status="building", merge_sha=pr["merge_commit_sha"])
        if not d["approved_by"] or d["approved_by"] != self.store.get_int("admin_user_id"):
            return self._end(d, "blocked", f"🛑 {self._name(d)}: no valid approval. Not deployed.")
        if self.gh.get(f"/commits/{self.cfg.repo_branch}")["sha"] != d["rollback_sha"]:
            return self._set(d, status="approved")   # main moved in the last seconds: check everything again
        code, res = self.gh.call("PUT", f"/pulls/{d['pr_number']}/merge",
                                 {"sha": d["head_sha"], "merge_method": "squash"})
        if code == 200:
            self.store.audit("merged", d["approved_by"], detail={"deployment": d["id"], "sha": res.get("sha")})
            return self._set(d, status="building", merge_sha=res["sha"])
        if code == 409:
            return self._end(d, "blocked", f"🛑 {self._name(d)}: the change on GitHub is not the one you approved. "
                                           "Not deployed.")
        if d["attempts"] < 2 and code == 405 and "rule" not in str(res).lower():   # GitHub still working out mergeability
            return self._wait(d, attempts=d["attempts"] + 1)
        # main is protected and Sentinel's account may not merge: one tap by the owner on GitHub.
        with self.store.tx() as conn:
            self._set(d, conn, status="owner_merge")
            t = self._ticket(d)
            url = pr.get("html_url") or ""
            self.buttons.owner_ask(conn, "merge_link", t, f"🔒 {self._name(d)}: approved and checked, but GitHub lets only "
                                   "you merge to main. Tap below, then “Squash and merge”. I will notice and do the rest.",
                                   [(f"url:{url}", "Merge on GitHub")], ref=d["id"])
        return None

    def _owner_merge(self, d) -> None:
        pr = self.gh.get(f"/pulls/{d['pr_number']}")
        if pr.get("merged"):
            if pr["head"]["sha"] != d["head_sha"]:
                self.buttons.tell_owner(self.store.conn, f"⚠️ {self._name(d)}: the merged change is not the one I tested.")
            with self.store.tx() as conn:
                self.buttons.retire(conn, "kind='merge_link' AND ref=?", (d["id"],))
                self._set(d, conn, status="building", merge_sha=pr["merge_commit_sha"])
        elif pr["state"] != "open":
            self._end(d, "blocked", f"🛑 {self._name(d)}: its pull request was closed on GitHub. Not deployed.")
        elif self.clock() - d["updated_at"] > 7 * 86400:
            self._end(d, "blocked", f"⌛ {self._name(d)}: not merged within a week, so the approval has ended.")
        else:
            self.store.conn.execute("UPDATE deployments SET next_at=? WHERE id=?", (self.clock() + 60, d["id"]))

    def _vercel(self, sha: str) -> str:
        """success | failure | pending | none, as Vercel reports it on the commit."""
        states = [s["state"] for s in self.gh.get(f"/commits/{sha}/status").get("statuses", [])
                  if str(s.get("context", "")).startswith("Vercel")]
        if not states:
            return "none"
        if any(s in ("failure", "error") for s in states):
            return "failure"
        return "success" if all(s == "success" for s in states) else "pending"

    UNDO = [("rollback", "⏪ Undo it"), ("keep", "Keep it")]

    def _building(self, d) -> None:
        state = self._vercel(d["merge_sha"])
        if state == "success":
            return self._set(d, status="checking", attempts=0)
        name = self._name(d)
        if state == "failure":
            return self._end(d, "build_failed", f"❌ {name}: merged, but Vercel could not build it. The previous version is "
                             "still live, so nobody is affected. Undo the merge?", options=self.UNDO)
        if self.clock() - d["updated_at"] > BUILD_WAIT_SEC:
            return self._end(d, "not_verified", f"⚠️ {name}: merged, but Vercel has not reported a finished build after "
                             f"{BUILD_WAIT_SEC // 60} minutes. Please look at Vercel. If it is live, send /done "
                             f"{self._ticket(d)['code']}.")
        self.store.conn.execute("UPDATE deployments SET next_at=? WHERE id=?", (self.clock() + STEP_SEC, d["id"]))
        return None

    def _checking(self, d) -> None:
        ok, bundle, why = health(self.cfg.app_url)
        if ok and d["before_bundle"] and bundle == d["before_bundle"]:
            ok, why = False, "the app is still serving the previous version"
        name = self._name(d)
        if not ok:
            if d["attempts"] + 1 < HEALTH_TRIES:
                return self._wait(d, attempts=d["attempts"] + 1, error=why)
            if "previous version" in why:   # a change that leaves the program file identical cannot be told apart
                return self._end(d, "not_verified", f"⚠️ {name}: Vercel says it is live, but {why}. Please check, then send "
                                 f"/done {self._ticket(d)['code']} if it is there.")
            return self._end(d, "unhealthy", f"🚨 {name}: it went live, but {why}. Undo it?", options=self.UNDO)
        with self.store.tx() as conn:
            self._set(d, conn, status="verified", error=None, finished_at=self.clock())
            t = self._ticket(d)
            self.buttons.event(conn, t["id"], "deploy_verified", {"deployment": d["id"], "sha": d["merge_sha"]})
            self.store.audit("deploy_verified", detail={"deployment": d["id"], "sha": d["merge_sha"]}, conn=conn)
            if d["kind"] == "rollback":
                self.buttons.tell_owner(conn, f"⏪ {t['code']} is undone. The earlier version is live and healthy. I am "
                                              "looking at the problem again.")
                self.buttons.reinvestigate(conn, t, "The last fix for this ticket went live and was undone by the owner "
                                                    "because it caused a problem. Find out why and propose a better fix.")
                return None
            self.buttons.tell_owner(conn, f"🚀 {t['code']} is live. Vercel built it and BizDocs loads normally "
                                          f"({(d['merge_sha'] or '')[:7]}). " + self.buttons.mark_live(conn, t["code"]))
        return None

    # ------------------------------------------------------------------ undo
    def rollback(self, conn, deployment_id: int, user_id: int) -> str | None:
        """Owner tapped Undo. Put main's files back exactly as they were before the merge."""
        d = conn.execute("SELECT * FROM deployments WHERE id=?", (deployment_id,)).fetchone()
        if user_id != self.store.get_int("admin_user_id"):
            return "Only the administrator can do this."
        if self.active():
            return "Another deployment is running. Try again in a few minutes."
        try:
            main = self.gh.get(f"/commits/{self.cfg.repo_branch}")["sha"]
            if main != d["merge_sha"]:
                return "BizDocs has changed again since then, so this cannot be undone automatically."
            old = self.gh.get(f"/commits/{main}")["parents"][0]["sha"]   # exactly what was live before the merge
            tree = self.gh.get(f"/git/commits/{old}")["tree"]["sha"]
            code_ = self._ticket(d)["code"]
            c, commit = self.gh.call("POST", "/git/commits", {"message": f"Undo {code_} (deployment {d['id']})",
                                                              "tree": tree, "parents": [main]})
            branch = f"sentinel/undo-d{d['id']}-{commit.get('sha', '')[:7]}"
            r, _ = self.gh.call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit.get("sha")})
            if c != 201 or r != 201:
                return f"GitHub refused to prepare the undo (HTTP {c}/{r})."
            pr = self._pull_request(branch, f"Undo {code_}", "Restores the version that was live before.")
        except Unreachable as e:
            return f"Could not reach GitHub ({e}). Try again in a minute."[:190]
        now = self.clock()
        conn.execute("INSERT INTO deployments(kind, fix_id, ticket_id, head_sha, pr_number, branch, status, approved_by, "
                     "approved_at, created_at, updated_at) VALUES('rollback',?,?,?,?,?,'approved',?,?,?,?)",
                     (d["fix_id"], d["ticket_id"], commit["sha"], pr, branch, user_id, now, now, now))
        self.store.audit("rollback_approved", user_id, detail={"deployment": d["id"], "sha": commit["sha"]}, conn=conn)
        return None

    # ------------------------------------------------------------------ text
    def list_text(self) -> str:
        rows = self.store.conn.execute("SELECT d.*, t.code FROM deployments d JOIN tickets t ON t.id=d.ticket_id "
                                       "ORDER BY d.id DESC LIMIT 8").fetchall()
        return "\n".join(f"D{r['id']} {r['code']} {r['kind']} · {r['status'].replace('_', ' ')} · "
                         f"{(r['merge_sha'] or r['head_sha'])[:7]}" for r in rows) or "No deployments yet."
