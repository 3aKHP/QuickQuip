"""Private local transport; Docker consumers never mount the project environment file."""
import json
import logging
import os
from pathlib import Path
import socket
import socketserver
import threading

from quickquip.common.env import PROJECT_ROOT, environment_management_enabled
from quickquip.environment.store import Store, EnvironmentError

LIMIT = 2 * 1024 * 1024
MAX_CONNECTIONS = 16
logger = logging.getLogger(__name__)
_ALLOWED_SOCKET_MODES = {
    '0600': (0o600, 0o700, 0o177),
    '600': (0o600, 0o700, 0o177),
    '0660': (0o660, 0o750, 0o117),
    '660': (0o660, 0o750, 0o117),
}


def resolve_socket_mode(raw=None):
    value = (os.environ.get('QUICKQUIP_ENV_SOCKET_MODE', '0600') if raw is None else raw).strip()
    if value not in _ALLOWED_SOCKET_MODES:
        raise EnvironmentError(
            'Invalid QUICKQUIP_ENV_SOCKET_MODE; only 0600 or 0660 are permitted'
        )
    return _ALLOWED_SOCKET_MODES[value]


if hasattr(socketserver, 'ThreadingUnixStreamServer'):
    class BoundedThreadingUnixStreamServer(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

        def __init__(self, *args, max_connections=MAX_CONNECTIONS, **kwargs):
            self._slots = threading.BoundedSemaphore(max_connections)
            super().__init__(*args, **kwargs)

        def process_request(self, request, client_address):
            if not self._slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._slots.release()
else:
    BoundedThreadingUnixStreamServer = None


def call(action, body=None):
    if not environment_management_enabled():
        raise EnvironmentError('environment_management_disabled')
    address = os.environ.get('QUICKQUIP_ENV_SOCKET')
    write_actions = ('preview', 'changes', 'list', 'operation', 'retry')
    if action in write_actions or (isinstance(body, dict) and body.get('role') == 'web'):
        address = os.environ.get('QUICKQUIP_ENV_WRITE_SOCKET', address)
    if not address:
        if os.getenv('QUICKQUIP_MANAGED_CONTAINER') == '1':
            raise EnvironmentError('Adopt the environment agent Compose template first')
        return Store(PROJECT_ROOT).execute(action, body)
    if action == 'initialize':
        # The agent initializes before exposing either socket.
        return {'initialized': True}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(15)
        client.connect(address)
        client.sendall(json.dumps({'action': action, 'body': body or {}}).encode() + b'\n')
        with client.makefile('rb') as stream:
            raw = stream.readline(LIMIT + 1)
        if not raw or not raw.endswith(b'\n') or len(raw) > LIMIT:
            raise OSError('Incomplete or oversized environment response')
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise OSError('Invalid environment response') from exc
    if not isinstance(result, dict):
        raise OSError('Invalid environment response')
    if 'error' in result:
        error = result['error']
        raise EnvironmentError(
            error if isinstance(error, str) else 'Environment operation failed; refresh or retry'
        )
    return result


def _ensure_socket_parent(path: Path, dir_mode: int) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
    if os.name == 'nt' or not hasattr(os, 'geteuid'):
        return
    st = os.lstat(parent)
    euid = os.geteuid()
    if st.st_uid == euid or euid == 0:
        os.chmod(parent, dir_mode)
    elif not os.access(parent, os.R_OK | os.W_OK | os.X_OK):
        raise PermissionError(
            f'Socket directory {parent} is not accessible '
            f'(mode {oct(st.st_mode & 0o7777)}, uid {st.st_uid}, euid {euid})'
        )


def main():
    if BoundedThreadingUnixStreamServer is None:
        raise OSError('Unix domain sockets are not supported on this platform')
    enabled = environment_management_enabled()
    socket_mode, dir_mode, umask_value = resolve_socket_mode()
    address = Path(os.environ['QUICKQUIP_ENV_SOCKET'])
    store = Store(Path(os.environ['QUICKQUIP_ENV_ROOT'])) if enabled else None
    if store is not None:
        store.execute('initialize')
    _ensure_socket_parent(address, dir_mode)

    class Handler(socketserver.StreamRequestHandler):
        writable = False

        def handle(self):
            try:
                self.request.settimeout(15)
                raw = self.rfile.readline(LIMIT + 1)
                if len(raw) > LIMIT:
                    raise EnvironmentError('Request too large')
                if not raw:
                    return
                if store is None:
                    self._send({'error': 'environment_management_disabled'})
                    return
                request = json.loads(raw)
                if not isinstance(request, dict):
                    raise EnvironmentError('Invalid request envelope')
                action = request.get('action')
                body = request.get('body')
                if not isinstance(action, str):
                    raise EnvironmentError('Invalid request action')
                if body is not None and not isinstance(body, dict):
                    raise EnvironmentError('Invalid request body')
                if action == 'initialize':
                    raise EnvironmentError('Initialization belongs to agent startup')
                if action in ('preview', 'changes') and not self.writable:
                    raise EnvironmentError('Read-only environment endpoint')
                if not self.writable and action in ('snapshot', 'ack'):
                    if isinstance(body, dict) and body.get('role') == 'web':
                        raise EnvironmentError('Read-only environment endpoint')
                    if action == 'snapshot':
                        body = {**(body or {}), 'role': 'bot'}
                result = store.execute(action, body)
            except Exception as exc:
                logger.warning('Environment agent request failed (%s)', type(exc).__name__)
                result = {'error': 'Environment operation failed; refresh or retry'}
            self._send(result)

        def _send(self, result):
            try:
                self.wfile.write(json.dumps(result).encode() + b'\n')
            except OSError:
                pass

    class Writer(Handler):
        writable = True

    writer = Path(os.environ['QUICKQUIP_ENV_WRITE_SOCKET'])
    _ensure_socket_parent(writer, dir_mode)
    # A process lease prevents unlinking another live agent's listening socket.
    from filelock import FileLock
    with FileLock(str(address) + '.lock', timeout=0):
        address.unlink(missing_ok=True)
        writer.unlink(missing_ok=True)
        old_umask = os.umask(umask_value)
        try:
            server = BoundedThreadingUnixStreamServer(str(address), Handler)
            try:
                write_server = BoundedThreadingUnixStreamServer(str(writer), Writer)
            except BaseException:
                server.server_close()
                raise
        finally:
            os.umask(old_umask)
        with server, write_server:
            os.chmod(address, socket_mode)
            os.chmod(writer, socket_mode)
            threading.Thread(target=write_server.serve_forever, daemon=True).start()
            server.serve_forever()


if __name__ == '__main__':
    main()
