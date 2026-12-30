"""Application service shared by configuration CLI, Web Admin and bot control."""

from __future__ import annotations

import copy
from functools import wraps
import json
import logging
import sqlite3
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

from filelock import FileLock

from dataclasses import dataclass
from typing import Callable

from quickquip.common.paths import CONFIG_LLM_TOML
from quickquip.llm.config_document import (
    ConfigError,
    document_touches_sensitive_diff,
    empty_document,
    provider_touches_credential_delivery,
    sanitize_legacy_published_document,
    upgrade_document,
    TOOL_UPGRADE_KINDS,
    validate_document,
)
from quickquip.llm.config_store import (
    ConfigStore, SCHEMA_VERSION, dumps, next_revision, project_document,
)
from quickquip.llm.config_durability import ensure_directory
from quickquip.llm.config_tasks import ConfigTaskQueue

from quickquip.llm.config_validation import document_diff as document_diff, validation_report

from quickquip.configuration.paths import PATHS


@dataclass(frozen=True, slots=True)
class AuthorizationContext:
    """Explicit authorization context evaluated atomically inside ConfigService locks."""

    sudo_active: bool = True
    on_sudo_required: Callable[[], None] | None = None

    def require_sudo(self) -> None:
        if self.sudo_active:
            return
        if self.on_sudo_required is not None:
            self.on_sudo_required()
            return
        raise ConfigError("sudo_required", "Sudo elevation required")

DEFAULT_CONFIG_DB = PATHS.configuration
MAX_NOTE_LENGTH = 120
_MAX_PENDING_NOTE_RECONCILIATIONS = 256
_PENDING_NOTE_LOCK = threading.Lock()
# Process-local, bounded reconciliation state for transient post-commit note failures.
# Keyed by (resolved_db_path, target_revision) -> (request_id, intended_note, baseline_note).
_PENDING_NOTE_RECONCILIATIONS: dict[tuple[str, int], tuple[str, str, str]] = {}
logger = logging.getLogger(__name__)


def _clean_note(note):
    """Version notes are single-line labels shown as ``YYYY-MM-DD HH:mm (note)``."""
    if note is None:
        return None
    if not isinstance(note, str) or "\x00" in note:
        raise ConfigError("invalid_field", "Note must be a string", field_path="note")
    cleaned = " ".join(note.split())
    if len(cleaned) > MAX_NOTE_LENGTH:
        raise ConfigError(
            "invalid_field",
            f"Note must be at most {MAX_NOTE_LENGTH} characters",
            field_path="note",
        )
    return cleaned


def _set_note(conn, revision, note):
    conn.execute(
        "INSERT INTO config_revisions(revision,note) VALUES(?,?) "
        "ON CONFLICT(revision) DO UPDATE SET note=excluded.note",
        (revision, note),
    )


def _version(conn, revision):
    row = conn.execute(
        "SELECT saved_at,note FROM config_revisions WHERE revision=?", (revision,)
    ).fetchone()
    return {"saved_at": row["saved_at"], "note": row["note"]} if row else {
        "saved_at": None,
        "note": "",
    }


