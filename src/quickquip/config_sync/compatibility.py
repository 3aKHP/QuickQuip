"""Carry completed baselines and interrupted transactions forward from config-v1."""

from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

from quickquip.config_sync.bundle import in_scope as legacy_scope
from quickquip.config_sync.native import Native
from quickquip.config_sync.state import State
from quickquip.configuration import snapshot
from quickquip.configuration.activity import stopped_service
from quickquip.configuration.errors import ConfigError


def baseline(state, identity, receiving):
    if not identity:
        return None
    legacy = state.baseline(identity["id"])
    if legacy is None:
        return None
    result = snapshot.strip_retired(deepcopy(receiving))
    result["document"] = legacy["document"]
    result["files"] = {
        name: value for name, value in result["files"].items() if not legacy_scope(name)
    }
    result["files"].update(snapshot.strip_retired_files(legacy["assets"]))
    return snapshot.strip_retired(result)


def pending(state):
    folder = state.directory / "clients"
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.json")):
        record = state.read("clients/" + path.name)
        if record.get("phase") not in ("confirmed", "recovered", "rejected"):
            return record
    return None


def resume(root, record):
    from quickquip.config_sync.client import Synchronizer
    from quickquip.config_sync.endpoint import Endpoint
    from quickquip.config_sync.transport import SSHRemote

    state = State(Path(root).resolve() / "data", private=Path(root).resolve() / ".config-sync")
    with state.client_lock(timeout=1):
        destination = record["destination"]
        remote = SSHRemote(destination["host"], destination["root"])
        sync = Synchronizer(Endpoint(root), remote)
        controller = Native(root)
        original = record.get("native_services")
        if original is None:
            original = controller.inspect()
            record["native_services"] = original
            sync.local.state.write(f"clients/{record['id']}.json", record)
        try:
            controller.pause(original)
            with ExitStack() as leases:
                for role in ("bot", "web"):
                    leases.enter_context(stopped_service(root, role))
                try:
                    result = sync.resume(record["id"])
                except ConfigError as error:
                    if error.code not in (
                        "deployment_not_started",
                        "sync_recovered",
                        "recovery_required",
                    ):
                        raise
                    result = sync.recover(record["id"], services_stopped=True)
        finally:
            controller.restore(original)
            controller.verify(original)
        return {
            "phase": result["phase"],
            "message": "Previous configuration transaction completed",
        }
