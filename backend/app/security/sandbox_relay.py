"""Standalone, standard-library entry point used inside the target namespace."""

import asyncio
import contextlib
import ctypes
import errno
import os
import pathlib
import socket
import sys


def lock_mounts() -> None:
    """Make Bubblewrap's setup syscalls unavailable before starting target code."""
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None

    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM
    profile = seccomp.seccomp_init(allow)
    if not profile:
        raise RuntimeError("Target syscall filter initialization failed.")
    try:
        for name in (b"mount", b"umount", b"umount2", b"pivot_root", b"fsopen", b"fsconfig", b"fsmount",
                     b"fspick", b"open_tree", b"move_mount", b"mount_setattr"):
            syscall = seccomp.seccomp_syscall_resolve_name(name)
            if syscall >= 0 and seccomp.seccomp_rule_add(profile, deny, syscall, 0) != 0:
                raise RuntimeError("Target syscall filter rule failed.")
        if seccomp.seccomp_load(profile) != 0:
            raise RuntimeError("Target syscall filter could not be loaded.")
    finally:
        seccomp.seccomp_release(profile)


async def copy_stream(reader, writer):
    while data := await reader.read(64 * 1024):
        writer.write(data)
        await writer.drain()
    with contextlib.suppress(OSError):
        writer.write_eof()


async def relay(reader, writer):
    upstream = None
    try:
        upstream_reader, upstream = await asyncio.open_unix_connection("/sandbox/egress.sock")
        await asyncio.gather(copy_stream(reader, upstream), copy_stream(upstream_reader, writer))
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()
        if upstream:
            upstream.close()


def load_summary_bytes() -> bytes:
    summary = pathlib.Path("/tmp/load-summary.json")  # noqa: S108 - private job tmpfs
    if summary.is_file():
        with summary.open("rb") as stream:
            return stream.read(2 * 1024 * 1024 + 1)
    return b""


async def run(port, parent_namespaces, mode, command):
    current_namespaces = [os.readlink(f"/proc/self/ns/{name}") for name in ("net", "pid", "mnt")]
    if (
        any(current == parent for current, parent in zip(current_namespaces, parent_namespaces, strict=True))
        or os.getuid() != 65534
        or os.getgid() != 65534
        or [name for _, name in socket.if_nameindex()] != ["lo"]
        or len(pathlib.Path("/proc/net/route").read_text().splitlines()) > 1
        or any(key.startswith(("ANTHROPIC_", "DATABASE_", "VAULT_", "WHOP_", "GOOGLE_CLIENT_")) for key in os.environ)
        or any(pathlib.Path(path).exists() for path in ("/app/.env", "/app/artifacts", "/run/secrets", "/mnt/c", "/mnt/d"))
    ):
        raise RuntimeError("Target process isolation could not be verified.")
    lock_mounts()
    server = await asyncio.start_server(relay, "127.0.0.1", port)
    async with server:
        if mode == "stream":
            child = await asyncio.create_subprocess_exec(*command)
            return await child.wait()
        child = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        code = await child.wait()
        data = await asyncio.to_thread(load_summary_bytes)
        if len(data) <= 2 * 1024 * 1024:
            sys.stdout.buffer.write(data)
        return code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(int(sys.argv[1]), sys.argv[2:5], sys.argv[5], sys.argv[6:])))
