"""Classify only credential consumers whose hot loading is implemented."""
from contextlib import closing
import json
import logging
from pathlib import Path
import re
import sqlite3

logger = logging.getLogger(__name__)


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
            with closing(
                sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)
            ) as connection:
                connection.execute('PRAGMA busy_timeout = 5000')
                documents.extend(
                    (scope, json.loads(row[0])) for row in connection.execute(query)
                )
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
