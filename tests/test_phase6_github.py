"""Phase 6 with checks on GitHub Actions: a fake GitHub API runs the stand-in checks like the real workflow."""
from __future__ import annotations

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
                if u.path.startswith("/blob/"):
                    data = fake.results_zip(fake.runs[int(parts[1])])
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.headers.get("Authorization") != "Bearer ghp_secret_test":
                    return self._json({"message": "Bad credentials"}, 401)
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

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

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
                             "fix_ci_start_timeout_sec": 1, "fix_min_ram_mb": 10**9})  # no RAM gate here
        self.make_bot()

    def tearDown(self):
        self.gh.server.shutdown()
        super().tearDown()

    def test_gh_happy_path(self):
        self.investigated_ticket()
        fix = self.run_fix()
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
        api = [h for path, h in self.gh.requests if not path.startswith("/blob/")]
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
