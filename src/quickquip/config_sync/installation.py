"""Recoverable receiver-side installation of logical configuration snapshots."""

from copy import deepcopy
from contextlib import contextmanager, ExitStack
import hmac

from quickquip.common.config_writes import configuration_write, maintenance_owner
from quickquip.config_sync import capture
from quickquip.config_sync.bundle import digest
from quickquip.config_sync.host_files import restore_runtime_tree
from quickquip.config_sync.layout import Layout
from quickquip.config_sync.state import State, identifier, scrub_record_secrets
from quickquip.configuration.activity import stopped_service
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.images import write_settings
from quickquip.configuration.merge import reconcile, same
from quickquip.configuration.snapshot import strip_retired, strip_retired_files, validate
from quickquip.llm.config_document import (
    restore_runtime_defaults,
    validate_document,
)
from quickquip.llm.config_service import ConfigService


def _strip_capture(captured):
    if not isinstance(captured, dict) or not isinstance(captured.get("snapshot"), dict):
        return captured
    cleaned = strip_retired(captured["snapshot"])
    if cleaned is captured["snapshot"]:
        return captured
    return {**captured, "snapshot": cleaned}


def _same_document(left, right, *, config_dir=None) -> bool:
    """Compare stored and captured LLM documents across additive schema defaults."""
    if same(left, right):
        return True
    try:
        left_doc = deepcopy(left)
        right_doc = deepcopy(right)
        restore_runtime_defaults(left_doc)
        restore_runtime_defaults(right_doc)
        if same(left_doc, right_doc):
            return True
        return same(
            validate_document(left_doc, config_dir=config_dir, check_skills_filesystem=False),
            validate_document(right_doc, config_dir=config_dir, check_skills_filesystem=False),
        )
    except ConfigError:
        return False


