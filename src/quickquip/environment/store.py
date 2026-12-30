"""Versioned, recoverable root environment edits; public results contain metadata only."""
from contextlib import contextmanager
from io import StringIO
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time

from filelock import FileLock

from quickquip.common.dotenv import DELETED, markers, read_environment
from quickquip.common.config_writes import (
    configuration_write,
    ensure_shared_dir,
    ensure_shared_file_mode,
    write_lock,
)
from quickquip.common.fs_durability import durable_write, sync_directory
from quickquip.common.runtime_environment import HOT, STARTUP
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.text import parse

logger = logging.getLogger(__name__)
_READ_HANDSHAKE_ACTIONS = frozenset({'initialize', 'snapshot', 'ack'})
MAX_OPERATIONS = 100
ADMIN_ONLY_SECRETS = frozenset({
    'WEB_ADMIN_PASSWORD',
    'WEB_ADMIN_SESSION_SECRET',
    'WEB_ADMIN_SUDO_TTL_MINUTES',
    'WEB_ADMIN_STEP_UP_REQUIRED',
})
BLOCKED_PREFIXES = (
    'PYTHON', 'LD_', 'COMPOSE_', 'DOCKER_', 'PIP_', 'PLAYWRIGHT_',
    'QUICKQUIP_DEPLOY_', 'QUICKQUIP_ENV_', 'QUICKQUIP_WEB_ADMIN_',
    'QUICKQUIP_EGRESS_', 'QUICKQUIP_CONFIG_SYNC_',
)
BLOCKED_NAMES = frozenset({
    'QUICKQUIP_MANAGED_CONTAINER', 'PATH', 'HOME', 'SHELL', 'ENV', 'BASH_ENV',
    'NODE_OPTIONS', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE',
    'CURL_CA_BUNDLE', 'UV_INDEX_URL', 'EGRESS_ALLOW_INTERNAL_TARGETS',
    'WEB_ADMIN_UDS', 'WEB_ADMIN_UDS_MODE', 'WEB_ADMIN_SESSION_SECRET',
    'WEB_ADMIN_TRUSTED_PROXIES', 'WEB_ADMIN_TRUST_PROXY_HEADERS',
    'WEB_ADMIN_SUDO_TTL_MINUTES', 'WEB_ADMIN_STEP_UP_REQUIRED',
})

NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


def is_blocked_variable(name):
    if not isinstance(name, str):
        return False
    upper = name.upper()
    if upper in BLOCKED_NAMES or upper.startswith(BLOCKED_PREFIXES):
        return True
    from quickquip.environment.catalog import CATALOG
    entry = CATALOG.get(name) or CATALOG.get(upper)
    if entry is not None:
        if entry.get('internal') is True:
            return True
        if any(
            rel.get('delivery') == 'container_env_fixed'
            for rel in entry.get('relations', ())
        ):
            return True
    return False


_OS_ROOT_PREFIXES = frozenset({
    '/', '/var', '/tmp', '/private', '/private/var', '/private/tmp',
    '/run', '/var/run', '/usr', '/bin', '/sbin', '/lib', '/lib64',
})


def _assert_no_symlink(path, *, base=None, label='Environment path'):
    """Reject symlinks on *path* and components between *base* and *path*.

    Never rejects OS root prefixes such as ``/var`` / ``/tmp`` on macOS or
    walks above *base* when *path* is inside *base*.
    """
    current = Path(path)
    if base is not None:
        base_path = Path(base)
        try:
            rel = current.relative_to(base_path)
        except ValueError:
            rel = None
        if rel is not None:
            cursor = base_path
            for part in rel.parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise EnvironmentError(f'{label} must not contain symbolic links')
            return
    cursor = current
    while True:
        if cursor.as_posix() in _OS_ROOT_PREFIXES or cursor.parent == cursor:
            break
        if cursor.is_symlink():
            raise EnvironmentError(f'{label} must not contain symbolic links')
        cursor = cursor.parent


