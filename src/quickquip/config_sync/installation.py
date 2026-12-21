"""Recoverable receiver-side installation of logical configuration snapshots."""

from copy import deepcopy
from contextlib import contextmanager, ExitStack

from quickquip.common.config_writes import configuration_write, maintenance_owner
from quickquip.config_sync import capture
from quickquip.config_sync.layout import Layout
from quickquip.config_sync.state import State, identifier
from quickquip.configuration.activity import stopped_service
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.images import write_settings
from quickquip.configuration.merge import reconcile, same
from quickquip.configuration.snapshot import validate
from quickquip.llm.config_document import restore_runtime_defaults, validate_document
from quickquip.llm.config_service import ConfigService


def _same_document(left, right, *, config_dir=None) -> bool:
    """Compare stored and captured LLM documents across additive schema defaults."""
    if same(left, right):
        return True
    try:
        left_doc = deepcopy(left)
        right_doc = deepcopy(right)
        restore_runtime_defaults(left_doc)
        restore_runtime_defaults(right_doc)
        return same(
            validate_document(left_doc, config_dir=config_dir),
            validate_document(right_doc, config_dir=config_dir),
        )
    except ConfigError:
        return False


class Installation:
    def __init__(self, root, *, release=None):
        self.layout = Layout(root, release=release)
        self.root = self.layout.root
        self.state = State(self.root / "data")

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
            self.layout.database, config_dir=self.layout.config_dir, data_dir=self.root / "data"
        )

    @contextmanager
    def owned(self, operation):
        with maintenance_owner(identifier(operation)), configuration_write(self.root / "data"):
            record = self.read(operation)
            if not record.get("deployment") and record["application"] != str(
                self.layout.application
            ):
                raise ConfigError(
                    "deployment_changed", "The application release changed; retry recovery"
                )
            yield record

    def prepare(self, operation, expected, target, *, publish, prefer=None, retain_draft=True):
        identifier(operation)
        with maintenance_owner(operation), configuration_write(self.root / "data"):
            existing = self.state.read(self._name(operation))
            if existing is not None:
                if existing["target"] != target or existing["before"] != expected:
                    raise ConfigError(
                        "operation_conflict", "Prepared operation has different input"
                    )
                if existing["phase"] in ("prepared", "staged"):
                    marker = self.state.read("maintenance.json")
                    if (
                        marker is None
                        and capture.read(self.layout, "published" if publish else "draft")
                        != expected
                    ):
                        raise ConfigError(
                            "revision_conflict",
                            "Configuration changed before maintenance ownership",
                        )
                    self._marker(existing, allow_start=True)
                return self.summary(existing)
            current = capture.read(self.layout, "published" if publish else "draft")
            if current != expected:
                raise ConfigError("revision_conflict", "Configuration changed after preview; retry")
            if current["pending"]:
                raise ConfigError("operation_conflict", "Finish the pending configuration apply")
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
                validate({**target, "document": draft})
            record = {
                "id": operation,
                "phase": "prepared",
                "before": current,
                "target": target,
                "draft": draft,
                "publish": publish,
                "retain_draft": retain_draft,
                "application": str(self.layout.application),
            }
            self._marker(record, allow_start=True)
            self.save(record)
            return self.summary(record)

    @staticmethod
    def summary(record):
        return {key: record[key] for key in ("id", "phase", "publish", "revision") if key in record}

    def install(self, operation, *, hot=False, environment=None):
        with self.owned(operation) as record:
            if record["phase"] in ("installed", "confirmed"):
                if record["phase"] == "installed":
                    self._marker(record, allow_start=True)
                return self.summary(record)
            if record["phase"] not in ("prepared", "staged", "writing"):
                raise ConfigError("operation_conflict", "Operation is being recovered")
            before, target = record["before"], record["target"]
            if hot and any(
                not same(before["snapshot"][key], target[key])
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
                self.layout.install(before["snapshot"]["files"], target["files"])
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
                        )
                record["phase"] = "installed"
                self.save(record)
                self._marker(record, allow_start=True)
            return self.summary(record)

    def verify(self, operation, *, running=False, timeout=150):
        with self.owned(operation) as record:
            if record["phase"] not in ("installed", "confirmed"):
                raise ConfigError("operation_conflict", "Configuration has not been installed")
            if record["publish"] and running:
                from quickquip.llm.config_wait import wait_loaded

                wait_loaded(
                    self.service(),
                    record["revision"],
                    operation=record.get("task"),
                    timeout=timeout,
                )
            actual = capture.read(self.layout, "published" if record["publish"] else "draft")
            if not same(actual["snapshot"], record["target"]) or actual["draft"] != record["draft"]:
                changed = [
                    key
                    for key in ("document", "scopes", "text_modes")
                    if not same(actual["snapshot"][key], record["target"][key])
                ]
                changed += [
                    name
                    for name in actual["snapshot"]["files"].keys()
                    | record["target"]["files"].keys()
                    if actual["snapshot"]["files"].get(name) != record["target"]["files"].get(name)
                ]
                if actual["draft"] != record["draft"]:
                    changed.append("draft")
                raise ConfigError(
                    "revision_conflict",
                    "Installed configuration changed",
                    details={"fields": sorted(changed)},
                )
            return self.summary(record)

    def confirm(self, operation):
        with self.owned(operation) as record:
            if record["phase"] not in ("installed", "confirmed"):
                raise ConfigError("operation_conflict", "Configuration has not been verified")
            record["phase"] = "confirmed"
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
                self.layout.install(record["target"]["files"], before["snapshot"]["files"])
                service = self.service()
                current = service.read()
                if not any(
                    _same_document(
                        current["document"], expected, config_dir=self.layout.config_dir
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
                    )
                record["phase"] = "restored"
                self.save(record)
                self._marker(record, allow_start=True)
            return self.summary(record)

    def recovered(self, operation, *, running=False):
        with self.owned(operation) as record:
            if record["phase"] not in ("restored", "recovered"):
                raise ConfigError("operation_conflict", "Configuration has not been restored")
            if running and record["publish"] and "recovery_revision" in record:
                from quickquip.llm.config_wait import wait_loaded

                wait_loaded(self.service(), record["recovery_revision"])
            actual = capture.read(self.layout, "published" if record["publish"] else "draft")
            actual_snap = actual["snapshot"]
            before_snap = record["before"]["snapshot"]
            if not _same_document(
                actual_snap["document"],
                before_snap["document"],
                config_dir=self.layout.config_dir,
            ) or any(
                not same(actual_snap[key], before_snap[key])
                for key in ("scopes", "text_modes", "files")
            ):
                raise ConfigError(
                    "revision_conflict", "Configuration recovery differs from original"
                )
            record["phase"] = "recovered"
            self.save(record)
            self.state.clear_maintenance(operation)
            return self.summary(record)
