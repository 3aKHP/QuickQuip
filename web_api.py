#!/usr/bin/env python3
"""QuickQuip Admin API entrypoint with a configuration lifetime lease."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import socket
import stat
import threading

from quickquip.common.env import PROJECT_ROOT
from quickquip.configuration.activity import service_guard
from quickquip.configuration.process_supervisor import managed_entrypoint

logger = logging.getLogger(__name__)
_UMASK_LOCK = threading.Lock()
_GRACEFUL_SHUTDOWN_SECONDS = 15


def _validate_and_prepare_uds_path(uds_path: str) -> Path:
    """Validate POSIX environment and safely clear a stale Unix socket only."""
    if os.name != "posix":
        raise RuntimeError(
            "WEB_ADMIN_UDS requires a POSIX operating system "
            "(Unix domain sockets are not supported on this platform)"
        )
    path = Path(uds_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return path
    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError(f"Refusing to remove non-socket path at WEB_ADMIN_UDS: {path}")
    path.unlink()
    return path


def _bind_uds_socket(uds_path: str, uds_mode: int) -> socket.socket:
    """Bind an AF_UNIX socket with exact permissions and zero world-writable window.

    Uvicorn's own ``Config.bind_socket()`` hardcodes ``os.chmod(uds, 0o666)``,
    so we bind the socket ourselves under a restrictive umask, apply
    ``os.chmod(path, uds_mode)``, and pass ``sockets=[sock]`` to ``Server.run``.
    """
    path = _validate_and_prepare_uds_path(uds_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        with _UMASK_LOCK:
            previous_umask = os.umask(0o777 & ~uds_mode)
            try:
                sock.bind(str(path))
                bound = True
                os.chmod(path, uds_mode)
            finally:
                os.umask(previous_umask)
        sock.set_inheritable(True)
    except Exception:
        sock.close()
        if bound:
            try:
                if stat.S_ISSOCK(os.lstat(path).st_mode):
                    path.unlink()
            except OSError:
                pass
        raise
    return sock


def _cleanup_uds_socket(sock: socket.socket, uds_path: Path) -> None:
    try:
        sock.close()
    except OSError:
        pass
    try:
        if stat.S_ISSOCK(os.lstat(uds_path).st_mode):
            uds_path.unlink()
    except OSError:
        pass


def _run_uvicorn(
    app,
    *,
    uds_path: str,
    uds_mode: int,
    host: str,
    port: int,
    timeout_graceful_shutdown: int = _GRACEFUL_SHUTDOWN_SECONDS,
) -> None:
    import uvicorn

    if uds_path:
        uds_file = Path(uds_path)
        sock = _bind_uds_socket(uds_path, uds_mode)
        logger.info("Uvicorn running on unix socket %s (mode %04o)", uds_path, uds_mode)

        class _UdsCleanupServer(uvicorn.Server):
            async def shutdown(self, sockets=None) -> None:
                try:
                    await super().shutdown(sockets=sockets)
                finally:
                    # Uvicorn re-raises SIGTERM with SIG_DFL before returning to Python finally:.
                    _cleanup_uds_socket(sock, uds_file)

        config = uvicorn.Config(
            app,
            proxy_headers=False,
            timeout_graceful_shutdown=timeout_graceful_shutdown,
        )
        server = _UdsCleanupServer(config)
        try:
            server.run(sockets=[sock])
        finally:
            _cleanup_uds_socket(sock, uds_file)
        return

    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=False,
        timeout_graceful_shutdown=timeout_graceful_shutdown,
    )


def main():
    with service_guard(PROJECT_ROOT, "web"):
        from quickquip.configuration.migration import require_fresh_layout
        from quickquip.app.web.app import create_app
        from quickquip.app.web.settings import (
            DEFAULT_WEB_ADMIN_UDS_MODE,
            get_web_admin_host,
            get_web_admin_port,
            get_web_admin_uds,
            get_web_admin_uds_mode,
        )

        require_fresh_layout(PROJECT_ROOT)
        from quickquip.environment.bootstrap import start as start_environment

        start_environment("web")
        uds_path = get_web_admin_uds()
        uds_mode = get_web_admin_uds_mode() if uds_path else DEFAULT_WEB_ADMIN_UDS_MODE
        _run_uvicorn(
            create_app(),
            uds_path=uds_path,
            uds_mode=uds_mode,
            host=get_web_admin_host(),
            port=get_web_admin_port(),
            timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
        )


if __name__ == "__main__":
    raise SystemExit(managed_entrypoint(PROJECT_ROOT, "web", main))
