"""Process-local immutable environment views, pinned for one logical LLM task."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
import threading
import time
import uuid

_ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
_ACK_MAX_ITEMS = 512
_ACK_MAX_VALUE_LEN = 65536
HOT = frozenset({'TIEBA_FORUM_KEYWORD', 'TIEBA_FORUM_KEYWORDS'})
# These consumers read the process environment, outside the live credential snapshot.
STARTUP = frozenset({
    'DRIVER', 'HOST', 'PORT', 'TZ',
    'ONEBOT_ACCESS_TOKEN', 'ONEBOT_WS_URLS', 'ONEBOT_SECRET', 'ONEBOT_API_ROOTS',
    'QQ_ACCOUNT', 'SUPERUSERS',
    'WEB_ADMIN_HOST', 'WEB_ADMIN_PORT', 'WEB_ADMIN_PASSWORD', 'WEB_ADMIN_COOKIE_SECURE',
    'WEB_ADMIN_SESSION_TTL_HOURS', 'WEB_ADMIN_SESSION_MAX_AGE_HOURS',
    'WEB_ADMIN_SUDO_TTL_MINUTES', 'WEB_ADMIN_STEP_UP_REQUIRED',
    'WEB_ADMIN_UDS', 'WEB_ADMIN_UDS_MODE', 'WEB_ADMIN_ALLOWED_HOSTS',
    'WEB_ADMIN_TRUSTED_PROXIES', 'WEB_ADMIN_TRUST_PROXY_HEADERS', 'WEB_ADMIN_SESSION_SECRET',
    'QUICKQUIP_WEB_ADMIN_STATE_DIR',
    'QUICKQUIP_ENV_MANAGEMENT_ENABLED', 'QUICKQUIP_ENV_SOCKET',
    'QUICKQUIP_ENV_WRITE_SOCKET', 'QUICKQUIP_ENV_ROOT',
    'QUICKQUIP_ENV_STATE_DIR', 'QUICKQUIP_ENV_SOCKET_MODE',
    'QUICKQUIP_MANAGED_CONTAINER', 'QUICKQUIP_ONEBOT_RECORD_DIR',
    'QUICKQUIP_EGRESS_PROXY', 'EGRESS_ALLOW_INTERNAL_TARGETS',
    'TIEBA_ENABLED', 'TIEBA_SYNC_INTERVAL_SECONDS', 'TIEBA_MAX_POOL_SIZE',
    'TIEBA_DETAIL_FETCH_LIMIT', 'TIEBA_RECENT_SENT_LIMIT', 'TIEBA_RANDOM_AVOID_RECENT',
    'TIEBA_PREFER_IMAGE_THREADS', 'TIEBA_BROWSER_HEADLESS', 'TIEBA_BROWSER_CHANNEL',
})
_HIGH_PRIORITY = HOT | STARTUP


def _is_valid_ack_name(name):
    return isinstance(name, str) and bool(_ENV_NAME.fullmatch(name))


def _prioritize_ack_keys(keys, tiers):
    ordered = []
    remaining = set(keys)
    for tier in tiers:
        matched = sorted(remaining & tier)
        ordered.extend(matched)
        remaining.difference_update(matched)
        if len(ordered) >= _ACK_MAX_ITEMS:
            return ordered[:_ACK_MAX_ITEMS]
    ordered.extend(sorted(remaining))
    return ordered[:_ACK_MAX_ITEMS]


def _sanitize_ack_names(values, tiers):
    valid = {name for name in values if _is_valid_ack_name(name)}
    return sorted(_prioritize_ack_keys(valid, tiers))


def _sanitize_ack_startup(startup_values, tiers):
    valid = {
        key: value
        for key, value in startup_values.items()
        if _is_valid_ack_name(key)
        and isinstance(value, str)
        and len(value) <= _ACK_MAX_VALUE_LEN
    }
    return {key: valid[key] for key in _prioritize_ack_keys(valid.keys(), tiers)}

_values = None
_version = None
_lease = ContextVar('credential_environment', default=None)
_lock = threading.Lock()


def install(values, version):
    global _values, _version
    with _lock:
        _values, _version = dict(values), version


def managed():
    return _values is not None


def snapshot():
    leased = _lease.get()
    if leased is not None:
        return leased
    with _lock:
        return dict(os.environ) if _values is None else dict(_values)


def get(name, default=None):
    return snapshot().get(name, default)


@contextmanager
def credential_scope():
    if not managed():
        yield
        return
    token = _lease.set(snapshot())
    try:
        yield
    finally:
        _lease.reset(token)


def install_snapshot(result, baseline):
    """Overlay explicit managed values and tombstones on the legacy environment."""
    values = dict(baseline)
    for name in result['managed']:
        value = result['values'].get(name)
        if value is not None:
            values[name] = value
    for name in result['deleted']:
        values.pop(name, None)
    install(values, result['version'])
    return values


def start(loader, acknowledge, role):
    boot_id = uuid.uuid4().hex
    startup_values = dict(os.environ)
    first_ack = True
    def update():
        nonlocal first_ack
        result = loader()
        values = install_snapshot(result, startup_values)
        # Tieba's existing reload_config reads these two variables at task boundaries.
        for name in ('TIEBA_FORUM_KEYWORD', 'TIEBA_FORUM_KEYWORDS'):
            if name in values:
                os.environ[name] = values[name]
            else:
                os.environ.pop(name, None)
        tiers = (
            _HIGH_PRIORITY,
            set(result.get('managed') or ()) | set(result.get('deleted') or ()),
            set(result.get('values') or ()),
        )
        body = {'role': role, 'version': result['version'], 'boot_id': boot_id,
                'updated_at': time.time(), 'names': _sanitize_ack_names(values, tiers)}
        if first_ack:
            body['startup_values'] = _sanitize_ack_startup(startup_values, tiers)
        acknowledge(body)
        first_ack = False
    update()  # Bootstrap must not fall back to stale Docker-injected credentials.
    def poll():
        while True:
            time.sleep(5)
            try:
                update()
            except (OSError, ValueError):
                # Keep the last confirmed snapshot and let the expired ack show the outage.
                pass
    threading.Thread(target=poll, name='environment-refresh', daemon=True).start()
