"""Phase 6 with checks on GitHub Actions: a fake GitHub API runs the stand-in checks like the real workflow."""
from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sentinel.config import Config
from sentinel.fixer import parse_ci_files
from tests.test_phase1 import ADMIN
from tests import test_phase6_fix as p6
from tests.test_phase6_fix import GOOD

WORKFLOW = ".github/workflows/sentinel-checks.yml"


class FakeGitHub:
    """Enough of the GitHub Actions API: runs appear for commits pushed to the origin repo."""

    def __init__(self, origin: Path):
        self.origin = origin
        self.runs: dict[int, str] = {}
        self.requests: list[tuple[str, str | None]] = []
        self.no_workflow = False
        self.polls = 0
        self.prs: list[dict] = []
        self.protected = False          # True: only the owner may merge (today's ruleset)
        self.vercel: dict[str, str] = {}   # sha -> state; default success
        self.live = None                # commit the pretend app serves
        self.app_down = False
        self.merges = 0
        self.app_key = None             # public key file: the deploy app exists and main's rules are enforced
        self.signed: dict[str, str] = {}   # commit -> state of sentinel/approval from the app
        self.verdicts: dict[str, str] = {}  # commit -> conclusion; default success
        self.smoke = "success"          # conclusion | none
        self.stamp = True               # the page carries its commit
        self.log: list[str] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.requests.append((self.path, self.headers.get("Authorization")))
                u = urlparse(self.path)
                parts = u.path.strip("/").split("/")
                if u.path.startswith("/app"):
                    js = u.path.endswith(".js")
                    body = (b"x" * 500 if js else (f'<meta name="bizdocs-commit" content="{(fake.live or "0" * 40) if fake.stamp else ""}"><div id="root"></div><script type="module" crossorigin '
                            f'src="/assets/index-{(fake.live or "old")[:8]}.js"></script>').encode())
                    self.send_response(500 if fake.app_down else 200)
                    self.send_header("Content-Type", "application/javascript" if js else "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if u.path.startswith("/blob/"):
                    data = fake.results_zip(fake.runs[int(parts[1])])
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if u.path == "/repos/o/r/installation":
                    return self._json({"id": 77} if fake.jwt_ok(self.headers["Authorization"]) else {}, 200)
                if self.headers.get("Authorization") != "Bearer ghp_secret_test":
                    return self._json({"message": "Bad credentials"}, 401)
                if u.path == "/repos/o/r/actions/runs" and "event=deployment_status" in u.query:
                    sha = parse_qs(u.query)["head_sha"][0]
                    rows = [{"id": 5, "path": ".github/workflows/sentinel-smoke.yml", "status": "completed", "conclusion": "skipped"}]
                    if fake.smoke != "none":
                        rows.append({"id": 6, "path": ".github/workflows/sentinel-smoke.yml", "status": "completed",
                                     "conclusion": fake.smoke, "html_url": "https://github.com/o/r/actions/runs/6"})
                    return self._json({"workflow_runs": rows if sha == fake.live else []})
                if u.path == "/repos/o/r/actions/runs":
                    sha = parse_qs(u.query)["head_sha"][0]
                    ok = subprocess.run(["git", "-C", str(fake.origin), "cat-file", "-e", sha + "^{commit}"],
                                        capture_output=True).returncode == 0
                    if not ok or fake.no_workflow:
                        return self._json({"workflow_runs": []})
                    rid = next((k for k, v in fake.runs.items() if v == sha), None) or len(fake.runs) + 100
                    fake.runs[rid] = sha
                    return self._json({"workflow_runs": [
                        {"id": 1, "path": ".github/workflows/other.yml", "status": "completed"},
                        {"id": rid, "path": WORKFLOW, "status": "queued",
                         "html_url": f"https://github.com/o/r/actions/runs/{rid}"}]})
                r = parts[3:]
                if r[:1] == ["pulls"] and len(r) == 1:
                    want = parse_qs(u.query)["head"][0].split(":")[1]
                    state = parse_qs(u.query)["state"][0]
                    return self._json([p for p in fake.prs if p["head"]["ref"] == want and p["state"] == state])
                if r[:1] == ["pulls"]:
                    pr = fake.prs[int(r[1]) - 1]
                    if len(r) == 3:
                        out = fake.git("diff", "--name-only", f"main...{pr['head']['sha']}").split()
                        return self._json([{"filename": n} for n in out])
                    pr["head"]["sha"] = pr["head"]["sha"] if pr["merged"] else fake.git("rev-parse", pr["head"]["ref"])
                    return self._json(pr)
                if r[:1] == ["commits"] and r[2:] == ["check-runs"]:
                    c = fake.verdicts.get(r[1], "success")
                    return self._json({"check_runs": [] if c == "none" else [
                        {"id": 1, "name": "Sentinel verdict", "status": "completed", "conclusion": "success", "app": {"slug": "evil"}},
                        {"id": 2, "name": "Sentinel verdict", "status": "completed", "conclusion": c, "app": {"slug": "github-actions"}}]})
                if r == ["deployments"]:
                    sha = parse_qs(u.query)["sha"][0]
                    return self._json([{"id": 9, "sha": sha}] if sha == fake.live else [])
                if r[:1] == ["deployments"]:
                    return self._json([{"state": "success"}])
                if r[:1] == ["commits"] and len(r) == 3:
                    st = fake.vercel.get(r[1], "success")
                    if st == "success" and r[1] == fake.git("rev-parse", "main"):
                        fake.live = r[1]
                    return self._json({"statuses": [] if st == "none" else [{"context": "Vercel", "state": st}]})
                if r[:1] == ["commits"]:
                    return self._json({"sha": fake.git("rev-parse", r[1]), "parents": [
                        {"sha": x} for x in fake.git("log", "-1", "--format=%P", r[1]).split()]})
                if r[:1] == ["compare"]:
                    base, head = r[1].split("...")
                    return self._json({"behind_by": int(fake.git("rev-list", "--count", f"{head}..{base}"))})
                if r[:2] == ["git", "commits"]:
                    return self._json({"tree": {"sha": fake.git("rev-parse", r[2] + "^{tree}")}})
                if len(parts) == 6 and parts[4] == "runs":
                    fake.polls += 1
                    return self._json({"id": int(parts[5]), "status": "completed", "conclusion": "success",
                                       "html_url": f"https://github.com/o/r/actions/runs/{parts[5]}"})
                if len(parts) == 7 and parts[6] == "artifacts":
                    return self._json({"artifacts": [{"id": int(parts[5]), "name": "sentinel-results",
                                                      "expired": False}]})
                if len(parts) == 7 and parts[6] == "zip":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{fake.port}/blob/{parts[5]}")
                    self.end_headers()
                    return
                self._json({"message": "Not Found"}, 404)

            def _body(self):
                fake.requests.append((self.path, self.headers.get("Authorization")))
                return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

            def do_POST(self):
                b, r = self._body(), self.path.strip("/").split("/")[3:]
                who = self.headers["Authorization"]
                if self.path == "/app/installations/77/access_tokens":
                    assert b["repositories"] == ["r"] and set(b["permissions"]) == {"contents", "pull_requests", "statuses"}
                    return self._json({"token": "ghs_app"} if fake.jwt_ok(who) else {}, 201 if fake.jwt_ok(who) else 401)
                if r[:1] == ["statuses"]:
                    if who == "Bearer ghs_app" and b["context"] == "sentinel/approval":   # the rule counts only the app's status
                        fake.signed[r[1]] = b["state"]
                    return self._json({}, 201)
                if r == ["git", "trees"]:
                    blob = subprocess.run(["git", "-C", str(fake.origin), "hash-object", "-w", "--stdin"], input=b["tree"][0]["content"],
                                          capture_output=True, text=True, check=True).stdout.strip()
                    env = {"GIT_INDEX_FILE": str(fake.origin / ".git" / "tmpidx"), "PATH": "/usr/bin:/bin"}
                    for a in (["read-tree", b["base_tree"]], ["update-index", "--add", "--cacheinfo", f"100644,{blob},{b['tree'][0]['path']}"]):
                        subprocess.run(["git", "-C", str(fake.origin), *a], env=env, check=True)
                    return self._json({"sha": subprocess.run(["git", "-C", str(fake.origin), "write-tree"], env=env, check=True,
                                                             capture_output=True, text=True).stdout.strip()}, 201)
                if r == ["pulls"]:
                    fake.prs.append({"number": len(fake.prs) + 1, "state": "open", "merged": False,
                                     "merge_commit_sha": None, "html_url": f"https://github.com/o/r/pull/{len(fake.prs) + 1}",
                                     "title": b["title"], "base": {"ref": b["base"]},
                                     "head": {"ref": b["head"], "sha": fake.git("rev-parse", b["head"])}})
                    return self._json(fake.prs[-1], 201)
                if r == ["git", "commits"]:
                    return self._json({"sha": fake.git("commit-tree", b["tree"], "-p", b["parents"][0], "-m", b["message"])}, 201)
                if r == ["git", "refs"]:
                    fake.git("update-ref", b["ref"], b["sha"])
                    return self._json({}, 201)
                return self._json({}, 404)

            def do_PATCH(self):
                b, r = self._body(), self.path.strip("/").split("/")[3:]
                fake.prs[int(r[1]) - 1].update(b)
                return self._json({})

            def do_PUT(self):
                b, r = self._body(), self.path.strip("/").split("/")[3:]
                pr = fake.prs[int(r[1]) - 1]
                if b["sha"] != fake.git("rev-parse", pr["head"]["ref"]):
                    return self._json({"message": "Head branch was modified"}, 409)
                if fake.app_key:
                    fake.log.append(self.headers["Authorization"])
                    if self.headers["Authorization"] != "Bearer ghs_app":
                        return self._json({"message": "Repository rule violations found: cannot update this protected ref."}, 405)
                    if fake.signed.get(b["sha"]) != "success" or fake.verdicts.get(b["sha"], "success") != "success":
                        return self._json({"message": "Repository rule violations found: required status check"}, 405)
                if fake.protected:
                    return self._json({"message": "Repository rule violations found"}, 405)
                return self._json({"merged": True, "sha": fake.merge(pr["number"])})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def git(self, *a) -> str:
        return subprocess.run(["git", "-C", str(self.origin), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              capture_output=True, text=True, check=True).stdout.strip()

    def jwt_ok(self, header: str) -> bool:
        """Check the app's signature for real, with its public key."""
        head, body, sig = header.removeprefix("Bearer ").split(".")
        raw = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
        f = self.origin.parent / "sig"
        f.write_bytes(raw)
        ok = subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.app_key, "-signature", str(f)],
                            input=f"{head}.{body}".encode(), capture_output=True).returncode == 0
        return ok and json.loads(base64.urlsafe_b64decode(body + "=="))["iss"] == "1234"

    def merge(self, number: int) -> str:
        """A real squash merge on the origin repository."""
        pr = self.prs[number - 1]
        head = self.git("rev-parse", pr["head"]["ref"])
        tree = self.git("merge-tree", "--write-tree", "main", head).splitlines()[0]
        sha = self.git("commit-tree", tree, "-p", "main", "-m", pr["title"])
        self.git("update-ref", "refs/heads/main", sha)
        self.merges += 1
        pr.update(merged=True, merged_at="2026-12-21T00:00:00Z", state="closed", merge_commit_sha=sha)
        return sha

    def results_zip(self, sha: str) -> bytes:
        """Run the checks at the commit and at its merge-base with main, as the workflow does."""
        base = subprocess.run(["git", "-C", str(self.origin), "merge-base", sha, "main"],
                              capture_output=True, text=True).stdout.strip()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for prefix, rev in (("", sha), ("base_", base)):
                tmp = Path(tempfile.mkdtemp())
                tree = tmp / "t"
                subprocess.run(["git", "-C", str(self.origin), "worktree", "add", "-q", "--detach", str(tree), rev],
                               check=True, capture_output=True)
                env = {"HOME": str(tmp), "PATH": "/usr/bin:/bin"}
                for name, script in (("tests", "check_tests.py"), ("types", "check_types.py")):
                    p = subprocess.run([sys.executable, script], cwd=tree, capture_output=True, text=True, env=env)
                    z.writestr(f"{prefix}{name}.txt", p.stdout + p.stderr)
                    z.writestr(f"{prefix}{name}.rc", f"{p.returncode}\n")
                if not prefix:
                    z.writestr("build.txt", "built in 30s\n")
                    z.writestr("build.rc", "0\n")
                subprocess.run(["git", "-C", str(self.origin), "worktree", "remove", "--force", str(tree)],
                               capture_output=True)
                shutil.rmtree(tmp, ignore_errors=True)
        return buf.getvalue()


