"""Host-side Compose lifecycle and container execution for configuration operations."""

import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import time

from quickquip.config_sync.discovery import describe, candidate
from quickquip.configuration.errors import ConfigError

_CONTROL_CHARS = ("\x00", "\r", "\n")
_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}$")


def _validate_mount_target(target) -> str:
    if not isinstance(target, str) or not target.strip():
        raise ConfigError("invalid_compose", "PYTHONPATH bind mount target must be non-empty")
    if any(ch in target for ch in _CONTROL_CHARS) or ":" in target:
        raise ConfigError("invalid_compose", "PYTHONPATH bind mount target contains invalid chars")
    norm = PurePosixPath(posixpath.normpath(target))
    if not norm.is_absolute() or str(norm) == "/":
        raise ConfigError("invalid_compose", "PYTHONPATH bind mount target must be absolute")
    return str(norm)


def _validate_pythonpath_entries(raw_pythonpath) -> list[str]:
    if raw_pythonpath is None:
        return []
    if not isinstance(raw_pythonpath, str):
        raise ConfigError("invalid_compose", "helper_pythonpath must be a string")
    if any(ch in raw_pythonpath for ch in _CONTROL_CHARS):
        raise ConfigError("invalid_compose", "helper_pythonpath contains control chars")
    entries: list[str] = []
    for part in raw_pythonpath.split(":"):
        stripped = part.strip()
        if not stripped:
            continue
        norm = PurePosixPath(posixpath.normpath(stripped))
        if not norm.is_absolute() or str(norm) == "/":
            raise ConfigError("invalid_compose", "helper_pythonpath entries must be absolute paths")
        entries.append(str(norm))
    return entries