def _read_regular_bytes(path, *, base=None, label='Environment file'):
    _assert_no_symlink(path, base=base, label=label)
    if os.name != 'nt' and hasattr(os, 'O_NOFOLLOW'):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise EnvironmentError(f'{label} must be a regular file') from exc
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise EnvironmentError(f'{label} must be a regular file')
            return stream.read()
    if not path.exists():
        return None
    if not path.is_file():
        raise EnvironmentError(f'{label} must be a regular file')
    return path.read_bytes()


def _trim_operations(operations):
    if len(operations) <= MAX_OPERATIONS:
        return operations
    ordered = sorted(
        operations.items(),
        key=lambda item: item[1].get('saved_at', 0),
    )
    return dict(ordered[-MAX_OPERATIONS:])


class EnvironmentError(ValueError):
    pass


def mode(name, references=()):
    if name in HOT:
        return 'hot'
    if name in references:
        return 'credential'
    if name in STARTUP:
        return 'restart'
    return 'unknown'


def warning(name):
    if name == 'QUICKQUIP_ENV_MANAGEMENT_ENABLED':
        return '管理开关在进程启动时读取；修改后需重启 Bot 和 Web Admin。'
    if name.startswith(('QUICKQUIP_DEPLOY_', 'PYTHON', 'LD_', 'COMPOSE_', 'DOCKER_')):
        return '修改会影响后续部署或进程执行环境，请确认目标和恢复方式。'
    if name in STARTUP:
        return '修改后需重启对应服务；Docker 部署需重新创建容器。'
    return ''


def literal(name, value):
    # The marker keeps source startup literal too; Compose consumes $$ as a literal $.
    return name + '=' + json.dumps(value.replace('$', '$$'), ensure_ascii=False) + (
        ' # quickquip:literal\n'
    )


