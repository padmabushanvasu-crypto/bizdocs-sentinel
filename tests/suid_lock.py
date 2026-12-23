"""Run a command under the same lock as systemd's RestrictSUIDSGID=true (x86_64), so tests meet what the server does:
    python3 suid_lock.py cmd args...
Setting a set-user/group-ID bit with chmod or mkdir is refused, even when the folder already has it."""
import ctypes
import os
import struct
import sys

LD, JEQ, JSET, RET = 0x20, 0x15, 0x45, 0x06
CALLS = {90: 1, 91: 1, 268: 2, 452: 2, 83: 1, 258: 2}   # chmod fchmod fchmodat fchmodat2 mkdir mkdirat: mode argument


def lock() -> None:
    prog = b""
    for nr, arg in CALLS.items():
        for code, jt, jf, k in ((LD, 0, 0, 0), (JEQ, 0, 3, nr), (LD, 0, 0, 16 + 8 * arg), (JSET, 0, 1, 0o6000),
                                (RET, 0, 0, 0x00050001)):
            prog += struct.pack("HBBI", code, jt, jf, k)
    prog += struct.pack("HBBI", RET, 0, 0, 0x7FFF0000)
    buf = ctypes.create_string_buffer(prog, len(prog))
    fprog = ctypes.create_string_buffer(struct.pack("HxxxxxxP", len(prog) // 8, ctypes.addressof(buf)))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, fprog, 0, 0):
        raise OSError(ctypes.get_errno(), "seccomp")


if __name__ == "__main__":
    lock()
    os.execvp(sys.argv[1], sys.argv[1:])