class Compose:
    def __init__(self, root, *, release=None, description=None, runner=None):
        self.remote = runner is not None
        self.runner = runner or self._run
        info = description or describe(root, release)
        self.description = info
        path = PurePosixPath if self.remote else Path
        self.root, self.application = path(info["root"]), path(info["application"])
        self.file = path(info["compose"]) if info["compose"] else None
        self.overrides = info["overrides"]
        self.helper_image = None
        self.helper_pythonpath = None
        self.helper_mounts = []
        self.target_project = None

    def _validate_helper_mounts(self, raw_mounts, pythonpath_entries):
        if not isinstance(raw_mounts, list):
            raise ConfigError("invalid_compose", "Recorded helper_mounts must be a list")
        validated_mounts = []
        for mount in raw_mounts:
            if not isinstance(mount, dict) or set(mount) != {"source", "target"}:
                raise ConfigError(
                    "invalid_compose", "Recorded helper_mount must contain source and target"
                )
            src = mount.get("source")
            if (
                not isinstance(src, str)
                or not src
                or any(ch in src for ch in _CONTROL_CHARS)
                or (self.remote and ":" in src)
                or (not self.remote and os.name == "posix" and ":" in src)
            ):
                raise ConfigError("invalid_compose", "Recorded helper_mount source is invalid")
            validated_src = self._validate_helper_mount(src)
            validated_tgt = _validate_mount_target(mount.get("target"))
            if not pythonpath_entries or not any(
                p == validated_tgt or p.startswith(validated_tgt.rstrip("/") + "/")
                for p in pythonpath_entries
            ):
                raise ConfigError(
                    "invalid_compose",
                    "Recorded helper_mount target is not associated with helper_pythonpath",
                )
            validated_mounts.append({"source": validated_src, "target": validated_tgt})
        return validated_mounts

    def bind(self, original, target_project=None):
        if not isinstance(original, dict):
            raise ConfigError("invalid_compose", "Recorded helper metadata must be an object")
        image = original.get("helper_image")
        if image is not None:
            if (
                not isinstance(image, str)
                or not _SAFE_IMAGE_RE.fullmatch(image)
                or any(ch in image for ch in _CONTROL_CHARS)
            ):
                raise ConfigError("invalid_compose", "Recorded helper_image is invalid")
        pythonpath = original.get("helper_pythonpath")
        pythonpath_entries = _validate_pythonpath_entries(pythonpath)
        validated_mounts = self._validate_helper_mounts(
            original.get("helper_mounts", []), pythonpath_entries
        )
        if target_project is not None:
            if not isinstance(target_project, str) or not _SAFE_PROJECT_RE.fullmatch(
                target_project
            ):
                raise ConfigError("invalid_compose", "Recorded target_project is invalid")
        self.helper_image = image
        self.helper_pythonpath = pythonpath
        self.helper_mounts = validated_mounts
        self.target_project = target_project

    def _verify_remote_mount_realpaths(self, mounts):
        if not self.remote or not mounts:
            return
        sources = [m["source"] for m in mounts]
        probe = (
            "import json, os, sys; "
            "app = os.path.realpath(sys.argv[1]); "
            "root = os.path.realpath(sys.argv[2]); "
            "out = [os.path.realpath(p) for p in sys.argv[3:]]; "
            "print(json.dumps({'app': app, 'root': root, 'sources': out}))"
        )
        raw = self.runner(
            ["python3", "-c", probe, str(self.application), str(self.root), *sources],
            {},
            str(self.root),
            None,
        )
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                "invalid_compose", "Remote realpath verification returned invalid JSON"
            ) from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("app"), str)
            or not data["app"]
            or not isinstance(data.get("root"), str)
            or not data["root"]
            or not isinstance(data.get("sources"), list)
            or len(data["sources"]) != len(sources)
            or not all(isinstance(item, str) and item for item in data["sources"])
        ):
            raise ConfigError(
                "invalid_compose", "Remote realpath verification payload is malformed"
            )
        app_real = PurePosixPath(posixpath.normpath(data["app"]))
        root_real = PurePosixPath(posixpath.normpath(data["root"]))
        for resolved in data["sources"]:
            src_real = PurePosixPath(posixpath.normpath(resolved))
            if not src_real.is_absolute() or not src_real.is_relative_to(app_real):
                raise ConfigError(
                    "invalid_compose",
                    "Remote PYTHONPATH bind mount resolves outside application directory",
                )
            if src_real == root_real:
                raise ConfigError(
                    "invalid_compose",
                    "Remote PYTHONPATH bind mount resolves to deployment root",
                )
            if src_real.is_relative_to(app_real / "data") or src_real.is_relative_to(
                root_real / "data"
            ):
                raise ConfigError(
                    "invalid_compose",
                    "Remote PYTHONPATH bind mount resolves into data directory",
                )

    def _validate_helper_mount(self, source):
        if self.remote:
            app_norm = PurePosixPath(posixpath.normpath(str(self.application)))
            src_norm = PurePosixPath(posixpath.normpath(str(source)))
            root_norm = PurePosixPath(posixpath.normpath(str(self.root)))
            if not src_norm.is_absolute() or not src_norm.is_relative_to(app_norm):
                raise ConfigError(
                    "invalid_compose", "PYTHONPATH bind mount must reside inside application"
                )
            if src_norm == root_norm:
                raise ConfigError(
                    "invalid_compose", "PYTHONPATH bind mount must not mount deployment root"
                )
            if src_norm.is_relative_to(app_norm / "data") or src_norm.is_relative_to(
                root_norm / "data"
            ):
                raise ConfigError(
                    "invalid_compose", "PYTHONPATH bind mount must not reference data directory"
                )
            return str(src_norm)
        app_resolved = Path(self.application).resolve()
        src_resolved = Path(source).resolve()
        root_resolved = Path(self.root).resolve()
        if not src_resolved.is_relative_to(app_resolved):
            raise ConfigError(
                "invalid_compose", "PYTHONPATH bind mount must reside inside application"
            )
        if src_resolved == root_resolved:
            raise ConfigError(
                "invalid_compose", "PYTHONPATH bind mount must not mount deployment root"
            )
        if src_resolved.is_relative_to(app_resolved / "data") or src_resolved.is_relative_to(
            root_resolved / "data"
        ):
            raise ConfigError(
                "invalid_compose", "PYTHONPATH bind mount must not reference data directory"
            )
        return str(src_resolved)

    def image(self, definition=None):
        if self.helper_image is None:
            definition = definition or json.loads(self.run(["config", "--format", "json"]))
            service = definition["services"]["web-admin"]
            image = service["image"]
            self.helper_pythonpath = service.get("environment", {}).get("PYTHONPATH")
            paths = (self.helper_pythonpath or "").split(":")
            mounts = []
            for volume in service.get("volumes", []):
                if volume["type"] != "bind":
                    continue
                if not any(
                    path == volume["target"] or path.startswith(volume["target"].rstrip("/") + "/")
                    for path in paths
                ):
                    continue
                validated_source = self._validate_helper_mount(volume["source"])
                mounts.append({"source": validated_source, "target": volume["target"]})
            self.helper_mounts = mounts
            self.helper_image = self.runner(
                ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
                {},
                str(self.root),
                None,
            ).strip()
        return self.helper_image

    def run(self, arguments, *, payload=None):
        self.refresh()
        environment = {
            "QUICKQUIP_ROOT": str(self.root),
            "QUICKQUIP_ENV_FILE": str(self.root / ".env"),
        }
        if self.application != self.root:
            environment["QUICKQUIP_RELEASE"] = self.application.name
        command = ["docker", "compose", "--env-file", str(self.root / ".env"), "-f", str(self.file)]
        for override in self.overrides:
            command.extend(["-f", override])
        return self.runner([*command, *arguments], environment, str(self.file.parent), payload)

    def refresh(self):
        release = self.application.name if self.application != self.root else None
        if self.remote:
            script = Path(__file__).with_name("discovery.py").read_text(encoding="utf-8")
            command = ["python3", "-c", script, str(self.root)] + ([release] if release else [])
            description = json.loads(self.runner(command, {}, str(self.root), None))
            path = PurePosixPath
        else:
            description, path = describe(self.root, release), Path
        if description.get("compose") is None:
            raise ConfigError("compose_missing", "No installed Compose file exists")
        self.description = description
        self.file, self.overrides = path(description["compose"]), description["overrides"]

    @staticmethod
    def _run(command, environment, cwd, payload):
        result = subprocess.run(
            command,
            cwd=cwd,
            env={**os.environ, **environment},
            input=None if payload is None else json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=240,
        )
        if result.returncode:
            # Compose output may contain expanded credentials; keep it out of CLI errors.
            raise ConfigError("compose_failed", "Compose operation failed; inspect service logs")
        return result.stdout

    def inspect(self):
        definition = json.loads(self.run(["config", "--format", "json"]))
        raw = self.run(["ps", "--all", "--format", "json"]).strip()
        rows = (
            json.loads(raw)
            if raw.startswith("[")
            else [json.loads(line) for line in raw.splitlines() if line]
        )
        services = {name: {"running": False, "id": None} for name in definition["services"]}
        for row in rows:
            if row.get("Service") in services:
                services[row["Service"]] = {
                    "running": row.get("State") == "running",
                    "id": row["ID"],
                }
        return {
            "bot": services.get("quickquip", {"running": False}),
            "web": services.get("web-admin", {"running": False}),
            "services": services,
            "project": definition["name"],
            "helper_image": self.image(definition),
            "helper_pythonpath": self.helper_pythonpath,
            "helper_mounts": self.helper_mounts,
        }

    def pause(self, original):
        ids = []
        for project in {original["project"], self.target_project or original["project"]}:
            raw = self.runner(
                [
                    "docker",
                    "ps",
                    "--all",
                    "--filter",
                    "label=com.docker.compose.project=" + project,
                    "--filter",
                    "label=com.docker.compose.oneoff=False",
                    "--format",
                    "{{json .}}",
                ],
                {},
                str(self.root),
                None,
            )
            for line in raw.splitlines():
                row = json.loads(line)
                labels = dict(
                    item.split("=", 1) for item in row["Labels"].split(",") if "=" in item
                )
                service = labels.get("com.docker.compose.service")
                state = row.get("State")
                if service in original["services"] and state in ("running", "restarting", "paused"):
                    if state == "running" and not original["services"][service]["running"]:
                        raise ConfigError("service_state_changed", "A stopped service was started")
                    ids.append(row["ID"])
        if ids:
            self.runner(["docker", "stop", "--time", "45", *ids], {}, str(self.root), None)

    def restore(self, original):
        names = [name for name, value in original["services"].items() if value["running"]]
        if not names:
            return
        if "env-agent" in names:
            self.run(["up", "-d", "--no-deps", "env-agent"])
            self._wait_env_agent_ready()
            others = [name for name in names if name != "env-agent"]
            if others:
                self.run(["up", "-d", "--no-deps", *others])
        else:
            self.run(["up", "-d", "--no-deps", *names])

    def _wait_env_agent_ready(self, *, timeout=60):
        probe = """import os, socket
path = os.getenv('QUICKQUIP_ENV_SOCKET', '/run/quickquip-environment/control.sock')
sock = socket.socket(socket.AF_UNIX)
sock.settimeout(1)
try:
    sock.connect(path)
    print('ready')
except OSError:
    print('waiting')
finally:
    sock.close()
"""
        deadline = time.monotonic() + timeout
        while True:
            try:
                raw = self.run(["ps", "--format", "json", "env-agent"]).strip()
                rows = (
                    json.loads(raw)
                    if raw.startswith("[")
                    else [json.loads(line) for line in raw.splitlines() if line]
                )
                row = rows[0] if rows else None
                if row and row.get("State") == "running":
                    health = (row.get("Health") or "").strip().lower()
                    if health == "healthy":
                        return
                    if health == "unhealthy":
                        raise ConfigError(
                            "service_start_failed", "Environment agent failed healthcheck"
                        )
                    if not health:
                        if (
                            self.run(["exec", "-T", "env-agent", "python", "-c", probe]).strip()
                            == "ready"
                        ):
                            return
            except ConfigError as error:
                if error.code not in ("compose_failed", "remote_command_failed"):
                    raise
            except ValueError:
                pass
            if time.monotonic() >= deadline:
                raise ConfigError(
                    "service_start_failed", "Environment agent did not become ready"
                )
            time.sleep(0.2)

    def verify(self, original, *, timeout=45):
        deadline = time.monotonic() + timeout
        while True:
            current = self.inspect()["services"]
            if all(
                current.get(name, {}).get("running", False) == value["running"]
                for name, value in original["services"].items()
            ) and (not original["web"]["running"] or self.web_ready()):
                return
            if time.monotonic() >= deadline:
                raise ConfigError("service_start_failed", "Compose consumer states differ")
            time.sleep(0.2)

    def web_ready(self):
        program = """import http.client, os, socket, urllib.request, urllib.error
def _probe_host():
    try:
        from quickquip.app.web.settings import get_web_admin_allowed_hosts
        allowed = list(get_web_admin_allowed_hosts())
    except Exception:
        return 'localhost'
    if not allowed or 'localhost' in allowed or '*' in allowed:
        return 'localhost'
    first = allowed[0]
    if first.startswith('*.'):
        return 'probe.' + first[2:]
    return first
probe_host = _probe_host()
uds = os.getenv('WEB_ADMIN_UDS', '').strip()
if uds:
    class _UnixConn(http.client.HTTPConnection):
        def connect(self):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(uds)
            self.sock = sock
    try:
        conn = _UnixConn(probe_host, timeout=1)
        conn.request('GET', '/ops/api/auth/me', headers={'Host': probe_host})
        resp = conn.getresponse()
        resp.read()
        print('ready' if resp.status in (200, 401) else 'waiting')
        conn.close()
    except Exception:
        print('waiting')
else:
    host = '[::1]' if ':' in os.getenv('WEB_ADMIN_HOST', '') else '127.0.0.1'
    url = 'http://' + host + ':' + os.getenv('WEB_ADMIN_PORT', '5104') + '/ops/api/auth/me'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={'Host': probe_host})
    try:
        with opener.open(req, timeout=1) as response:
            print('ready' if response.status == 200 else 'waiting')
    except urllib.error.HTTPError as error:
        print('ready' if error.code == 401 else 'waiting')
    except Exception:
        print('waiting')
"""
        try:
            return self.run(["exec", "-T", "web-admin", "python", "-c", program]).strip() == "ready"
        except ConfigError as error:
            if error.code in ("compose_failed", "remote_command_failed"):
                return False
            raise

    def call(self, action, payload):
        # A private one-off helper sees the host's real files, even while Web is stopped.
        if self.application != self.root:
            payload = {**payload, "release": self.application.name}
        ownership = []
        if self.description["uid"] is not None:
            ownership = [
                "--user",
                "0:0",
                "-e",
                f"QUICKQUIP_SYNC_UID={self.description['uid']}",
                "-e",
                f"QUICKQUIP_SYNC_GID={self.description['gid']}",
            ]
        image = self.image()
        pythonpath_entries = _validate_pythonpath_entries(self.helper_pythonpath)
        validated_mounts = self._validate_helper_mounts(
            self.helper_mounts, pythonpath_entries
        )
        self._verify_remote_mount_realpaths(validated_mounts)
        sources = []
        if self.helper_pythonpath is not None:
            sources.extend(["-e", "PYTHONPATH=" + self.helper_pythonpath])
        for mount in validated_mounts:
            sources.extend(["-v", mount["source"] + ":" + mount["target"] + ":ro"])
        raw = self.runner(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "--entrypoint",
                "python",
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
                "-v",
                str(self.root) + ":/qqsync-host",
                *ownership,
                *sources,
                image,
                "-m",
                "quickquip.config_sync.worker",
                action,
                "--root",
                "/qqsync-host",
            ],
            {},
            str(self.root),
            payload,
        )
        try:
            result = json.loads(raw)
        except ValueError:
            raise ConfigError(
                "protocol_error", "Configuration helper returned invalid data"
            ) from None
        if "error" in result:
            error = result["error"]
            raise ConfigError(error["code"], error["message"], details=error.get("details"))
        return result

    def environment(self, snapshot):
        try:
            description = candidate(
                self.description, snapshot["files"], PurePosixPath if self.remote else Path
            )
            if not self.remote:
                from quickquip.config_sync.compose_environment import resolve

                result = resolve(description, snapshot["files"])
            else:
                script = (
                    Path(__file__).with_name("compose_environment.py").read_text(encoding="utf-8")
                )
                raw = self.runner(
                    ["python3", "-c", script],
                    {},
                    str(self.root),
                    {"description": description, "files": snapshot["files"]},
                )
                result = json.loads(raw)
            if "error" in result:
                raise ValueError("Candidate validation failed")
            self.target_project = result["project"]
            return result["environment"]
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            raise ConfigError("invalid_compose", "Candidate Compose validation failed") from None