class Store:
    def __init__(self, root, *, state_dir=None):
        self.root = Path(root)
        configured = (
            state_dir if state_dir is not None else os.environ.get('QUICKQUIP_ENV_STATE_DIR')
        )
        self.directory = (
            Path(configured).expanduser() if configured else self.root / 'data/environment'
        )
        self.path = self.root / '.env'
        self._local_lock = threading.RLock()

    def _check_paths(self, *filenames):
        _assert_no_symlink(self.path, base=self.root, label='Root environment')
        _assert_no_symlink(self.directory, base=self.root, label='Environment state directory')
        for name in filenames:
            _assert_no_symlink(
                self.directory / name, base=self.directory, label='Environment state file'
            )

    def _pending_marker_path(self):
        return self.root / 'data/environment/active.json'

    def _set_pending_marker(self):
        marker = self._pending_marker_path()
        if marker == self.directory / 'active.json':
            return
        _assert_no_symlink(marker, base=self.root, label='Environment pending marker')
        ensure_shared_dir(marker.parent, 0o2770)
        durable_write(marker, b'{"pending": true}\n', mode=0o660)

    def _clear_pending_marker(self):
        marker = self._pending_marker_path()
        if marker == self.directory / 'active.json':
            return
        if marker.exists() and not marker.is_symlink():
            marker.unlink(missing_ok=True)
            sync_directory(marker.parent)

    def _json(self, name, default):
        raw = _read_regular_bytes(
            self.directory / name, base=self.directory, label='Environment state file'
        )
        return json.loads(raw.decode('utf-8')) if raw is not None else default

    def _own(self, path):
        if getattr(os, 'geteuid', lambda: 1)() == 0 and self.path.exists():
            owner = self.path.stat()
            os.chown(path, owner.st_uid, owner.st_gid)

    def _write(self, name, value):
        self._check_paths(name)
        path = self.directory / name
        owner = None
        if getattr(os, 'geteuid', lambda: 1)() == 0 and self.path.exists():
            stat_info = self.path.stat()
            owner = (stat_info.st_uid, stat_info.st_gid)
        durable_write(path, json.dumps(value, ensure_ascii=False).encode(), mode=0o600, owner=owner)

    def _recover(self):
        self._check_paths('active.json', 'candidate.env')
        journal = self._json('active.json', None)
        if journal:
            # Persist the intended complete file before the metadata; repeating either
            # replacement after a crash is safe and never restores a committed old key.
            candidate_path = self.directory / 'candidate.env'
            candidate = _read_regular_bytes(
                candidate_path, base=self.directory, label='Environment candidate'
            )
            if candidate is None:
                logger.warning('Refusing environment recovery: candidate.env is missing')
                raise EnvironmentError(
                    'Environment recovery candidate integrity check failed; inspect private journal'
                )
            expected_sha = journal.get('candidate_sha256')
            actual_sha = hashlib.sha256(candidate).hexdigest()
            if (
                not isinstance(expected_sha, str)
                or not hmac.compare_digest(actual_sha, expected_sha)
            ):
                logger.warning(
                    'Refusing environment recovery: candidate checksum missing or mismatched'
                )
                raise EnvironmentError(
                    'Environment recovery candidate integrity check failed; inspect private journal'
                )
            current = _read_regular_bytes(self.path, base=self.root, label='Root environment')
            current = b'' if current is None else current
            if (hashlib.sha256(current).hexdigest() != journal['before']
                    and current != candidate):
                raise EnvironmentError(
                    'Environment changed during recovery; inspect private journal'
                )
            self._replace(candidate)
            self._write('state.json', journal['state'])
            self._write('operations.json', _trim_operations(journal['operations']))
            (self.directory / 'active.json').unlink()
            sync_directory(self.directory)
            candidate_path.unlink(missing_ok=True)
            self._clear_pending_marker()

    def _replace(self, data):
        _assert_no_symlink(self.path, base=self.root, label='Root environment')
        before = self.path.stat() if self.path.exists() else None
        target_mode = (before.st_mode & 0o777) if before else 0o600
        owner = (
            (before.st_uid, before.st_gid)
            if before and getattr(os, 'geteuid', lambda: 1)() == 0
            else None
        )
        if owner is not None:
            durable_write(self.path, data, mode=target_mode, owner=owner)
        else:
            durable_write(self.path, data, mode=target_mode)

    def _state(self):
        self._check_paths('state.json')
        state = self._json('state.json', {'salt': secrets.token_hex(32)})
        raw = _read_regular_bytes(self.path, base=self.root, label='Root environment')
        raw = b'' if raw is None else raw
        version = hmac.new(state['salt'].encode(), raw, hashlib.sha256).hexdigest()
        if state.get('version') != version:
            state.update(version=version)
            self._write('state.json', state)
        return state, raw

    def _values(self, raw, state):
        return read_environment(raw.decode('utf-8'))

    def _check_maintenance_markers(self):
        marker = self.root / 'data/config-sync/maintenance.json'
        if marker.exists():
            try:
                data = json.loads(marker.read_text(encoding='utf-8'))
                allow_start = isinstance(data, dict) and data.get('allow_start', False) is True
            except (json.JSONDecodeError, OSError, TypeError):
                allow_start = False
            if not allow_start:
                raise EnvironmentError('Configuration installation is in progress')
        if (self.root / 'data/qqconf/active.json').exists():
            raise EnvironmentError('Recover the interrupted configuration write first')

    def _ensure_state_dir(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != 'nt' and hasattr(os, 'geteuid'):
            euid = os.geteuid()
            st = os.lstat(self.directory)
            if st.st_uid == euid or euid == 0:
                if (st.st_mode & 0o7777) != 0o700:
                    os.chmod(self.directory, 0o700)
            elif not os.access(self.directory, os.R_OK | os.W_OK | os.X_OK):
                raise PermissionError(
                    f'Environment state directory {self.directory} is not accessible '
                    f'(mode {oct(st.st_mode & 0o7777)}, uid {st.st_uid}, euid {euid})'
                )
        self._own(self.directory)

    @contextmanager
    def _agent_lock(self):
        self._check_paths('agent.lock')
        self._ensure_state_dir()
        with self._local_lock, FileLock(str(self.directory / 'agent.lock'), timeout=10):
            yield

    @contextmanager
    def _guard(self, action):
        # Always acquire global write.lock (when needed) before agent.lock to keep
        # lock ordering strictly acyclic. Handshake/read actions skip write.lock so
        # startup and heartbeats never deadlock with qqsync waiting on consumers.
        if action in ('preview', 'changes'):
            from quickquip.common.config_writes import maintenance_owner
            with maintenance_owner('environment'), configuration_write(self.root / 'data'):
                with self._agent_lock():
                    yield
            return
        if action in _READ_HANDSHAKE_ACTIONS:
            with self._agent_lock():
                self._check_maintenance_markers()
                yield
            return
        directory = self.root / 'data/config-sync'
        ensure_shared_dir(directory, 0o2770)
        ensure_shared_file_mode(directory / 'write.lock', 0o660, create=True)
        with write_lock(directory.resolve()):
            self._check_maintenance_markers()
            with self._agent_lock():
                yield

    @staticmethod
    def _validate_ack(body):
        role = body.get('role')
        if role not in ('bot', 'web'):
            raise EnvironmentError('Invalid consumer')
        version = body.get('version')
        if not isinstance(version, str) or len(version) > 128:
            raise EnvironmentError('Invalid ack version')
        boot_id = body.get('boot_id')
        if not isinstance(boot_id, str) or len(boot_id) > 128:
            raise EnvironmentError('Invalid ack boot_id')
        updated_at = body.get('updated_at')
        if (
            isinstance(updated_at, bool)
            or not isinstance(updated_at, (int, float))
            or not math.isfinite(updated_at)
        ):
            raise EnvironmentError('Invalid ack timestamp')
        names = body.get('names')
        if (
            not isinstance(names, list)
            or len(names) > 512
            or any(not isinstance(item, str) or not NAME.fullmatch(item) for item in names)
        ):
            raise EnvironmentError('Invalid ack names')
        startup_values = None
        if 'startup_values' in body:
            raw_startup = body['startup_values']
            if not isinstance(raw_startup, dict) or len(raw_startup) > 512:
                raise EnvironmentError('Invalid ack startup_values')
            for key, value in raw_startup.items():
                if (
                    not isinstance(key, str)
                    or not NAME.fullmatch(key)
                    or not isinstance(value, str)
                    or len(value) > 65536
                ):
                    raise EnvironmentError('Invalid ack startup_values entry')
            startup_values = raw_startup
        ack = {
            'role': role,
            'version': version,
            'boot_id': boot_id,
            'updated_at': updated_at,
            'names': names,
        }
        return ack, startup_values

    def _record_ack(self, state, body):
        ack, startup_values = self._validate_ack(body)
        role = ack['role']
        old = self._json(role + '.json', {})
        if startup_values is not None:
            ack['_startup'] = {name: self._fingerprint(state, True, value)
                               for name, value in startup_values.items()}
        elif old.get('boot_id') == ack['boot_id']:
            ack['_startup'] = old.get('_startup', {})
        self._write(role + '.json', ack)
        return {'acknowledged': True}

    def _snapshot_response(self, state, raw, body):
        managed, deleted = markers(raw.decode('utf-8'))
        values = self._values(raw, state)
        if body.get('role') != 'web':
            values = {k: v for k, v in values.items() if k not in ADMIN_ONLY_SECRETS}
            managed = managed - ADMIN_ONLY_SECRETS
            deleted = deleted - ADMIN_ONLY_SECRETS
        return {'version': state['version'], 'values': values,
                'managed': sorted(managed), 'deleted': sorted(deleted)}

    def _is_superseded(self, state, raw, record):
        desired = record.get('_desired', {})
        if not desired:
            return False
        current = self._values(raw, state)
        return any(
            digest != self._fingerprint(state, name in current, current.get(name, ''))
            for name, digest in desired.items()
        )

    def execute(self, action, body=None):
        if body is None:
            body = {}
        elif not isinstance(body, dict):
            raise EnvironmentError('Invalid request payload')
        if action in _READ_HANDSHAKE_ACTIONS:
            need_recover = False
            need_adopt = False
            with self._agent_lock():
                self._check_maintenance_markers()
                if (self.directory / 'active.json').exists():
                    need_recover = True
                else:
                    state, raw = self._state()
                    if action == 'initialize':
                        if not (self.root / 'data/config-sync/maintenance.json').exists():
                            adopted, _ = self._pending_deletions(raw)
                            need_adopt = bool(adopted)
                        if not need_adopt:
                            return {'initialized': True}
                    elif action == 'snapshot':
                        return self._snapshot_response(state, raw, body)
                    else:
                        return self._record_ack(state, body)
            if need_recover:
                # Release agent.lock before write.lock to keep ordering strictly
                # write.lock -> agent.lock.
                directory = self.root / 'data/config-sync'
                ensure_shared_dir(directory, 0o2770)
                ensure_shared_file_mode(directory / 'write.lock', 0o660, create=True)
                with write_lock(directory.resolve()):
                    self._check_maintenance_markers()
                    with self._agent_lock():
                        self._recover()
                        state, raw = self._state()
                        if action == 'snapshot':
                            return self._snapshot_response(state, raw, body)
                        if action == 'ack':
                            return self._record_ack(state, body)
                        if not (directory / 'maintenance.json').exists():
                            adopted, _ = self._pending_deletions(raw)
                            need_adopt = bool(adopted)
                if not need_adopt:
                    return {'initialized': True}
            if need_adopt:
                from filelock import Timeout
                from quickquip.common.config_writes import (
                    ConfigurationBusy,
                    check_writable,
                    maintenance_owner,
                )
                sync_dir = self.root / 'data/config-sync'
                ensure_shared_dir(sync_dir, 0o2770)
                ensure_shared_file_mode(sync_dir / 'write.lock', 0o660, create=True)
                try:
                    with (
                        maintenance_owner('environment'),
                        FileLock(str(sync_dir.resolve() / 'write.lock'), timeout=0, mode=0o660),
                    ):
                        check_writable(self.root / 'data')
                        with self._agent_lock():
                            if not (sync_dir / 'maintenance.json').exists():
                                self._recover()
                                state, raw = self._state()
                                self._adopt_deletions(state, raw)
                except (ConfigurationBusy, Timeout) as exc:
                    logger.warning(
                        'Skipping optional startup deletion adoption while configuration '
                        'lock is busy (%s)',
                        type(exc).__name__,
                    )
            return {'initialized': True}
        with self._guard(action):
            self._ensure_state_dir()
            self._recover()
            state, raw = self._state()
            if action == 'list':
                return self._listing(
                    state, raw, include_directory=body.get('include_directory') is True)
            if action in ('operation', 'retry'):
                operations = self._json('operations.json', {})
                result = operations.get(body.get('id'))
                if result is None:
                    raise EnvironmentError('Operation not found')
                from quickquip.environment.policy import provider_references
                references = provider_references(self.root)
                rows = [{**row, 'mode': mode(row['name'], references),
                         'references': references.get(row['name'], [])}
                        for row in result['changes']]
                superseded = self._is_superseded(state, raw, result)
                return {**{k: v for k, v in result.items() if not k.startswith('_')},
                        'changes': rows, 'phase': 'superseded' if superseded else result['phase'],
                        'consumers': self._consumers(),
                        'states': self._statuses(state, raw, rows)}
            if action not in ('preview', 'changes'):
                raise EnvironmentError('Unknown environment operation')
            if action == 'changes':
                operations = self._json('operations.json', {})
                previous = operations.get(body.get('request_id'))
                if previous:
                    digest = hmac.new(state['salt'].encode(),
                                      json.dumps(body.get('changes', []), sort_keys=True).encode(),
                                      hashlib.sha256).hexdigest()
                    if previous.get('_digest') != digest:
                        raise EnvironmentError('Request ID already used for different changes')
                    superseded = self._is_superseded(state, raw, previous)
                    return {
                        **{k: v for k, v in previous.items() if not k.startswith('_')},
                        'phase': 'superseded' if superseded else previous['phase'],
                        'consumers': self._consumers(),
                        'states': self._statuses(state, raw, previous.get('changes', [])),
                    }
            if body.get('expected_version') != state['version']:
                raise EnvironmentError('Environment changed; refresh before saving')
            operations = self._json('operations.json', {})
            request_id = body.get('request_id', '')
            if action == 'changes' and not ID.fullmatch(request_id):
                raise EnvironmentError('Invalid request ID')
            if action == 'changes' and request_id in operations:
                raise EnvironmentError('Request already submitted; query its operation ID')
            candidate, changed = self._candidate(raw, body.get('changes', []))
            result = {'id': request_id, 'phase': 'saved', 'changes': changed}
            if action == 'preview':
                return result
            state['version'] = hmac.new(
                state['salt'].encode(), candidate, hashlib.sha256
            ).hexdigest()
            result.update(version=state['version'], saved_at=time.time())
            operations[request_id] = {**result, '_digest': hmac.new(
                state['salt'].encode(),
                json.dumps(body.get('changes', []), sort_keys=True).encode(),
                hashlib.sha256).hexdigest()}
            desired = read_environment(candidate.decode())
            operations[request_id]['_desired'] = {
                row['name']: self._fingerprint(
                    state, row['name'] in desired, desired.get(row['name'], '')
                ) for row in changed
            }
            self._commit(state, raw, candidate, operations)
            return {**result, 'consumers': self._consumers(),
                    'states': self._statuses(state, candidate, changed)}

    def _commit(self, state, raw, candidate, operations):
        self._check_paths('candidate.env', 'active.json')
        trimmed = _trim_operations(operations)
        state['version'] = hmac.new(
            state['salt'].encode(), candidate, hashlib.sha256
        ).hexdigest()
        owner = None
        if getattr(os, 'geteuid', lambda: 1)() == 0 and self.path.exists():
            stat_info = self.path.stat()
            owner = (stat_info.st_uid, stat_info.st_gid)
        durable_write(self.directory / 'candidate.env', candidate, mode=0o600, owner=owner)
        self._set_pending_marker()
        self._write('active.json', {
            'state': state,
            'operations': trimmed,
            'before': hashlib.sha256(raw).hexdigest(),
            'candidate_sha256': hashlib.sha256(candidate).hexdigest(),
        })
        self._recover()

    def _pending_deletions(self, raw):
        # Only confirmed last operations qualify. A definition restored manually
        # or by configuration sync takes precedence over historical operations.
        try:
            values = parse('.env', raw)
            _, deleted = markers(raw.decode('utf-8'))
        except (ConfigError, UnicodeDecodeError) as exc:
            logger.warning(
                'Skipping automatic deletion adoption due to invalid root environment (%s)',
                type(exc).__name__,
            )
            return [], {}
        operations = self._json('operations.json', {})
        last = {}
        for operation in sorted(operations.values(), key=lambda item: item.get('saved_at', 0)):
            for change in operation.get('changes', []):
                last[change['name']] = change['action']
        adopted = sorted(name for name, action in last.items()
                         if action == 'delete' and name not in values and name not in deleted)
        return adopted, operations

    def _adopt_deletions(self, state, raw):
        adopted, operations = self._pending_deletions(raw)
        if adopted:
            prefix = b'\n' if raw and not raw.endswith(b'\n') else b''
            candidate = raw + prefix + ''.join(
                '# quickquip:deleted ' + name + '\n' for name in adopted
            ).encode()
            self._commit(state, raw, candidate, operations)

    @staticmethod
    def _fingerprint(state, present, value):
        return hmac.new(state['salt'].encode(), json.dumps([present, value]).encode(),
                        hashlib.sha256).hexdigest()

    def _consumers(self):
        result = {}
        for role in ('bot', 'web'):
            ack = self._json(role + '.json', None)
            result[role] = ({k: v for k, v in ack.items() if not k.startswith('_')}
                            if ack else None)
        return result

    def _statuses(self, state, raw, rows):
        values = self._values(raw, state)
        statuses = {}
        for row in rows:
            name = row['name']
            statuses[name] = {}
            for role in ('bot', 'web'):
                ack = self._json(role + '.json', None)
                if not ack or time.time() - ack['updated_at'] > 20:
                    status = 'waiting'
                elif row['mode'] != 'restart':
                    if ack['version'] != state['version']:
                        status = 'loading'
                    else:
                        status = 'synced' if row['mode'] == 'unknown' else 'loaded'
                else:
                    startup = ack.get('_startup', {})
                    expected = self._fingerprint(state, name in values, values.get(name, ''))
                    actual = startup.get(name, self._fingerprint(state, False, ''))
                    status = 'loaded' if expected == actual else 'restart'
                statuses[name][role] = status
        return statuses

    def _listing(self, state, raw, include_directory=False):
        values = self._values(raw, state)
        from quickquip.environment.policy import provider_references, read_llm_documents
        document_errors = []
        documents = read_llm_documents(self.root, errors=document_errors)
        references = provider_references(self.root, documents)
        rows = [
            {'name': name, 'assigned': bool(value), 'mode': mode(name, references),
             'references': references.get(name, []), 'warning': warning(name)}
            for name, value in sorted(values.items())]
        statuses = self._statuses(state, raw, rows)
        example = self.root / '.env.example'
        if not example.exists():
            example = Path('/app/.env.example')
        example_values = (read_environment(example.read_text(encoding='utf-8'))
                          if example.exists() else {})
        suggestions = sorted(
            name for name in set(example_values) - set(values) if not is_blocked_variable(name)
        )
        result = {'version': state['version'], 'suggestions': suggestions,
                  'variables': [{**row, 'states': statuses[row['name']]} for row in rows],
                  'consumers': self._consumers()}
        if include_directory:
            from quickquip.environment.consumption import build_directory
            managed, deleted = markers(raw.decode('utf-8'))
            directory = build_directory(
                self.root, documents, result['variables'],
                warning_for_name=warning, references=references,
                mode_for=lambda name: mode(name, references),
                values=values, deleted=deleted, managed=managed,
                example_names=set(example_values))
            if document_errors:
                directory['directory_errors'] = [*directory['directory_errors'], *document_errors]
            result.update(directory)
        return result

    def _candidate(self, raw, changes):
        from dotenv.parser import parse_stream
        if not isinstance(changes, list) or not changes or len(changes) > 256:
            raise EnvironmentError('Submit between 1 and 256 changes')
        old = parse('.env', raw)
        _, deleted = markers(raw.decode('utf-8'))
        from quickquip.environment.policy import provider_references
        references = provider_references(self.root)
        edits = {}
        descriptions = []
        for item in changes:
            name, op = item.get('name', ''), item.get('action')
            if not isinstance(name, str) or not NAME.fullmatch(name) or name in edits:
                raise EnvironmentError('Invalid or duplicate variable name')
            if is_blocked_variable(name):
                raise EnvironmentError(
                    f'blocked_variable: {name} is managed by the host and cannot be modified'
                )
            if op not in ('create', 'replace', 'empty', 'delete'):
                raise EnvironmentError('Invalid edit action')
            if (op == 'create') == (name in old and name not in deleted):
                raise EnvironmentError('Variable existence changed: ' + name)
            value = '' if op == 'empty' else item.get('value', '')
            if not isinstance(value, str) or '\x00' in value or len(value) > 65536:
                raise EnvironmentError('Invalid value for ' + name)
            value = value.replace('\r\n', '\n').replace('\r', '\n')
            choices = {'QUICKQUIP_DEPLOY_LOCATION': {'local', 'cloud'},
                       'QUICKQUIP_DEPLOY_RUNTIME': {'source', 'docker'}}
            if op != 'delete' and name in choices and value and value not in choices[name]:
                raise EnvironmentError('Invalid deployment mode for ' + name)
            edits[name] = None if op == 'delete' else literal(name, value)
            descriptions.append({'name': name, 'action': op, 'mode': mode(name, references),
                                 'references': references.get(name, []),
                                 'warning': warning(name)})
        output = []
        seen = set()
        for binding in parse_stream(StringIO(raw.decode())):
            key = binding.key
            if key is None:
                match = DELETED.fullmatch(binding.original.string.strip())
                if match:
                    key = match[1]
            if key not in edits:
                output.append(binding.original.string)
            elif key not in seen:
                output.append(edits[key] or '# quickquip:deleted ' + key + '\n')
                seen.add(key)
        if output and not output[-1].endswith('\n'):
            output.append('\n')
        output.extend(
            value or '# quickquip:deleted ' + key + '\n'
            for key, value in edits.items() if key not in seen
        )
        candidate = ''.join(output).replace('\r\n', '\n').encode()
        parse('.env', candidate)
        resolved = read_environment(candidate.decode())
        for item in changes:
            if item['action'] in ('create', 'replace'):
                expected = item.get('value', '').replace('\r\n', '\n').replace('\r', '\n')
                if resolved[item['name']] != expected:
                    raise EnvironmentError('Value cannot be represented in dotenv')
        return candidate, descriptions
