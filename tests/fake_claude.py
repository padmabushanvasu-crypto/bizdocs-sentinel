#!/usr/bin/env python3
"""Stand-in for the `claude` CLI used by tests.

Behaviour is driven by $FAKE_CLAUDE_DIR/answer.json (the structured answer) and
optional $FAKE_CLAUDE_DIR/mode ("auth", "limit", "fail", "nojson"). Each call's
arguments, stdin, working-folder listing and environment keys are appended to
$FAKE_CLAUDE_DIR/calls.jsonl for the tests to inspect.
"""
import json
import os
import sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)

d = Path(os.environ.get("FAKE_CLAUDE_DIR") or "/nonexistent")
stdin = sys.stdin.read()
with open(d / "calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin, "cwd_files": sorted(os.listdir(".")),
                        "cwd": os.getcwd(), "env": sorted(os.environ)}) + "\n")
mode = (d / "mode").read_text().strip() if (d / "mode").exists() else ""
investigating = "investigate" in (sys.argv[2] if len(sys.argv) > 2 else "").lower()
instr = (sys.argv[2] if len(sys.argv) > 2 else "").lower()
fixing = instr.startswith("fix the bizdocs") or "previous change" in instr
if fixing:
    # Fix runs: apply the edits for this round inside the worktree, then answer.
    rnd = 2 if "previous change" in instr else 1
    edits = d / f"fix_edits{rnd}.json"
    if not edits.exists():
        edits = d / "fix_edits1.json"
    if edits.exists():
        for rel, content in json.loads(edits.read_text()).items():
            target = Path(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    if (d / "fix_mode").exists():
        fm = (d / "fix_mode").read_text().strip()
        if fm.startswith("sleep"):
            import time
            time.sleep(float(fm.split(":")[1]))
        elif fm == "limit":
            print(json.dumps({"type": "result", "is_error": True, "result": "Claude usage limit reached"}))
            sys.exit(1)
    print(json.dumps({"type": "result", "is_error": False, "result": "",
                      "structured_output": json.loads((d / "fix_answer.json").read_text()),
                      "total_cost_usd": 0.02, "num_turns": 5, "session_id": "s2"}))
    sys.exit(0)
if investigating and (d / "inv_mode").exists():
    mode = (d / "inv_mode").read_text().strip()
if mode.startswith("sleep"):
    import time
    time.sleep(float(mode.split(":")[1]))
    mode = ""
if mode == "auth":
    print(json.dumps({"type": "result", "is_error": True, "result": "Invalid API key · Please run /login"}))
    sys.exit(1)
if mode == "limit":
    print(json.dumps({"type": "result", "is_error": True, "result": "Claude usage limit reached"}))
    sys.exit(1)
if mode == "fail":
    print("boom", file=sys.stderr)
    sys.exit(2)
if mode == "nojson":
    print(json.dumps({"type": "result", "is_error": False, "result": "I refuse"}))
    sys.exit(0)
answer = json.loads((d / ("inv_answer.json" if investigating else "answer.json")).read_text())
print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": answer,
                  "total_cost_usd": 0.01, "num_turns": 2, "session_id": "s1"}))
