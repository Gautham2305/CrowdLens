"""Derive the worker-only OCI profile from the pinned Playwright profile."""

import hashlib
import json
import sys
from pathlib import Path

PLAYWRIGHT_1652_SHA256 = "cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849"


def main():
    source, output = map(Path, sys.argv[1:])
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PLAYWRIGHT_1652_SHA256:
        raise SystemExit("Unexpected upstream Playwright seccomp profile.")
    profile = json.loads(raw)
    profile["syscalls"].append({
        "names": ["mount", "umount2", "pivot_root"],
        "action": "SCMP_ACT_ALLOW",
        "args": [],
        "comment": "Bubblewrap builds the child filesystem. The relay disallows these calls before launching target code.",
    })
    profile["syscalls"].append({
        "names": ["clone3"],
        "action": "SCMP_ACT_ERRNO",
        "errnoRet": 38,
        "args": [],
        "comment": "Keep clone3 denied and let libc fall back to the filtered clone syscall.",
    })
    profile["syscalls"].append({
        "names": ["chroot"],
        "action": "SCMP_ACT_ALLOW",
        "args": [],
        "comment": "Chromium confines its zygote in its own user namespace. The container still drops all capabilities.",
    })
    with output.open("x", encoding="utf-8") as stream:
        json.dump(profile, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