class Phase6GitHub(p6.Phase6):
    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub(self.origin)
        self.cfg = Config(**{**self.cfg.__dict__, "fix_checks": "github", "github_repo": "o/r",
                             "github_api": f"http://127.0.0.1:{self.gh.port}", "fix_ci_poll_sec": 0.05,
                             "fix_ci_start_timeout_sec": 1, "app_url": f"http://127.0.0.1:{self.gh.port}/app", "fix_min_ram_mb": 10**9})  # no RAM gate here
        self.make_bot()

    def tearDown(self):
        self.gh.server.shutdown()
        super().tearDown()

    def test_gh_happy_path(self):
        self.investigated_ticket()
        fix = self.run_fix()
        self.bot.housekeeping()
        self.bot.flush_outbox()
        self.assertEqual(fix["status"], "ready", fix["error"])
        self.assertEqual(self.sha("main"), self.main_sha)
        self.assertEqual(self.sha("sentinel/bd-0001-f1"), fix["head_sha"])
        res = json.loads(fix["result_json"])
        self.assertEqual(res["mode"], "github")
        self.assertEqual(res["checks"], {"tests_passed": 4, "tests_failed": 0, "type_errors": 1, "build": "passed"})
        self.assertEqual(res["baseline"]["type_errors"], 1)
        # no npm/tests on the server itself
        self.assertFalse((self.cfg.data_dir / "check_env.json").exists())
        # token only to the API, never to the download host
        api = [h for path, h in self.gh.requests if not path.startswith(("/blob/", "/app"))]
        blob = [h for path, h in self.gh.requests if path.startswith("/blob/")]
        self.assertTrue(api and all(h == "Bearer ghp_secret_test" for h in api))
        self.assertEqual(blob, [None])
        rep = "\n".join(self.admin())
        self.assertIn("build passed · test added (on GitHub)", rep)
        self.assertIn("Check run: https://github.com/o/r/actions/runs/", rep)
        self.assertIn("src/pages/GRNDetail.tsx +1 −1", rep)
        self.say("/status")
        self.assertIn("tested free on GitHub", self.admin()[-1])

    def test_gh_retry_round_then_pass(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "BROKEN\n"})
        self.write("fix_edits2.json", {"src/pages/GRNDetail.tsx": GOOD})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "ready", fix["error"])
        self.assertEqual(json.loads(fix["result_json"])["rounds"], 2)
        self.assertIn("tests fail", self.fix_calls()[1]["stdin"])
        self.assertNotIn("BROKEN", fix["diff"])  # report shows the whole change against main
        self.assertIn("+export const qty", fix["diff"])
        log = subprocess.run(["git", "-C", str(self.origin), "log", "--format=%s", "main..sentinel/bd-0001-f1"],
                             capture_output=True, text=True).stdout
        self.assertIn("(round 2)", log)

    def test_gh_fail_twice_deletes_branch(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "BROKEN\n"})
        self.write("fix_edits2.json", {"src/pages/GRNDetail.tsx": "BROKEN again\n"})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "checks_failed")
        self.assertIsNone(self.sha("sentinel/bd-0001-f1"))
        self.assertEqual(self.sha("main"), self.main_sha)
        self.assertIn("Nothing was pushed or merged", "\n".join(self.admin()))

    def test_gh_workflow_missing(self):
        self.investigated_ticket()
        self.gh.no_workflow = True
        fix = self.run_fix()
        self.assertEqual(fix["status"], "queued")  # retried later
        self.assertIn("did not start the checks", fix["error"])
        self.assertIn("sentinel-checks.yml on main", fix["error"])
        self.assertIsNone(self.sha("sentinel/bd-0001-f1"))  # pushed branch removed again

    def test_gh_no_token(self):
        self.investigated_ticket()
        self.make_bot(Config(**{**self.cfg.__dict__, "github_token": ""}))
        self.say("/fix BD-0001")
        self.assertIn("need a GitHub token first", self.admin()[-1])
        self.say("/status")
        self.assertIn("fixes off (needs GITHUB_TOKEN)", self.admin()[-1])

    def test_gh_parse_results(self):
        files = {"tests.txt": " Tests  2 failed | 10 passed (12)", "tests.rc": "1\n",
                 "types.txt": "src/a.ts(1,2): error TS2304: Cannot find name 'x'.", "types.rc": "2",
                 "build.txt": "ok", "build.rc": "0",
                 "base_tests.txt": " Tests  12 passed (12)", "base_tests.rc": "0",
                 "base_types.txt": "", "base_types.rc": "0"}
        base, now = parse_ci_files(files)
        self.assertEqual((now["tests"]["passed"], now["tests"]["failed"], now["tests"]["rc"]), (10, 2, 1))
        self.assertEqual(now["types"]["count"], 1)
        self.assertEqual(base["tests"]["passed"], 12)
        with self.assertRaises(ValueError):
            parse_ci_files({"build.txt": "x"})


# The local-mode tests are inherited for their helpers; they run in test_phase6_fix, not here.
for _name in dir(p6.Phase6):
    if _name.startswith("test_"):
        setattr(Phase6GitHub, _name, None)

if __name__ == "__main__":
    unittest.main()
