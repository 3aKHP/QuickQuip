"""Classify only credential consumers whose hot loading is implemented."""
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

logger = logging.getLogger(__name__)


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)


def _same_owner_uid(path: Path) -> bool:
    if not hasattr(os, 'geteuid'):
        return True
    try:
        return os.geteuid() == path.stat().st_uid
    except OSError:
        return False


def _query_ro_snapshot(path: Path, query: str) -> list[tuple]:
    """Read a consistent SQLite/WAL snapshot in a temp dir without touching source sidecars."""
    sources = (path, Path(str(path) + '-wal'), Path(str(path) + '-journal'))

    def versions() -> list[tuple[int, int, int] | None]:
        state: list[tuple[int, int, int] | None] = []
        for source in sources:
            try:
                info = source.lstat()
            except FileNotFoundError:
                state.append(None)
                continue
            if source.is_symlink():
                raise sqlite3.OperationalError(f'symlink not allowed: {source}')
            state.append((info.st_ino, info.st_size, info.st_mtime_ns))
        return state

    with tempfile.TemporaryDirectory(prefix='qq-env-ro-') as tmp_dir:
        tmp_db = Path(tmp_dir) / path.name
        copied = False
        for attempt in range(3):
            before = versions()
            if before[0] is None:
                raise FileNotFoundError(path)
            try:
                for source, suffix, entry in zip(sources, ('', '-wal', '-journal'), before):
                    destination = Path(str(tmp_db) + suffix)
                    if entry is not None:
                        shutil.copyfile(source, destination)
                    else:
                        destination.unlink(missing_ok=True)
            except FileNotFoundError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
                continue
            if versions() == before:
                copied = True
                break
            time.sleep(0.02)
        if not copied:
            raise sqlite3.OperationalError('database changed during snapshot copy')
        with closing(sqlite3.connect(tmp_db, timeout=5.0)) as connection:
            connection.execute('PRAGMA busy_timeout = 5000')
            connection.execute('PRAGMA query_only = ON')
            return connection.execute(query).fetchall()


def _query_ro(path: Path, query: str) -> list[tuple]:
    # Never open another UID's WAL database directly: a writable parent dir would
    # let SQLite create orphaned cross-UID -wal/-shm sidecars on close.
    if not _same_owner_uid(path):
        return _query_ro_snapshot(path, query)
    try:
        with closing(_connect_ro(path)) as connection:
            connection.execute('PRAGMA busy_timeout = 5000')
            return connection.execute(query).fetchall()
    except sqlite3.OperationalError:
        return _query_ro_snapshot(path, query)


def read_llm_documents(root, errors: list | None = None):
    root = Path(root)
    documents = []
    for scope, relative, query in (
        ('draft', 'config/managed/config.db', 'SELECT document FROM config_meta'),
        ('published', 'data/config_runtime.db', 'SELECT document FROM execution_snapshots '
         'JOIN publication ON revision=published_revision'),
    ):
        path = root / relative
        if not path.exists():
            continue
        try:
            rows = _query_ro(path, query)
            documents.extend((scope, json.loads(row[0])) for row in rows)
        except (sqlite3.Error, json.JSONDecodeError, OSError, ValueError) as exc:
            logger.warning(
                'Unable to read %s LLM configuration document (%s)',
                scope,
                type(exc).__name__,
            )
            if errors is not None:
                errors.append({'component': 'llm', 'code': 'directory_source_unavailable'})
    return documents


def provider_references(root, documents=None):
    if documents is None:
        documents = read_llm_documents(root)
    references = {}
    for _, document in documents:
        if not isinstance(document, dict):
            continue
        providers = document.get('providers')
        if not isinstance(providers, list):
            continue
        for provider in providers:
            if not isinstance(provider, dict):
                continue
            provider_id = provider.get('id')
            if not isinstance(provider_id, str) or not provider_id:
                continue
            names = set()
            api_key_env = provider.get('api_key_env')
            if isinstance(api_key_env, str) and api_key_env:
                names.add(api_key_env)
            headers = provider.get('headers')
            if isinstance(headers, dict):
                for value in headers.values():
                    if isinstance(value, str):
                        names.update(re.findall(r'\$\{([A-Za-z_][A-Za-z0-9_]*)', value))
            for name in names:
                references.setdefault(name, set()).add(provider_id)
    return {name: sorted(owners) for name, owners in references.items()}