def configuration_mutation(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        from quickquip.common.config_writes import ConfigurationBusy, configuration_write

        try:
            with configuration_write(self.data_dir):
                return method(self, *args, **kwargs)
        except ConfigurationBusy as exc:
            raise ConfigError("configuration_busy", str(exc)) from exc
    return guarded


class ConfigService:
    def __init__(
        self,
        path=DEFAULT_CONFIG_DB,
        *,
        config_dir=None,
        runtime_path=None,
        data_dir=None,
        skills_root=None,
    ):
        self.path = Path(path)
        self.config_dir = Path(config_dir) if config_dir else (
            self.path.parent.parent if self.path.parent.name == "managed"
            else self.path.parent.parent / "config"
        )
        self.data_dir = Path(data_dir) if data_dir is not None else (self.config_dir.parent / "data"
                         if config_dir is not None or self.path.parent.name == "managed"
                         else self.path.parent)
        self.skills_root = (
            Path(skills_root)
            if skills_root is not None
            else (
                self.data_dir.parent / "skills"
                if self.data_dir.name == "data"
                else self.config_dir.parent / "skills"
            )
        )
        from quickquip.llm.config_execution_store import ConfigExecutionStore
        from quickquip.llm.scope_settings import ScopeSettingsRepository
        execution_path = runtime_path or (
            self.data_dir / "config_runtime.db" if self.path.parent.name == "managed"
            else (self.path.with_name(self.path.name + ".runtime.db")
                  if self.path.with_name(self.path.name + ".runtime.db").exists()
                  else self.path.with_name(self.path.stem + ".runtime.db"))
        )
        self.execution = ConfigExecutionStore(execution_path)
        self.scope_settings = ScopeSettingsRepository(self.path, data_dir=self.data_dir)
        from quickquip.llm.client_fingerprints.catalog import get_catalog

        get_catalog(self.config_dir)
        self._references_lock = FileLock(str(self.path) + ".references.lock", timeout=10)
        self.store = ConfigStore(self.path)
        self.tasks = ConfigTaskQueue(self.execution)

    @property
    def shared_lock(self):
        return self._references_lock

    def initialize(self, legacy_path=None, *, services_stopped=False):
        if self.path == DEFAULT_CONFIG_DB and not self.path.exists():
            from quickquip.configuration.migration import require_fresh_layout
            require_fresh_layout(PATHS.root)
        ensure_directory(self.path.parent)
        with FileLock(str(self.path) + ".init.lock", timeout=60):
            if self.path.exists():
                # An existing database is authoritative, including failure/new-schema cases.
                with self.shared_lock:
                    self.store.upgrade(services_stopped=services_stopped)
                self.store.verify()
                self.execution.verify()
                return self.read()
            report = None
            legacy = Path(legacy_path) if legacy_path else None
            if legacy and legacy.exists():
                from quickquip.llm.config_migration import migrate_legacy

                document, report = migrate_legacy(legacy)
            else:
                document = empty_document()
            document = validate_document(
                document, config_dir=self.config_dir, skills_root=self.skills_root
            )
            self.store.create(document, report, str(legacy or ""))
            try:
                self.execution.create(1, dumps(document), time.time())
            except BaseException:
                for suffix in ("", "-wal", "-shm"):
                    Path(str(self.path) + suffix).unlink(missing_ok=True)
                raise
        return self.read()

    def read(self, source="draft"):
        if source == "published":
            result = self.execution.read_published()
            return {"revision": result["revision"],
                    "document": upgrade_document(json.loads(result["document"]))[0]}
        with self.store.connect() as conn:
            meta = conn.execute("SELECT * FROM config_meta WHERE singleton=1").fetchone()
            if source == "draft":
                return {
                    "revision": meta["draft_revision"],
                    "document": upgrade_document(json.loads(meta["document"]))[0],
                }
            try:
                revision = int(source)
            except (TypeError, ValueError):
                raise ConfigError(
                    "invalid_field", "Invalid configuration source", field_path="source"
                ) from None
            row = conn.execute(
                "SELECT document FROM config_snapshots WHERE revision=?", (revision,)
            ).fetchone()
            if row is None:
                raise ConfigError("not_found", "Snapshot not found", details={"revision": revision})
            # Immutable format-1 snapshots are presented in the current format.
            return {"revision": revision, "document": upgrade_document(json.loads(row[0]))[0]}

    @staticmethod
    def _check_revision(conn, expected_revision):
        meta = conn.execute("SELECT * FROM config_meta WHERE singleton=1").fetchone()
        if expected_revision != meta["draft_revision"]:
            raise ConfigError(
                "revision_conflict",
                "Draft changed since it was read",
                details={"expected": expected_revision, "actual": meta["draft_revision"]},
            )
        return meta

    @configuration_mutation
    def migrate_legacy(self, path, expected_revision):
        from quickquip.llm.config_migration import migrate_legacy

        with self.shared_lock:
            if self.read()["revision"] != expected_revision:
                raise ConfigError(
                    "revision_conflict", "Draft changed before legacy asset preparation"
                )
            document, report = migrate_legacy(path)
            return {**self.replace(document, expected_revision), "migration": report}

    @configuration_mutation
    def replace(
        self,
        document,
        expected_revision,
        *,
        note=None,
        auth_ctx: AuthorizationContext | None = None,
    ):
        """Save a draft revision. Without an explicit note an unpublished draft keeps its
        note across saves; the first save after publishing starts unlabeled."""
        note = _clean_note(note)
        document = validate_document(
            copy.deepcopy(document), config_dir=self.config_dir, skills_root=self.skills_root
        )
        with self.shared_lock:
            cleared_revision: int | None = None
            same_doc_unchanged = False
            with self.store.connect(write=True) as conn:
                meta = self._check_revision(conn, expected_revision)
                if dumps(document) == meta["document"]:
                    same_doc_unchanged = True
                    if note is not None:
                        _set_note(conn, expected_revision, note)
                        cleared_revision = expected_revision
                else:
                    if auth_ctx is not None and not auth_ctx.sudo_active:
                        current_doc = upgrade_document(json.loads(meta["document"]))[0]
                        if document_touches_sensitive_diff(current_doc, document):
                            auth_ctx.require_sudo()
                    revision = next_revision(conn)
                    if note is None:
                        note = (
                            ""
                            if expected_revision == self.read("published")["revision"]
                            else _version(conn, expected_revision)["note"]
                        )
                    conn.execute(
                        "UPDATE config_meta SET draft_revision=?,document=? WHERE singleton=1",
                        (revision, dumps(document)),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO config_revisions(revision,saved_at,note) "
                        "VALUES(?,?,?)",
                        (revision, time.time(), note),
                    )
                    project_document(conn, document)
            if same_doc_unchanged:
                if cleared_revision is not None:
                    self._clear_pending_notes_for_revision(cleared_revision)
                return {"revision": expected_revision, "document": document}
        return {"revision": revision, "document": document}

    def update(
        self,
        expected_revision,
        transform,
        *,
        auth_ctx: AuthorizationContext | None = None,
    ):
        draft = self.read()
        if draft["revision"] != expected_revision:
            raise ConfigError(
                "revision_conflict",
                "Draft changed since it was read",
                details={"actual": draft["revision"]},
            )
        document = copy.deepcopy(draft["document"])
        transform(document)
        return self.replace(document, expected_revision, auth_ctx=auth_ctx)

    def patch_provider(
        self,
        provider_id,
        fields,
        expected_revision,
        *,
        auth_ctx: AuthorizationContext | None = None,
    ):
        if "id" in fields:
            raise ConfigError("invalid_field", "Provider identity is immutable", "fields.id")

        def transform(document):
            provider = next((p for p in document["providers"] if p["id"] == provider_id), None)
            if provider is None:
                raise ConfigError("not_found", "Provider not found")
            for key, value in fields.items():
                if key == "parameters":
                    if not isinstance(value, dict):
                        raise ConfigError(
                            "invalid_field", "Parameters must be an object", "fields.parameters"
                        )
                    # Parameter omissions keep their value; complex parameter objects replace whole.
                    provider["parameters"].update(value)
                else:
                    provider[key] = value

        return self.update(expected_revision, transform, auth_ctx=auth_ctx)

    def _pending_note_db_key(self) -> str:
        return str(self.path.resolve())

    def _record_pending_note(
        self, request_id: str, revision: int, intended_note: str, baseline_note: str
    ) -> None:
        key = (self._pending_note_db_key(), revision)
        with _PENDING_NOTE_LOCK:
            _PENDING_NOTE_RECONCILIATIONS.pop(key, None)
            _PENDING_NOTE_RECONCILIATIONS[key] = (request_id, intended_note, baseline_note)
            while len(_PENDING_NOTE_RECONCILIATIONS) > _MAX_PENDING_NOTE_RECONCILIATIONS:
                oldest = next(iter(_PENDING_NOTE_RECONCILIATIONS))
                _PENDING_NOTE_RECONCILIATIONS.pop(oldest, None)

    def _get_pending_note(self, revision: int) -> tuple[str, str, str] | None:
        key = (self._pending_note_db_key(), revision)
        with _PENDING_NOTE_LOCK:
            return _PENDING_NOTE_RECONCILIATIONS.get(key)

    def _clear_pending_notes_for_revision(self, revision: int) -> None:
        key = (self._pending_note_db_key(), revision)
        with _PENDING_NOTE_LOCK:
            _PENDING_NOTE_RECONCILIATIONS.pop(key, None)

    def _try_set_note(
        self,
        revision: int,
        note: str,
        *,
        expected_note: str | None = None,
    ) -> bool:
        """Best-effort post-commit revision note persistence (never fails a committed enqueue).

        Returns True when the revision note is reconciled (written, already matched, or
        superseded by another write when ``expected_note`` is supplied), and False when
        the database write failed transiently and may be reconciled on idempotent retry.
        """
        try:
            with self.store.connect(write=True) as conn:
                existing_note = _version(conn, revision)["note"]
                if expected_note is not None and existing_note != expected_note:
                    return True
                if existing_note != note:
                    _set_note(conn, revision, note)
            return True
        except (ConfigError, sqlite3.Error) as exc:
            logger.warning(
                "Post-commit revision note update skipped for revision %s: %s",
                revision,
                exc,
            )
            return False

    @configuration_mutation
    def _enqueue(
        self,
        kind,
        source,
        request_id,
        payload=None,
        expected_revision=None,
        note=None,
        auth_ctx: AuthorizationContext | None = None,
        always_require_sudo: bool = False,
    ):
        note = _clean_note(note)
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise ConfigError("invalid_field", "request_id must contain 1 to 128 characters",
                              field_path="request_id")
        payload = payload or {}
        with self.shared_lock:
            with self.execution.connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM config_operations WHERE request_id=?", (request_id,)
                ).fetchone()
            if existing:
                if (existing["kind"] != kind or existing["payload"] != dumps(payload)
                    or (expected_revision is not None
                        and existing["target_revision"] != expected_revision)):
                    raise ConfigError(
                        "operation_conflict", "Request ID belongs to another operation"
                    )
                pending = self._get_pending_note(existing["target_revision"])
                if pending is not None and pending[0] == request_id:
                    _, intended_note, baseline_note = pending
                    if note is not None and note != intended_note:
                        raise ConfigError(
                            "operation_conflict",
                            "Request ID belongs to another operation",
                        )
                    if note == intended_note and self._try_set_note(
                        existing["target_revision"],
                        intended_note,
                        expected_note=baseline_note,
                    ):
                        self._clear_pending_notes_for_revision(
                            existing["target_revision"]
                        )
                return self.tasks.get(existing["id"])
            target = self.read(source)
            revision, document = target["revision"], target["document"]
            if expected_revision is not None and revision != expected_revision:
                raise ConfigError("revision_conflict", "Draft changed before operation enqueue")
            if kind == "probe" and source != "draft":
                sanitize_legacy_published_document(
                    document, config_dir=self.config_dir, skills_root=self.skills_root
                )
            else:
                validate_document(
                    document, config_dir=self.config_dir, skills_root=self.skills_root
                )
            requires_sudo = False
            if kind == "probe":
                provider = next((p for p in document["providers"]
                                 if p["id"] == payload["provider_id"]), None)
                if not provider or not any(m["model"] == payload["model"]
                                           for m in provider["models"]):
                    raise ConfigError("invalid_reference", "Unknown probe target", "model")
                if auth_ctx is not None and not auth_ctx.sudo_active:
                    if always_require_sudo:
                        requires_sudo = True
                    elif source != "published":
                        published_doc = self.read("published")["document"]
                        published_provider = next(
                            (
                                p
                                for p in published_doc.get("providers", [])
                                if p["id"] == payload["provider_id"]
                            ),
                            None,
                        )
                        if provider_touches_credential_delivery(
                            published_provider,
                            provider,
                            before_doc=published_doc,
                            after_doc=document,
                        ):
                            requires_sudo = True
            elif kind == "apply" and auth_ctx is not None and not auth_ctx.sudo_active:
                published_doc = self.read("published")["document"]
                if always_require_sudo or document_touches_sensitive_diff(published_doc, document):
                    requires_sudo = True
            if requires_sudo and auth_ctx is not None:
                auth_ctx.require_sudo()
            now = time.time()
            baseline_note = ""
            with self.store.connect(write=True) as conn:
                if source == "draft":
                    self._check_revision(conn, revision)
                if requires_sudo and auth_ctx is not None:
                    auth_ctx.require_sudo()
                baseline_note = _version(conn, revision)["note"]
                conn.execute("INSERT OR IGNORE INTO config_snapshots VALUES(?,?,?)",
                             (revision, dumps(document), now))
            with self.execution.connect(write=True) as conn:
                if kind == "apply" and conn.execute(
                    "SELECT 1 FROM config_operations WHERE kind='apply' "
                    "AND status IN ('queued','running')"
                ).fetchone():
                    raise ConfigError(
                        "operation_conflict", "A configuration apply is already pending"
                    )
                if kind == "probe":
                    from quickquip.llm.config_tasks import MAX_PENDING_PROBES

                    pending_probes = conn.execute(
                        "SELECT COUNT(*) FROM config_operations "
                        "WHERE kind='probe' AND status IN ('queued','running')"
                    ).fetchone()[0]
                    if pending_probes >= MAX_PENDING_PROBES:
                        raise ConfigError(
                            "queue_full",
                            f"Too many pending probe operations ({pending_probes})",
                        )
                if requires_sudo and auth_ctx is not None:
                    # Revalidate live session + sudo inside the final write transaction
                    # immediately before committing the enqueued operation.
                    auth_ctx.require_sudo()
                conn.execute("INSERT OR IGNORE INTO execution_snapshots VALUES(?,?,?)",
                             (revision, dumps(document), now))
                pinned = conn.execute(
                    "SELECT document FROM execution_snapshots WHERE revision=?", (revision,)
                ).fetchone()[0]
                if dumps(upgrade_document(json.loads(pinned))[0]) != dumps(document):
                    raise ConfigError(
                        "revision_conflict", "Execution revision has different content"
                    )
                identifier = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO config_operations "
                    "(id,request_id,kind,target_revision,status,stage,payload,"
                    "created_at,updated_at) "
                    "VALUES(?,?,?,?, 'queued','queued',?,?,?)",
                    (identifier, request_id, kind, revision, dumps(payload), now, now),
                )
            if note is not None:
                if self._try_set_note(revision, note):
                    self._clear_pending_notes_for_revision(revision)
                else:
                    self._record_pending_note(request_id, revision, note, baseline_note)
            elif kind == "apply":
                # A newer apply omitting note supersedes any older failed pending note write
                # on the same revision so historical retries cannot backfill stale notes.
                self._clear_pending_notes_for_revision(revision)
            return self.tasks.get(identifier)

    def read_execution(self, revision):
        with self.execution.connect() as conn:
            row = conn.execute("SELECT document FROM execution_snapshots WHERE revision=?",
                               (revision,)).fetchone()
        if row is None:
            raise ConfigError("not_found", "Execution input not found")
        return {"revision": revision, "document": upgrade_document(json.loads(row[0]))[0]}

    def apply(
        self,
        expected_revision,
        request_id,
        *,
        note=None,
        auth_ctx: AuthorizationContext | None = None,
    ):
        return self._enqueue(
            "apply",
            "draft",
            request_id,
            expected_revision=expected_revision,
            note=note,
            auth_ctx=auth_ctx,
        )

    @configuration_mutation
    def prepare_deployment(
        self,
        document,
        expected_revision,
        *,
        draft=None,
        note="qqsync",
        allow_legacy_published: bool = False,
    ):
        """Pin a deployment input while independently retaining the editable draft."""
        from quickquip.llm.config_deployment import prepare

        return prepare(
            self,
            document,
            expected_revision,
            draft=draft,
            note=_clean_note(note),
            allow_legacy_published=allow_legacy_published,
        )

    def apply_deployment(self, revision, request_id):
        """Apply a pinned deployment input without publishing an independent draft."""
        return self._enqueue("apply", revision, request_id, expected_revision=revision)

    @configuration_mutation
    def publish_offline(
        self,
        revision,
        request_id,
        stopped,
        *,
        environment=None,
        allow_legacy_published: bool = False,
        include_candidate_skills: bool = False,
    ):
        """Publish a validated deployment while holding the Bot lifetime lock."""
        from quickquip.llm.config_deployment import publish_offline

        return publish_offline(
            self,
            revision,
            request_id,
            stopped,
            environment=environment,
            allow_legacy_published=allow_legacy_published,
            include_candidate_skills=include_candidate_skills,
        )

    def probe(
        self,
        source,
        provider_id,
        model,
        request_id,
        payload=None,
        *,
        auth_ctx: AuthorizationContext | None = None,
        always_require_sudo: bool = False,
    ):
        if source not in ("draft", "published"):
            try:
                source = int(source)
            except (TypeError, ValueError):
                raise ConfigError(
                    "invalid_field", "Invalid configuration source", field_path="source"
                ) from None
        return self._enqueue(
            "probe",
            source,
            request_id,
            {**(payload or {}), "provider_id": provider_id, "model": model, "source": source},
            auth_ctx=auth_ctx,
            always_require_sudo=always_require_sudo,
        )

    def publish(self, operation_id, token, before_publish=None, boot_id=None):
        with self.shared_lock:
            if before_publish is not None:
                before_publish()
            return self._publish_locked(operation_id, token, boot_id=boot_id)

    def _publish_locked(self, operation_id, token, boot_id=None):
        with self.execution.connect(write=True) as conn:
            if boot_id is not None:
                self._assert_bot_boot(conn, boot_id)
            row = self.tasks.assert_claim(conn, operation_id, token)
            if row["kind"] != "apply":
                raise ConfigError("operation_conflict", "Only apply operations can publish")
            conn.execute(
                "UPDATE publication SET published_revision=? WHERE singleton=1",
                (row["target_revision"],),
            )
            conn.execute(
                "UPDATE config_operations SET stage='published',updated_at=? WHERE id=?",
                (time.time(), operation_id),
            )
        return row["target_revision"]

    @staticmethod
    def validate_group_reference(document, provider_id, model, field_path="group_settings"):
        if not provider_id and not model:
            return
        pid = provider_id or document["settings"]["runtime"]["default_provider"]
        if pid is None:
            pid = next((p["id"] for p in document["providers"] if p["enabled"]), None)
        provider = next((p for p in document["providers"] if p["id"] == pid and p["enabled"]), None)
        if provider is None:
            raise ConfigError(
                "dependency_conflict",
                "Group override references unavailable provider",
                field_path=field_path,
                details={"provider_id": pid},
            )
        selected = model or provider["default_model"]
        if not any(m["model"] == selected and m["enabled"] for m in provider["models"]):
            # Aliases resolve through the same enabled model list.
            alias = next((a["model"] for a in provider["aliases"] if a["alias"] == selected), None)
            if not alias or not any(
                m["model"] == alias and m["enabled"] for m in provider["models"]
            ):
                raise ConfigError(
                    "dependency_conflict",
                    "Group override references unavailable model",
                    field_path=field_path,
                    details={"provider_id": pid, "model": selected},
                )

    def validate_group_overrides(self, document):
        for row in self.scope_settings.list():
            self.validate_group_reference(
                document, row["provider_id"], row["model"], f"scope_settings.{row['group_id']}"
            )

    @configuration_mutation
    def update_group_override(self, group_id, **payload):
        with self.shared_lock:
            existing = self.scope_settings.get_group_settings(group_id)
            if "provider_id" in payload or "model" in payload:
                self.validate_group_reference(
                    self.read("published")["document"],
                    payload.get("provider_id", existing.provider_id),
                    payload.get("model", existing.model),
                )
            return self.scope_settings.update_group_settings(group_id, **payload)

    @configuration_mutation
    def delete_group_override(self, group_id):
        with self.shared_lock:
            return self.scope_settings.delete(group_id)

    @staticmethod
    def _assert_bot_boot(conn, boot_id):
        row = conn.execute("SELECT boot_id FROM bot_runtime WHERE singleton=1").fetchone()
        if row is None or row[0] != boot_id:
            raise ConfigError("runtime_superseded", "A newer bot boot owns configuration control")

    def assert_bot_boot(self, boot_id):
        with self.execution.connect() as conn:
            self._assert_bot_boot(conn, boot_id)

    def register_bot_boot(self, boot_id, loaded_revision, application_version=""):
        """Atomically advance the boot epoch; registration is separate from heartbeats."""
        with self.execution.connect(write=True) as conn:
            row = conn.execute("SELECT boot_id FROM bot_runtime WHERE singleton=1").fetchone()
            try:
                previous_epoch = int(row[0].split(":", 1)[0]) if row else 0
            except ValueError:
                previous_epoch = 0
            token = f"{previous_epoch + 1}:{boot_id}"
            conn.execute(
                """INSERT INTO bot_runtime VALUES(1,?,?,?,?,?)
                ON CONFLICT(singleton) DO UPDATE SET boot_id=excluded.boot_id,
                loaded_revision=excluded.loaded_revision,application_version=excluded.application_version,
                heartbeat_at=excluded.heartbeat_at,components=excluded.components""",
                (
                    token,
                    loaded_revision,
                    application_version,
                    time.time(),
                    dumps({}),
                ),
            )
            now = time.time()
            conn.execute(
                """UPDATE config_operations SET lease_until=0,updated_at=?
                WHERE status='running' AND kind='apply'""",
                (now,),
            )
            conn.execute(
                """UPDATE config_operations SET status='failed',stage='unconfirmed',
                error=?,updated_at=?,lease_until=NULL WHERE status='running' AND kind='probe'""",
                (
                    dumps(
                        {
                            "code": "probe_result_unconfirmed",
                            "message": "Probe interrupted by a newer bot boot",
                        }
                    ),
                    now,
                ),
            )
        return token

    def report_bot(self, boot_id, loaded_revision, components=None, application_version=""):
        with self.execution.connect(write=True) as conn:
            self._assert_bot_boot(conn, boot_id)
            conn.execute(
                """UPDATE bot_runtime SET loaded_revision=?,application_version=?,
                heartbeat_at=?,components=? WHERE singleton=1 AND boot_id=?""",
                (
                    loaded_revision,
                    application_version,
                    time.time(),
                    dumps(components or {}),
                    boot_id,
                ),
            )

    def status(self):
        observed = time.time()
        published_revision = self.read("published")["revision"]
        with self.execution.connect() as conn:
            row = conn.execute("SELECT * FROM bot_runtime WHERE singleton=1").fetchone()
        with self.store.connect() as conn:
            meta = conn.execute("SELECT * FROM config_meta WHERE singleton=1").fetchone()
            draft_version = _version(conn, meta["draft_revision"])
            published_version = _version(conn, published_revision)
            loaded_version = _version(conn, row["loaded_revision"]) if row else None
        bot = dict(row) if row else None
        if bot:
            bot.pop("singleton")
            bot["components"] = json.loads(bot["components"])
            bot["observed_at"] = observed
            bot["stale"] = observed - bot["heartbeat_at"] > 20
            bot["loaded_version"] = loaded_version
        return {
            "schema_version": SCHEMA_VERSION,
            "draft_revision": meta["draft_revision"], "draft_version": draft_version,
            "published_revision": published_revision, "published_version": published_version,
            "bot": bot,
        }

    def history(self):
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.revision,s.created_at,r.saved_at,COALESCE(r.note,'') AS note
                FROM config_snapshots s LEFT JOIN config_revisions r USING(revision)
                ORDER BY s.revision DESC"""
            )
            return {"snapshots": [dict(row) for row in rows]}

    def version(self, source="draft"):
        """Label of a draft/published/snapshot revision: saved time and operator note."""
        with self.store.connect() as conn:
            meta = conn.execute("SELECT * FROM config_meta WHERE singleton=1").fetchone()
            return _version(conn, self._revision(conn, meta, source))

    @configuration_mutation
    def set_note(self, source, note):
        note = _clean_note(note)
        if note is None:
            raise ConfigError("invalid_field", "Note must be a string", field_path="note")
        with self.shared_lock:
            with self.store.connect(write=True) as conn:
                meta = conn.execute("SELECT * FROM config_meta WHERE singleton=1").fetchone()
                target_revision = self._revision(conn, meta, source)
                _set_note(conn, target_revision, note)
            self._clear_pending_notes_for_revision(target_revision)
        return self.status()

    def _revision(self, conn, meta, source):
        if source == "draft":
            return meta["draft_revision"]
        if source == "published":
            return self.read("published")["revision"]
        try:
            revision = int(source)
        except (TypeError, ValueError):
            raise ConfigError(
                "invalid_field", "Invalid configuration source", field_path="source"
            ) from None
        if not conn.execute(
            "SELECT 1 FROM config_snapshots WHERE revision=?", (revision,)
        ).fetchone():
            raise ConfigError("not_found", "Snapshot not found", details={"revision": revision})
        return revision

    def restore_snapshot(
        self,
        revision,
        expected_revision,
        *,
        auth_ctx: AuthorizationContext | None = None,
    ):
        return self.replace(
            self.read(revision)["document"], expected_revision, auth_ctx=auth_ctx
        )

    def validate(self, document=None):
        return validation_report(
            self.read()["document"] if document is None else document,
            config_dir=self.config_dir,
            skills_root=self.skills_root,
        )

    def preview_import(self, document, expected_revision):
        draft = self.read()
        if draft["revision"] != expected_revision:
            raise ConfigError(
                "revision_conflict",
                "Draft changed since it was read",
                details={"actual": draft["revision"]},
            )
        upgraded, changes = upgrade_document(document)
        normalized = validate_document(
            upgraded, config_dir=self.config_dir, skills_root=self.skills_root
        )
        report = validation_report(
            normalized,
            draft["document"],
            config_dir=self.config_dir,
            skills_root=self.skills_root,
        )
        report["warnings"] = [
            {
                "code": ("tools_upgraded" if change["kind"] in TOOL_UPGRADE_KINDS
                         else "pricing_upgraded"),
                "field_path": change["field_path"],
                "message": "Historical configuration was upgraded",
                "details": change,
            }
            for change in changes
        ] + report["warnings"]
        return {
            **report,
            "document": normalized,
            "expected_draft_revision": draft["revision"],
        }

    def diff(self, source="draft", target="published"):
        return validation_report(
            self.read(source)["document"],
            self.read(target)["document"],
            config_dir=self.config_dir,
            skills_root=self.skills_root,
        )

    def backup(self, destination):
        from quickquip.llm.config_backup import backup
        return backup(self, destination)

    @configuration_mutation
    def restore_database(self, source, *, stopped=False):
        from quickquip.llm.config_backup import restore
        return restore(self, source, stopped=stopped)


@lru_cache(maxsize=1)
def get_config_service():
    service = ConfigService()
    service.initialize(CONFIG_LLM_TOML)
    return service
