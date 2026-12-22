"""Phase 7b: put an approved fix live, check that it is live, and undo it if asked.

The only code in Sentinel that can merge. The rules are enforced here, not by Claude:
  * a merge needs a `deployments` row made by the owner's own button tap (approved_by is
    checked against the administrator again at merge time);
  * the approval is for one commit. GitHub is told that exact SHA and refuses anything else;
  * the commit must be the one Sentinel tested, touch only the files the owner was shown, and
    sit on the current main. If main moved, the fix is re-tested and needs a new approval;
  * GitHub enforces the same thing on its own: main accepts a fix only with the check "Sentinel verdict" (run
    by GitHub) and the status "sentinel/approval" on that very commit, and accepts that status only from the
    owner's deploy app. A new commit has neither, so an old approval is worth nothing;
  * an approval ends after 24 hours;
  * one deployment at a time, never while paused, and each step is written down before it is
    taken, so a restart continues it and never repeats it.

BizDocs goes live by merging to main: Vercel builds main and reports back on the commit
through GitHub. So no Vercel key is needed. After the build: the live address must serve the merged
commit, the app must start, and a real browser on GitHub opens the main screens (sentinel-smoke.yml).
"Live and healthy" is not "problem solved": that is asked from the person who reported it. A failed build leaves the old version live.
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
from .release_identity import AppToken
from .sentry import Sentry

log = logging.getLogger("sentinel.deployer")

ACTIVE = ("approved", "merging", "owner_merge", "building", "checking", "smoking")
ACTIVE_SQL = "(" + ",".join(f"'{s}'" for s in ACTIVE) + ")"
STEP_SEC = 20                 # pause between looks at GitHub / the app
PREVIEW_WAIT_SEC = 900
BUILD_WAIT_SEC = 1200
HEALTH_TRIES = 6
PR_POLL_SEC = 300
APPROVAL_SEC = 86400          # an approval that could not be carried out within a day is over
CI_WAIT_SEC = 2400
SMOKE_WAIT_SEC = 900
ERRORS_AFTER_SEC = 1800
VERDICT = "Sentinel verdict"
APPROVAL = "sentinel/approval"
SMOKE_WORKFLOW = "sentinel-smoke.yml"
_COMMIT = re.compile(r'<meta name="bizdocs-commit" content="([0-9a-f]{40})"')
_BUNDLE = re.compile(r'<script[^>]+type="module"[^>]+src="([^"]+\.js)"')


class Unreachable(Exception):
    """No answer. Try the same step again later."""


class GitHub:
    def __init__(self, cfg):
        self.root = cfg.github_api.rstrip("/")
        self.slug = cfg.github_repo or github_slug(cfg.repo_url)
        self.base = f"{self.root}/repos/{self.slug}"
        self.bearer = lambda: cfg.github_token

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
        return self.raw(method, self.base + path, body, self.bearer())

    def raw(self, method: str, url: str, body: dict | None, bearer: str) -> tuple[int, dict | list]:
        req = urllib.request.Request(url, method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers={
                                         "Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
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


def health(url: str) -> tuple[bool, str, str, str]:
    """Is the app being served? Returns (ok, main bundle path, commit it was built from, problem)."""
    def fetch(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "bizdocs-sentinel"}),
                                    timeout=20) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(3_000_000)
    try:
        code, ctype, body = fetch(url)
        page = body.decode("utf-8", "replace")
        if code != 200 or "html" not in ctype or 'id="root"' not in page:
            return False, "", "", "the app page did not load properly"
        m, c = _BUNDLE.search(page), _COMMIT.search(page)
        sha = c[1] if c else ""
        if not m:
            return False, "", sha, "the app page has no program file"
        code, ctype, js = fetch(url.rstrip("/") + "/" + m[1].lstrip("/"))
        # vercel.json answers unknown paths with the page itself, so a 200 alone proves nothing
        if code != 200 or "javascript" not in ctype or len(js) < 100:
            return False, m[1], sha, "the app's program file did not load"
        return True, m[1], sha, ""
    except urllib.error.HTTPError as e:
        return False, "", "", f"the app answered HTTP {e.code}"
    except OSError as e:
        return False, "", "", f"the app could not be reached ({type(e).__name__})"


class Deployer:
    def __init__(self, store, cfg, fixer, buttons, clock=time.time):
        self.store, self.cfg, self.fixer, self.buttons, self.clock = store, cfg, fixer, buttons, clock
        self.gh = GitHub(cfg)            # the account that prepares branches; cannot merge
        self.sentry = Sentry(cfg)
        self.app: GitHub | None = None   # the owner's deploy app: approves and merges, nothing else uses it
        if cfg.deploy_app_id and cfg.deploy_key:
            self.app = GitHub(cfg)
            self.app.bearer = AppToken(cfg.deploy_app_id, cfg.deploy_key, lambda m, p, b, t: self.gh.raw(
                m, self.gh.root + p, b, t), self.gh.slug, clock=clock)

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
                    self._look_for_new_errors()
            elif d["next_at"] <= self.clock() and not (paused and d["status"] in ("approved", "merging")):
                getattr(self, "_" + d["status"])(d)
        except PermissionError as e:       # the deploy app is set up wrongly: say so, keep the approval until it expires
            if self.store.get("app_warned") != str(e):
                self.store.set("app_warned", str(e))
                with self.store.tx() as conn:
                    self.buttons.tell_owner(conn, f"⚠️ Deploying is on hold: {e}.")
            self._set(d, next_at=self.clock() + 900, error=str(e))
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
        if self.app and d["signed"] and not d["merge_sha"]:   # take the approval back on GitHub too
            try:
                self._sign(d, "failure", "Approval ended")
            except (Unreachable, PermissionError):
                pass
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
        if self._expired(d):
            return None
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
        verdict = self._verdict(d["head_sha"])
        if verdict == "failure":
            return self._end(d, "blocked", f"🛑 {name}: the independent check on GitHub refused it. Not deployed.")
        if verdict != "success":
            if self.clock() - d["approved_at"] < CI_WAIT_SEC:
                return self._wait(d)
            return self._end(d, "blocked", f"🛑 {name}: the independent check on GitHub gave no result. Not deployed.")
        if d["kind"] != "rollback":
            state = self._vercel(d["head_sha"])
            if state == "failure":
                return self._end(d, "blocked", f"🛑 {name}: Vercel could not build a preview of it. Not deployed.")
            if state == "pending" and self.clock() - d["approved_at"] < PREVIEW_WAIT_SEC:
                return self._wait(d)
        ok, bundle, _, why = health(self.cfg.app_url)
        if not ok and d["kind"] != "rollback":
            return self._end(d, "blocked", f"🛑 {name}: BizDocs itself is not healthy right now ({why}), so I did not "
                                           "deploy on top of that. Approve again when it is.", ask_again=True)
        # The version to go back to is written down before anything changes.
        return self._set(d, status="merging", rollback_sha=main, before_bundle=bundle)

    def _expired(self, d) -> bool:
        if self.clock() - d["approved_at"] <= APPROVAL_SEC:
            return False
        self._end(d, "expired", f"⌛ {self._name(d)}: your approval is more than a day old and was not carried out, so it has "
                  "ended. Nothing was deployed.", ask_again=d["kind"] == "deploy")
        return True

    def _verdict(self, sha: str) -> str:
        """success | failure | pending | none: GitHub's own check of this commit."""
        runs = [r for r in self.gh.get(f"/commits/{sha}/check-runs?check_name={VERDICT.replace(' ', '%20')}")["check_runs"]
                if r["name"] == VERDICT and r["app"]["slug"] == "github-actions"]
        if not runs:
            return "none"
        last = max(runs, key=lambda r: r["id"])
        return "pending" if last["status"] != "completed" else "success" if last["conclusion"] == "success" else "failure"

    def _sign(self, d, state: str, text: str) -> None:
        """Write the owner's approval of this exact commit where GitHub can enforce it."""
        code, _ = self.app.call("POST", f"/statuses/{d['head_sha']}", {
            "state": state, "context": APPROVAL, "description": text[:140]})
        if code != 201:
            raise PermissionError(f"GitHub did not accept the approval from the deploy app (HTTP {code})")
        self._set(d, signed=1 if state == "success" else 0)

    def _merging(self, d) -> None:
        pr = self.gh.get(f"/pulls/{d['pr_number']}")   # after a restart or a lost answer it may be done already
        if pr.get("merged"):
            return self._set(d, status="building", merge_sha=pr["merge_commit_sha"])
        if self._expired(d):
            return None
        if not d["approved_by"] or d["approved_by"] != self.store.get_int("admin_user_id"):
            return self._end(d, "blocked", f"🛑 {self._name(d)}: no valid approval. Not deployed.")
        if self.gh.get(f"/commits/{self.cfg.repo_branch}")["sha"] != d["rollback_sha"]:
            return self._set(d, status="approved")   # main moved in the last seconds: check everything again
        if self.app:
            self._sign(d, "success", f"Approved by the owner in Telegram, deployment D{d['id']}")
        code, res = (self.app or self.gh).call("PUT", f"/pulls/{d['pr_number']}/merge",
                                 {"sha": d["head_sha"], "merge_method": "squash"})
        if code == 200:
            self.store.audit("merged", d["approved_by"], detail={"deployment": d["id"], "sha": res.get("sha")})
            return self._set(d, status="building", merge_sha=res["sha"])
        if code == 409:
            return self._end(d, "blocked", f"🛑 {self._name(d)}: the change on GitHub is not the one you approved. "
                                           "Not deployed.")
        if d["attempts"] < (4 if self.app else 2) and code == 405 and (self.app or "rule" not in str(res).lower()):   # GitHub is still catching up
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

    def _production(self, sha: str) -> bool:
        """Vercel says that this commit, and no other, became the production deployment."""
        for x in self.gh.get(f"/deployments?sha={sha}&environment=Production"):
            states = self.gh.get(f"/deployments/{x['id']}/statuses")
            if x["sha"] == sha and states and states[0]["state"] == "success":
                return True
        return False

    UNDO = [("rollback", "⏪ Undo it"), ("keep", "Keep it")]

    def _building(self, d) -> None:
        state = self._vercel(d["merge_sha"])
        if state == "success" and self._production(d["merge_sha"]):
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
        ok, bundle, sha, why = health(self.cfg.app_url)
        if ok and sha and sha != d["merge_sha"]:
            ok, why = False, "the app is still serving the previous version"
        elif ok and not sha and d["before_bundle"] and bundle == d["before_bundle"]:
            ok, why = False, "the app is still serving the previous version"
        name = self._name(d)
        if not ok:
            if d["attempts"] + 1 < HEALTH_TRIES:
                return self._wait(d, attempts=d["attempts"] + 1, error=why)
            if "previous version" in why:   # a change that leaves the program file identical cannot be told apart
                return self._end(d, "not_verified", f"⚠️ {name}: Vercel says it is live, but {why}. Please check, then send "
                                 f"/done {self._ticket(d)['code']} if it is there.")
            return self._end(d, "unhealthy", f"🚨 {name}: it went live, but {why}. Undo it?", options=self.UNDO)
        return self._set(d, status="smoking", attempts=0, error=None)

    def _smoking(self, d) -> None:
        """The browser test that GitHub runs against the live app for this deployment."""
        runs = [r for r in self.gh.get(f"/actions/runs?head_sha={d['merge_sha']}&event=deployment_status&per_page=50")["workflow_runs"]
                if str(r.get("path", "")).endswith(SMOKE_WORKFLOW) and r.get("conclusion") != "skipped"]
        last = max(runs, key=lambda r: r["id"]) if runs else None
        if last is None or last["status"] != "completed":
            if self.clock() - d["updated_at"] < SMOKE_WAIT_SEC:
                self.store.conn.execute("UPDATE deployments SET next_at=? WHERE id=?", (self.clock() + STEP_SEC, d["id"]))
                return None
            return self._verified(d, "The browser test on GitHub gave no result, so only the version and the start page are checked.")
        if last["conclusion"] != "success":
            return self._end(d, "unhealthy", f"🚨 {self._name(d)}: it went live, but the browser check of the main screens failed: "
                             f"{last.get('html_url', '')}\nUndo it?", options=self.UNDO)
        return self._verified(d, "")

    def _look_for_new_errors(self) -> None:
        """Half an hour after a deployment: errors that did not exist before it."""
        if not self.sentry.enabled:
            return
        d = self.store.conn.execute("SELECT * FROM deployments WHERE status='verified' AND errors_at IS NULL AND finished_at<? "
                                    "ORDER BY id LIMIT 1", (self.clock() - ERRORS_AFTER_SEC,)).fetchone()
        if d is None:
            return
        rows = self.sentry.new_in(d["merge_sha"])
        if rows is None and self.clock() - d["finished_at"] < 6 * 3600:
            return
        with self.store.tx() as conn:
            conn.execute("UPDATE deployments SET errors_at=? WHERE id=?", (self.clock(), d["id"]))
            if rows:
                self.buttons.owner_ask(conn, "after_deploy", self._ticket(d), f"⚠️ {self._name(d)}: {len(rows)} new error(s) "
                                       "appeared in BizDocs since it went live:\n" + "\n".join(
                                           f"• {r['count']}x {r['title']}" for r in rows[:5]) + "\nUndo it?", self.UNDO, ref=d["id"])

    def _verified(self, d, note: str) -> None:
        with self.store.tx() as conn:
            self._set(d, conn, status="verified", error=None, note=note or None, finished_at=self.clock())
            t = self._ticket(d)
            self.buttons.event(conn, t["id"], "deploy_verified", {"deployment": d["id"], "sha": d["merge_sha"]})
            self.store.audit("deploy_verified", detail={"deployment": d["id"], "sha": d["merge_sha"]}, conn=conn)
            if t["category"] == "drill":
                if d["kind"] == "rollback":
                    self.buttons.close(conn, t, "resolved")
                    self.buttons.tell_owner(conn, f"✅ {t['code']}: the drill is complete. Deploying and undoing both work.")
                else:
                    self.buttons.owner_ask(conn, "after_deploy", t, f"🚀 {t['code']}: the drill release is live and checked "
                                           f"({d['merge_sha'][:7]}). {note}\nNow test the undo.", self.UNDO, ref=d["id"])
                return None
            if d["kind"] == "rollback":
                self.buttons.tell_owner(conn, f"⏪ {t['code']} is undone. The earlier version is live and healthy. I am "
                                              "looking at the problem again.")
                self.buttons.reinvestigate(conn, t, "The last fix for this ticket went live and was undone by the owner "
                                                    "because it caused a problem. Find out why and propose a better fix.")
                return None
            self.buttons.tell_owner(conn, f"🚀 {t['code']} is live (version {(d['merge_sha'] or '')[:7]}). " + (
                note or "The right version is served, sign-in works and the main screens open.")
                + "\nWhether it solves the problem is a separate question. " + self.buttons.mark_live(conn, t["code"]))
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

    # ------------------------------------------------------------------ drill
    def drill(self, conn, bad: bool) -> str:
        """A harmless release through the whole real path, to test it without waiting for a fault.
        Good: a text file that the app never uses. Bad: a test that always fails, which must be stopped."""
        if not self.enabled:
            return "The drill needs GITHUB_TOKEN on the server."
        if self.active() or conn.execute("SELECT 1 FROM tickets WHERE category='drill' AND status<>'closed'").fetchone():
            return "Another deployment or drill is still open. Finish it or close it with /close first."
        admin, now = self.store.get_int("admin_user_id"), self.clock()
        path, text = ("src/sentinel-drill.test.ts", 'import { it, expect } from "vitest";\nit("fails on purpose", () => expect(1).toBe(2));\n') \
            if bad else ("src/sentinel-drill.txt", f"Sentinel release drill {int(now)}. Not used by the app.\n")
        try:
            main = self.gh.get(f"/commits/{self.cfg.repo_branch}")["sha"]
            base = self.gh.get(f"/git/commits/{main}")["tree"]["sha"]
            made = [self.gh.call("POST", "/git/trees", {"base_tree": base, "tree": [
                {"path": path, "mode": "100644", "type": "blob", "content": text}]})]
            made.append(self.gh.call("POST", "/git/commits", {"message": "Sentinel release drill", "tree": made[0][1].get("sha"),
                                                              "parents": [main]}))
            sha, branch = made[1][1].get("sha"), f"sentinel/drill-{int(now)}"
            made.append(self.gh.call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha}))
        except Unreachable as e:
            return f"Could not reach GitHub ({e}). Try again in a minute."
        if any(c != 201 for c, _ in made):
            return f"GitHub refused the drill (HTTP {', '.join(str(c) for c, _ in made)})."
        th = conn.execute("INSERT INTO threads(chat_id, starter_user_id, status, opened_at, last_activity) VALUES(?,?,'triaged',?,?)",
                          (admin, admin, now, now)).lastrowid
        code = f"BD-{conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM tickets').fetchone()[0]:04d}"
        title = "Release drill that must be stopped" if bad else "Release drill (nothing visible changes)"
        tid = conn.execute("INSERT INTO tickets(code, thread_id, chat_id, reporter_user_id, reporter_name, status, category, priority, severity, "
                           "title, original_language, created_at, updated_at) VALUES(?,?,?,?,'you','fix_ready','drill','P4','low',?,'english',?,?)",
                           (code, th, admin, admin, title, now, now)).lastrowid
        result = {"status": "ready", "branch": branch, "pushed": True, "files": [{"path": path, "added": 1, "removed": 0, "test": bad}],
                  "claude": {"summary": "A drill. " + ("Contains a test that always fails: GitHub must refuse it." if bad else
                             "Adds one text file that BizDocs never uses."), "how_to_check": "", "cannot_fix_reason": "", "test_added": False,
                             "sql_proposal": "", "fix_risk": "low", "protected_areas": [], "injection_detected": False}}
        conn.execute("INSERT INTO fixes(ticket_id, status, branch, base_sha, head_sha, pushed, result_json, created_at, finished_at) "
                     "VALUES(?,'ready',?,?,?,1,?,?,?)", (tid, branch, main, sha, json.dumps(result), now, now))
        self.store.audit("drill", admin, detail={"ticket": code, "bad": bad}, conn=conn)
        return (f"🧪 {code}: drill prepared. The approval card comes next; GitHub's check takes about 5 minutes after you approve. "
                + ("The right ending is “refused”." if bad else "After it is live you are offered Undo; tap it to test that too."))

    # ------------------------------------------------------------------ text
    def list_text(self) -> str:
        rows = self.store.conn.execute("SELECT d.*, t.code FROM deployments d JOIN tickets t ON t.id=d.ticket_id "
                                       "ORDER BY d.id DESC LIMIT 8").fetchall()
        return "\n".join(f"D{r['id']} {r['code']} {r['kind']} · {r['status'].replace('_', ' ')} · "
                         f"{(r['merge_sha'] or r['head_sha'])[:7]}" for r in rows) or "No deployments yet."
