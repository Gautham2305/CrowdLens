"""Launch the Playwright driver with a minimal environment."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from playwright._impl._driver import compute_driver_executable, get_driver_env
from playwright._impl.out_of_process import PlaywrightClient
from playwright.async_api import Playwright

from backend.app.security.process_sandbox import isolated_command


def browser_environment() -> dict[str, str]:
    allowed = {
        "PATH", "HOME", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
        "LD_LIBRARY_PATH", "DISPLAY", "XDG_RUNTIME_DIR", "USERPROFILE", "LOCALAPPDATA",
        "PLAYWRIGHT_BROWSERS_PATH",
    }
    return {name: value for name, value in os.environ.items() if name.upper() in allowed}


async def _connect_with_filtered_environment(transport: Any, proxy_socket: Path | None) -> None:
    # Adapts the spawn portion of Playwright's PipeTransport.connect (Microsoft,
    # Apache-2.0). Keeping the underlying transport preserves its wire protocol.
    transport._stopped_future = asyncio.get_running_loop().create_future()
    startup = None
    if sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
    environment = browser_environment()
    driver_metadata = get_driver_env()
    for name in ("PW_LANG_NAME", "PW_LANG_NAME_VERSION", "PW_CLI_DISPLAY_VERSION"):
        environment[name] = driver_metadata[name]
    if getattr(sys, "frozen", False):
        environment.setdefault("PLAYWRIGHT_BROWSERS_PATH", "0")
    executable, entrypoint = compute_driver_executable()
    command = (executable, entrypoint, "run-driver")
    if proxy_socket is not None:
        driver_root = Path(entrypoint).resolve().parents[1]
        if not Path(executable).resolve().is_relative_to(driver_root):
            raise RuntimeError("An isolated driver must use Playwright's packaged executable.")
        browsers = Path(environment["PLAYWRIGHT_BROWSERS_PATH"]).resolve(strict=True)
        paths = {driver_root, browsers}
        sandbox_env = {key: environment[key] for key in ("PW_LANG_NAME", "PW_LANG_NAME_VERSION", "PW_CLI_DISPLAY_VERSION")}
        sandbox_env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
        if library_paths := environment.get("LD_LIBRARY_PATH"):
            paths.update(Path(path).resolve(strict=True) for path in library_paths.split(":"))
            sandbox_env["LD_LIBRARY_PATH"] = library_paths
        mounts = [(path, path) for path in sorted(paths) if not path.is_relative_to("/usr")]
        command = isolated_command(command, proxy_socket=proxy_socket, mounts=mounts, environment=sandbox_env)
    transport._proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=32768, env=environment, startupinfo=startup,
    )
    transport._output = transport._proc.stdin


class _FilteredClient(PlaywrightClient):
    def __init__(self, proxy_socket: Path | None) -> None:
        self._proxy_socket = proxy_socket
        super().__init__()

    async def _run(self, connection: Any) -> Any:
        # Replace this client's connect operation only. Do not change parent
        # process environment or patch Playwright for other callers.
        transport = self._transport

        async def connect() -> None:
            await _connect_with_filtered_environment(transport, self._proxy_socket)

        transport.connect = connect
        return await super()._run(connection)


async def start_browser_driver(proxy_socket: Path | None = None) -> Playwright:
    client = _FilteredClient(proxy_socket)
    async def stop() -> None:
        try:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(5):
                    await client.stop()
        finally:
            process = getattr(client._transport, "_proc", None)
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                async with asyncio.timeout(5):
                    await process.wait()

    try:
        async with asyncio.timeout(20):
            driver = Playwright(await client._playwright)
    except BaseException:
        if proxy_socket is not None:
            process = getattr(client._transport, "_proc", None)
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
        raise
    def kill() -> None:
        """End the driver and, through its sandbox, every browser process that it started."""
        process = getattr(client._transport, "_proc", None)
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()

    driver.stop = stop
    driver.kill = kill  # type: ignore[attr-defined]
    driver.pid = client._transport._proc.pid  # type: ignore[attr-defined]
    # Playwright marks its connection closed when the process ends, whatever ended it.
    driver.running = lambda: client._connection._closed_error is None  # type: ignore[attr-defined]
    return driver
