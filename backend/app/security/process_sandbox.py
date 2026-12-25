"""Linux execution boundary for target-facing subprocesses."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from backend.app.config import get_settings

PROXY_PORT = 18973
BWRAP = Path("/usr/bin/bwrap")
RELAY = Path(__file__).with_name("sandbox_relay.py")


def target_process_isolation_required() -> bool:
    settings = get_settings()
    return settings.app_env == "production" or settings.isolate_target_processes


def isolated_command(
    command: Sequence[str],
    *,
    proxy_socket: Path,
    mounts: Iterable[tuple[Path, Path]] = (),
    environment: Mapping[str, str] | None = None,
    load_summary: bool = False,
) -> tuple[str, ...]:
    """Expose only runtime files and the job's Unix proxy socket in a new namespace."""
    if sys.platform != "linux" or not BWRAP.is_file():
        raise RuntimeError("Target processes require Linux with Bubblewrap and user namespaces.")
    namespaces = tuple(os.readlink(f"/proc/self/ns/{name}") for name in ("net", "pid", "mnt"))
    args = [
        str(BWRAP), "--unshare-all", "--new-session", "--die-with-parent",
        "--uid", "65534", "--gid", "65534", "--cap-drop", "ALL", "--clearenv",
        "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
        # These filesystems are private to this job namespace.
        "--tmpfs", "/dev/shm", "--tmpfs", "/tmp", "--dir", "/tmp/home",  # noqa: S108
        "--dir", "/sandbox", "--chdir", "/sandbox",
        "--ro-bind", str(RELAY), "/sandbox/relay.py",
        "--ro-bind", str(proxy_socket), "/sandbox/egress.sock",
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "HOME", "/tmp/home",  # noqa: S108
        "--setenv", "LANG", "C.UTF-8",
    ]
    for path in ("/bin", "/lib", "/lib64", "/sbin"):
        if os.path.islink(path):
            args.extend(("--symlink", os.readlink(path), path))
        elif os.path.isdir(path):
            args.extend(("--ro-bind", path, path))
    for path in ("/etc/fonts", "/etc/passwd", "/etc/group", "/etc/ssl/certs"):
        if os.path.exists(path):
            args.extend(("--ro-bind", path, path))
    # A virtualenv launcher lives outside the mounted runtime; the relay only needs the base interpreter.
    interpreter = Path(os.path.realpath(sys.executable))
    if not interpreter.is_relative_to("/usr"):
        args.extend(("--ro-bind", str(interpreter.parents[1]), str(interpreter.parents[1])))
    for source, destination in mounts:
        if not destination.is_absolute():
            raise ValueError("Sandbox mount destinations must be absolute.")
        args.extend(("--ro-bind", str(source.resolve(strict=True)), str(destination)))
    allowed = {"LD_LIBRARY_PATH", "PLAYWRIGHT_BROWSERS_PATH", "PW_LANG_NAME", "PW_LANG_NAME_VERSION",
               "PW_CLI_DISPLAY_VERSION", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "K6_NO_USAGE_REPORT"}
    for name, value in (environment or {}).items():
        if name not in allowed:
            raise ValueError("Sandbox environment field is not allowed.")
        args.extend(("--setenv", name, value))
    mode = "load" if load_summary else "stream"
    args.extend(("--", str(interpreter), "-I", "/sandbox/relay.py", str(PROXY_PORT), *namespaces, mode, *command))
    return tuple(args)