class Installation:
    def __init__(self, root, *, release=None):
        self.layout = Layout(root, release=release)
        self.root = self.layout.root
        self.state = State(self.root / "data", private=self.root / ".config-sync")

    def _verify_target(self, record, *, expected_digest=None):
        target = record.get("target")
        actual_digest = digest(target)
        stored_digest = record.get("target_digest")
        if expected_digest is not None:
            if not isinstance(expected_digest, str) or not hmac.compare_digest(
                actual_digest, expected_digest
            ):
                raise ConfigError("target_tampered", "Configuration target digest mismatch")
            if not isinstance(stored_digest, str) or not hmac.compare_digest(
                stored_digest, expected_digest
            ):
                raise ConfigError(
                    "target_tampered", "Prepared configuration target digest mismatch"
                )
        elif record.get("deployment") is not None or "target_digest" in record:
            if not isinstance(stored_digest, str):
                raise ConfigError(
                    "target_tampered", "Prepared configuration target digest is missing"
                )
            if not hmac.compare_digest(actual_digest, stored_digest):
                raise ConfigError("target_tampered", "Prepared configuration target was modified")
        return validate(target)

    def _name(self, operation):
        return f"qqsync/operations/{identifier(operation)}.json"

    def read(self, operation):
        record = self.state.read(self._name(operation))
        if record is None:
            raise ConfigError("operation_missing", "No prepared configuration operation")
        return record

    def save(self, record):
        self.state.write(self._name(record["id"]), record)

    def _marker(self, record, *, allow_start):
        self.state.write(
            "maintenance.json",
            {
                "protocol": 2,
                "token": record["id"],
                "operation": record["id"],
                "allow_start": allow_start,
            },
        )

    def service(self):
        return ConfigService(
            self.layout.database,
            config_dir=self.layout.config_dir,
            data_dir=self.root / "data",
            skills_root=self.layout.skills_dir,
        )

    @contextmanager
    def owned(self, operation):
        try:
            with maintenance_owner(identifier(operation)), configuration_write(self.root / "data"):
                record = self.read(operation)
                if not record.get("deployment") and record["application"] != str(
                    self.layout.application
                ):
                    raise ConfigError(
                        "deployment_changed", "The application release changed; retry recovery"
                    )
                yield record
        finally:
            restore_runtime_tree(self.root)

    def prepare(self, operation, expected, target, *, publish, prefer=None, retain_draft=True):
        identifier(operation)
        expected = _strip_capture(expected)
        try:
            with maintenance_owner(operation), configuration_write(self.root / "data"):
                existing = self.state.read(self._name(operation))
                if existing is not None:
                    if (
                        existing["target"] != target
                        or _strip_capture(existing["before"]) != expected
                    ):
                        raise ConfigError(
                            "operation_conflict", "Prepared operation has different input"
                        )
                    if existing["phase"] in ("prepared", "staged"):
                        marker = self.state.read("maintenance.json")
                        if (
                            marker is None
                            and _strip_capture(
                                capture.read(self.layout, "published" if publish else "draft")
                            )
                            != expected
                        ):
                            raise ConfigError(
                                "revision_conflict",
                                "Configuration changed before maintenance ownership",
                            )
                        self._marker(existing, allow_start=True)
                    return self.summary(existing)
                current = _strip_capture(
                    capture.read(self.layout, "published" if publish else "draft")
                )
                if current != expected:
                    raise ConfigError(
                        "revision_conflict", "Configuration changed after preview; retry"
                    )
                if current["pending"]:
                    raise ConfigError(
                        "operation_conflict", "Finish the pending configuration apply"
                    )
                target = validate(target)
                draft = target["document"]
                if publish and retain_draft:
                    conflicts = []
                    draft = reconcile(
                        current["published"],
                        target["document"],
                        current["draft"],
                        path="document",
                        prefer="workspace" if prefer == "source" else "source",
                        conflicts=conflicts,
                    )
                    if conflicts and prefer is None:
                        raise ConfigError(
                            "draft_conflict",
                            "Deployment conflicts with unpublished edits",
                            details={"conflicts": conflicts},
                        )
                    draft = validate({**target, "document": draft})["document"]
                record = {
                    "id": operation,
                    "phase": "prepared",
                    "before": current,
                    "target": target,
                    "target_digest": digest(target),
                    "draft": draft,
                    "publish": publish,
                    "retain_draft": retain_draft,
                    "application": str(self.layout.application),
                }
                self._marker(record, allow_start=True)
                self.save(record)
                return self.summary(record)
        finally:
            restore_runtime_tree(self.root)

    @staticmethod
    def summary(record):
        return {key: record[key] for key in ("id", "phase", "publish", "revision") if key in record}

    def install(self, operation, *, hot=False, environment=None, target_digest=None):
        with self.owned(operation) as record:
            if record["phase"] in ("installed", "confirmed"):
                if record["phase"] == "installed":
                    self._marker(record, allow_start=True)
                return self.summary(record)
            if record["phase"] not in ("prepared", "staged", "writing"):
                raise ConfigError("operation_conflict", "Operation is being recovered")
            target = self._verify_target(record, expected_digest=target_digest)
            before = record["before"]
            before_snapshot = strip_retired(before["snapshot"])
            target_files = strip_retired_files(target["files"])
            if hot and any(
                not same(before_snapshot[key], target[key])
                for key in ("files", "scopes", "text_modes")
            ):
                raise ConfigError("operation_conflict", "This configuration requires a restart")
            with ExitStack() as leases:
                stopped = None
                if not hot:
                    stopped = leases.enter_context(stopped_service(self.root, "bot"))
                    leases.enter_context(stopped_service(self.root, "web"))
                record["phase"] = "writing"
                self.save(record)
                self._marker(record, allow_start=hot)
                self.layout.install(before_snapshot["files"], target_files)
                service = self.service()
                current = service.read()
                if not any(
                    _same_document(
                        current["document"], expected, config_dir=self.layout.config_dir
                    )
                    for expected in (before["draft"], record["draft"])
                ):
                    raise ConfigError(
                        "revision_conflict", "An independent draft edit prevents retry"
                    )
                if "revision" not in record:
                    prepared = service.prepare_deployment(
                        target["document"], current["revision"], draft=record["draft"]
                    )
                    record["revision"] = prepared["revision"]
                    self.save(record)
                with service.store.connect(write=True) as connection:
                    write_settings(connection, target)
                if record["publish"]:
                    if hot:
                        task = service.apply_deployment(record["revision"], "qqsync-" + operation)
                        record["task"] = task["id"]
                    else:
                        service.publish_offline(
                            record["revision"],
                            "qqsync-" + operation,
                            stopped,
                            environment=environment,
                            include_candidate_skills=bool(record.get("deployment")),
                        )
                record["phase"] = "installed"
                self.save(record)
                self._marker(record, allow_start=True)
            return self.summary(record)

    def _assert_verified(self, record):
        actual = capture.read(self.layout, "published" if record["publish"] else "draft")
        actual_snap = strip_retired(actual["snapshot"])
        target_snap = strip_retired(record["target"])
        document_matches = _same_document(
            actual_snap["document"],
            target_snap["document"],
            config_dir=self.layout.config_dir,
        )
        draft_matches = _same_document(
            actual["draft"],
            record["draft"],
            config_dir=self.layout.config_dir,
        )
        scopes_match = same(actual_snap["scopes"], target_snap["scopes"])
        text_modes_match = same(actual_snap["text_modes"], target_snap["text_modes"])
        files_match = same(actual_snap["files"], target_snap["files"])
        if not (
            document_matches
            and draft_matches
            and scopes_match
            and text_modes_match
            and files_match
        ):
            changed = []
            if not document_matches:
                changed.append("document")
            if not scopes_match:
                changed.append("scopes")
            if not text_modes_match:
                changed.append("text_modes")
            changed += [
                name
                for name in actual_snap["files"].keys() | target_snap["files"].keys()
                if not same(actual_snap["files"].get(name), target_snap["files"].get(name))
            ]
            if not draft_matches:
                changed.append("draft")
            raise ConfigError(
                "revision_conflict",
                "Installed configuration changed",
                details={"fields": sorted(changed)},
            )

    def verify(self, operation, *, running=False, timeout=150):
        with self.owned(operation) as record:
            if record["phase"] == "confirmed":
                return self.summary(record)
            if record["phase"] != "installed":
                raise ConfigError("operation_conflict", "Configuration has not been installed")
            if not (record["publish"] and running):
                self._assert_verified(record)
                return self.summary(record)
            publish = record["publish"]
            revision = record.get("revision")
            task = record.get("task")
        from quickquip.llm.config_wait import wait_loaded

        wait_loaded(
            self.service(),
            revision,
            operation=task,
            timeout=timeout,
        )
        with self.owned(operation) as latest:
            if latest["phase"] not in ("installed", "confirmed"):
                raise ConfigError("operation_conflict", "Configuration has been superseded")
            if (
                latest["publish"] != publish
                or latest.get("revision") != revision
                or latest.get("task") != task
            ):
                raise ConfigError("operation_conflict", "Configuration has been superseded")
            self._assert_verified(latest)
            return self.summary(latest)

    def confirm(self, operation):
        with self.owned(operation) as record:
            if record["phase"] not in ("installed", "confirmed"):
                raise ConfigError("operation_conflict", "Configuration has not been verified")
            record["phase"] = "confirmed"
            scrub_record_secrets(record)
            self.save(record)
            self.state.clear_maintenance(operation)
            return self.summary(record)

    def restore(self, operation, *, environment=None):
        with self.owned(operation) as record:
            if record["phase"] in ("restored", "recovered"):
                if record["phase"] == "restored":
                    self._marker(record, allow_start=True)
                return self.summary(record)
            if record["phase"] == "confirmed":
                raise ConfigError(
                    "operation_conflict", "Confirmed configuration cannot be rolled back"
                )
            if record["phase"] in ("prepared", "staged"):
                record["phase"] = "restored"
                self.save(record)
                return self.summary(record)
            with stopped_service(self.root, "bot") as stopped, stopped_service(self.root, "web"):
                record["phase"] = "recovering"
                self.save(record)
                self._marker(record, allow_start=False)
                before = record["before"]
                self.layout.install(
                    strip_retired_files(record["target"]["files"]),
                    strip_retired_files(before["snapshot"]["files"]),
                )
                service = self.service()
                current = service.read()
                if not any(
                    _same_document(
                        current["document"],
                        expected,
                        config_dir=self.layout.config_dir,
                    )
                    for expected in (before["draft"], record["draft"])
                ):
                    raise ConfigError("revision_conflict", "Independent draft prevents recovery")
                with service.execution.connect(write=True) as connection:
                    # Fence only this deployment's interrupted hot application.
                    connection.execute(
                        "UPDATE config_operations SET status='cancelled',stage='cancelled' "
                        "WHERE request_id=? AND status IN ('queued','running')",
                        ("qqsync-" + operation,),
                    )
                if "recovery_revision" not in record:
                    restored = service.prepare_deployment(
                        before["published"],
                        current["revision"],
                        draft=before["draft"],
                        note="qqsync recovery",
                        allow_legacy_published=True,
                    )
                    record["recovery_revision"] = restored["revision"]
                    self.save(record)
                with service.store.connect(write=True) as connection:
                    write_settings(connection, before["snapshot"])
                if record["publish"]:
                    service.publish_offline(
                        record["recovery_revision"],
                        "qqsync-recovery-" + operation,
                        stopped,
                        environment=environment,
                        allow_legacy_published=True,
                    )
                record["phase"] = "restored"
                self.save(record)
                self._marker(record, allow_start=True)
            return self.summary(record)

    def _finalize_recovered(self, operation, record):
        actual = capture.read(self.layout, "published" if record["publish"] else "draft")
        actual_snap = strip_retired(actual["snapshot"])
        before = record["before"]
        before_snap = strip_retired(before["snapshot"])
        if (
            not _same_document(
                actual["published"],
                before["published"],
                config_dir=self.layout.config_dir,
            )
            or not _same_document(
                actual["draft"],
                before["draft"],
                config_dir=self.layout.config_dir,
            )
            or any(
                not same(actual_snap[key], before_snap[key])
                for key in ("scopes", "text_modes", "files")
            )
        ):
            raise ConfigError(
                "revision_conflict", "Configuration recovery differs from original"
            )
        record["phase"] = "recovered"
        scrub_record_secrets(record)
        self.save(record)
        self.state.clear_maintenance(operation)
        return self.summary(record)

    def recovered(self, operation, *, running=False):
        with self.owned(operation) as record:
            if record["phase"] == "recovered":
                self.state.clear_maintenance(operation)
                return self.summary(record)
            if record["phase"] != "restored":
                raise ConfigError("operation_conflict", "Configuration has not been restored")
            if not (running and record["publish"] and "recovery_revision" in record):
                return self._finalize_recovered(operation, record)
            publish = record["publish"]
            recovery_revision = record["recovery_revision"]
        from quickquip.llm.config_wait import wait_loaded

        wait_loaded(self.service(), recovery_revision)
        with self.owned(operation) as latest:
            if latest["phase"] not in ("restored", "recovered"):
                raise ConfigError("operation_conflict", "Recovery was superseded")
            if (
                latest["publish"] != publish
                or latest.get("recovery_revision") != recovery_revision
            ):
                raise ConfigError("operation_conflict", "Recovery was superseded")
            return self._finalize_recovered(operation, latest)
