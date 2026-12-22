"""`sentinel-claude`: used by Sentinel exactly like the `claude` command; Claude itself runs behind claude_gate."""
import json
import os
import socket
import struct
import sys


def main() -> int:
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(os.environ.get("SENTINEL_CLAUDE_SOCKET", "/run/bizdocs-claude/claude.sock"))
    except OSError as e:
        print(f"claude gate not reachable: {e.strerror}", file=sys.stderr)
        return 127
    argv = sys.argv[1:]
    stdin = "" if argv == ["--version"] or sys.stdin is None else sys.stdin.buffer.read().decode("utf-8", "replace")
    req = json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin": stdin}).encode()
    s.sendall(struct.pack("!I", len(req)) + req)
    f = s.makefile("rb")
    while True:
        head = f.read(5)
        if len(head) < 5:
            print("claude gate closed early", file=sys.stderr)
            return 1
        kind, n = struct.unpack("!BI", head)
        data = f.read(n)
        if kind == 3:
            return struct.unpack("!i", data)[0] & 0xFF
        out = sys.stdout.buffer if kind == 1 else sys.stderr.buffer
        out.write(data)
        out.flush()


if __name__ == "__main__":
    sys.exit(main())
