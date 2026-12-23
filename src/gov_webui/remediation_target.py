# SPDX-License-Identifier: Apache-2.0
"""Fixed target mechanics; model output cannot select deployment or probe paths.

Target profiles are operator-installed and digest pinned. This module never
builds an image, restores data, migrates a schema, settles Reserved work, or
repeats a recorded uncertain mutation. C1 owns authorization and stage acceptance.
"""

from __future__ import annotations

import fcntl
from datetime import datetime, timezone
import hashlib
import ipaddress
import itertools
import json
import os
import re
import stat
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.remediation_controllers import (
    ControllerRefusal,
    canonical,
    install,
    inspect_clean_commit,
    storage_admission,
)
from gov_webui.remediation_policy import strict_json, safe_projection

SCHEMA = "marginalia.remediation-target/v1"
HOUSEHOLD = [
    "marginalia",
    "marginalia-generation",
    "marginalia-providerd",
    "marginalia-backup",
    "marginalia-synthetic",
]
VERIFY = {
    "identity_matches",
    "ready",
    "reproducer_passed",
    "unrelated_project_passed",
    "history_preserved",
    "input_preserved",
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REVISION = re.compile(r"[0-9a-f]{40}\Z")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


def _closed(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ControllerRefusal("target profile has unknown or missing fields")


def _digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ControllerRefusal("target artifact digest invalid")
    return value


def _revision(value):
    if not isinstance(value, str) or not REVISION.fullmatch(value):
        raise ControllerRefusal("target source revision invalid")
    return value


def _id(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ControllerRefusal("target fixed identifier invalid")
    return value


def _path(value):
    if (
        not isinstance(value, str)
        or not Path(value).is_absolute()
        or ".." in Path(value).parts
        or "," in value
        or "\n" in value
    ):
        raise ControllerRefusal("target path must be absolute and normalized")
    return Path(value)


def _exact(path, digest=None, maximum=65536):
    """Capture single-link immutable operator bytes without following paths."""
    path = _path(str(path))
    parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size > maximum
                or before.st_mode & 0o022
                or before.st_uid not in {0, os.getuid()}
            ):
                raise ControllerRefusal("target installed file binding invalid")
            raw = bytearray()
            while len(raw) <= maximum:
                block = os.read(fd, min(65536, maximum + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
            after = os.fstat(fd)
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            fields = (
                "st_dev",
                "st_ino",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
                "st_mode",
                "st_nlink",
            )
            if (
                len(raw) > maximum
                or any(getattr(before, k) != getattr(after, k) for k in fields)
                or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino)
            ):
                raise ControllerRefusal("target installed file changed")
            raw = bytes(raw)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ControllerRefusal("target installed file capture refused") from exc
    finally:
        os.close(parent)
    if digest is not None and "sha256:" + hashlib.sha256(raw).hexdigest() != _digest(digest):
        raise ControllerRefusal("target installed file digest differs")
    return raw


# Read-only databases/native fetch only. No GenerationStore initialization,
# schema writes, candidate acceptance, provider execute or Reserved settlement.
QUIESCENCE = r"""
from pathlib import Path
from contextlib import closing
import sqlite3,json,base64,hashlib,re
from gov_webui.generation_store import GenerationStore
from gov_webui.generation_worker import WorkerConfig
from gov_webui.ag_provider_gateway import AgProviderGateway
cfg=WorkerConfig.from_environment()
gateway=AgProviderGateway(cfg.providerctl,cfg.providerctl_config,cfg.model_config)
active=[];closed=[]
for p in cfg.contexts_root.glob('*/marginalia/generation.sqlite'):
 with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)) as c:
  c.row_factory=sqlite3.Row
  for r in c.execute("SELECT * FROM logical_request WHERE status IN ('queued','dispatching','unknown','candidate','failed')").fetchall():
   ds=c.execute('SELECT * FROM dispatch WHERE logical_request_id=? ORDER BY ordinal',(r['id'],)).fetchall()
   if r['status']=='failed' and len(ds)>=1+len(json.loads(r['fallback_policy_json'])):continue
   if r['status']=='failed':
    settings=c.execute('SELECT dispatch_enabled FROM generation_settings WHERE project_id=?',(r['project_id'],)).fetchone()
    if settings is not None and not settings['dispatch_enabled']:continue
   if not ds or not ds[-1]['provider_execution_id']:
    active.append(r['id']);continue
   d=ds[-1];rid=d['provider_execution_id']
   proof=GenerationStore._execution_closure(object.__new__(GenerationStore),c,r['id']) if r['status']=='unknown' else None
   if proof is None and not (r['status']=='candidate' and r['purpose']=='synthetic' and r['candidate_id'] and d['candidate_id']==r['candidate_id']):
    active.append(r['id']);continue
   ack=gateway._ok_response(gateway._invoke('call',{'method':'fetch_inference','dispatch':rid},timeout=30))
   if r['status']=='candidate':
    if set(ack)=={'kind','dispatch','receipt'} and ack['kind']=='inference_custody_acknowledged' and ack['dispatch']==rid and isinstance(ack['receipt'],str) and re.fullmatch(r'sha256:[0-9a-f]{64}',ack['receipt']):
     closed.append(r['id']);continue
    active.append(r['id']);continue
   if ack.get('kind')!='inference' or ack.get('dispatch')!=rid:
    active.append(r['id']);continue
   raw=base64.b64decode(ack['event_stream'],validate=True)
   if ack['exact_event_stream']!=proof['provider_event_digest'] or not GenerationStore._valid_available_closure(rid,ack['exact_event_stream'],raw):
    active.append(r['id']);continue
   closed.append(r['id'])
print(json.dumps({'active_or_unproven':len(active),'closed_count':len(closed)}))
"""


INPUT_CUSTODY = r"""
from pathlib import Path
from contextlib import closing
import sqlite3,json,sys
from gov_webui.generation_worker import WorkerConfig
q=json.loads(sys.argv[1]);found=[]
for p in WorkerConfig.from_environment().contexts_root.glob('*/marginalia/generation.sqlite'):
 with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)) as c:
  for rid,raw in c.execute('SELECT id,request_json FROM logical_request WHERE project_id=? AND session_id=? AND client_request_id=?',(q['project_id'],q['session_id'],q['client_request_id'])):
   body=json.loads(raw);ms=body.get('messages',[])
   found.append({'request_id':rid,'input_preserved':bool(ms and ms[-1].get('role')=='user' and ms[-1].get('content')==q['input'])})
print(json.dumps({'matches':found}))
"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        raise ControllerRefusal("target HTTP redirect refused before a second request")


class TrustedTargetAdapter:
    @classmethod
    def from_profile(cls, path: Path, digest: str):
        try:
            raw = _exact(path, digest)
            data = strict_json(raw, 65536)
            cls._validate(data)
            return cls(path, digest, data)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise ControllerRefusal("fixed target profile refused") from exc

    @staticmethod
    def _validate(p):
        profile_fields = {
            "schema",
            "id",
            "kind",
            "services",
            "roles",
            "compose",
            "fixture_root",
            "state_root",
            "source_root",
            "predecessor",
            "companions",
            "endpoint",
            "verification",
            "budgets",
        }
        if isinstance(p, dict) and p.get("kind") == "household-compose":
            profile_fields.add("household")
        _closed(p, profile_fields)
        if p["schema"] != SCHEMA or p["kind"] not in {
            "isolated-docker",
            "household-compose",
        }:
            raise ControllerRefusal("unsupported fixed target kind")
        _id(p["id"])
        services = p["services"]
        if (
            not isinstance(services, list)
            or not 3 <= len(services) <= 5
            or any(not isinstance(s, str) for s in services)
            or len(set(services)) != len(services)
        ):
            raise ControllerRefusal("target services invalid")
        for s in services:
            _id(s)
        _closed(p["roles"], {"web", "generation", "provider"})
        if (
            any(s not in services for s in p["roles"].values())
            or len(set(p["roles"].values())) != 3
        ):
            raise ControllerRefusal("target service roles invalid")
        _closed(p["compose"], {"project_name", "cwd", "env_file", "files"})
        _id(p["compose"]["project_name"])
        _path(p["compose"]["cwd"])
        descriptors = (
            [p["compose"]["env_file"]] + p["compose"]["files"]
            if isinstance(p["compose"]["files"], list)
            else []
        )
        if not 2 <= len(descriptors) <= (6 if p["kind"] == "household-compose" else 4):
            raise ControllerRefusal("target compose descriptors invalid")
        for d in descriptors:
            _closed(d, {"path", "sha256"})
            _path(d["path"])
            _digest(d["sha256"])
        _path(p["state_root"])
        _path(p["source_root"])
        _closed(p["predecessor"], {"image", "source_revision", "verification_receipt"})
        _digest(p["predecessor"]["image"])
        _revision(p["predecessor"]["source_revision"])
        _closed(p["predecessor"]["verification_receipt"], {"path", "sha256"})
        _path(p["predecessor"]["verification_receipt"]["path"])
        _digest(p["predecessor"]["verification_receipt"]["sha256"])
        _closed(p["companions"], {"provider_source", "provider_binary_sha256"})
        _revision(p["companions"]["provider_source"])
        _digest(p["companions"]["provider_binary_sha256"])
        u = urllib.parse.urlsplit(p["endpoint"])
        try:
            ipaddress.ip_address(u.hostname)
            port = u.port
        except (ValueError, TypeError):
            raise ControllerRefusal("target endpoint must be literal local IP")
        if (
            u.scheme != "http"
            or u.username
            or u.password
            or u.path not in {"", "/"}
            or u.query
            or u.fragment
            or not port
        ):
            raise ControllerRefusal("target endpoint invalid")
        _closed(
            p["verification"],
            {"context_id", "model_alias", "primary", "unrelated", "prompt"},
        )
        _id(p["verification"]["context_id"])
        _id(p["verification"]["model_alias"])
        if not p["verification"]["context_id"].startswith("remediation:"):
            raise ControllerRefusal("verification must use a remediation-only synthetic context")
        for k in ("primary", "unrelated"):
            _closed(p["verification"][k], {"project_id", "session_id"})
            for v in p["verification"][k].values():
                _id(v)
        if (
            p["verification"]["primary"]["project_id"]
            == p["verification"]["unrelated"]["project_id"]
        ):
            raise ControllerRefusal("verification projects must be independent")
        if (
            not isinstance(p["verification"]["prompt"], str)
            or not 1 <= len(p["verification"]["prompt"].encode()) <= 1024
        ):
            raise ControllerRefusal("verification prompt bound invalid")
        _closed(
            p["budgets"],
            {
                "http_timeout_seconds",
                "ready_timeout_seconds",
                "poll_timeout_seconds",
                "max_new_requests",
                "expected_storage_bytes",
            },
        )
        for k, v in p["budgets"].items():
            if (
                type(v) is not int
                or not 1
                <= v
                <= (
                    {
                        "http_timeout_seconds": 30,
                        "ready_timeout_seconds": 180,
                        "poll_timeout_seconds": 300,
                        "max_new_requests": 2,
                        "expected_storage_bytes": 1073741824,
                    }[k]
                )
            ):
                raise ControllerRefusal("target runtime budget invalid")
        if p["budgets"]["max_new_requests"] != 2:
            raise ControllerRefusal("target verification requires exactly two bounded probes")
        if p["kind"] == "household-compose":
            # The installation's own paths come from its digest-pinned profile.
            # Only their relationships are fixed here.
            household = p["household"]
            _closed(
                household,
                {
                    "schema",
                    "release_root",
                    "admission",
                    "runtime_correspondence_sha256",
                    "service_profiles",
                    "predecessor_artifacts",
                },
            )
            if household["schema"] != "marginalia.household-installation/v2":
                raise ControllerRefusal("household installation schema invalid")
            layout = _path(p["compose"]["cwd"])
            releases = _path(household["release_root"])
            # Candidate source, controller state, releases and the installation must
            # not contain one another, so a job cannot supply its own overlays.
            separate = [releases, layout, _path(p["source_root"]).parent, _path(p["state_root"])]
            if len(releases.parts) < 3 or any(
                a.is_relative_to(b) for a, b in itertools.permutations(separate, 2)
            ):
                raise ControllerRefusal("household installation roots overlap")
            expected = [
                str(layout / "compose.ag-ng-base.yaml"),
                str(layout / "compose.ag-ng-overlay.yaml"),
            ]
            if (
                services != HOUSEHOLD
                or p["fixture_root"] is not None
                or len(p["compose"]["files"]) != 5
                or [d["path"] for d in p["compose"]["files"][:2]] != expected
                or any(
                    not _path(d["path"]).is_relative_to(releases) for d in p["compose"]["files"][2:]
                )
                or [Path(d["path"]).name for d in p["compose"]["files"][2:]]
                != [
                    "compose.candidate.yaml",
                    "compose.web-new.yaml",
                    "compose.web-new.yaml",
                ]
                or p["compose"]["env_file"]["path"] != str(layout / ".env.ag-ng")
            ):
                raise ControllerRefusal("household target is not the installed five-service layout")
            _closed(household["admission"], {"path", "sha256"})
            _path(household["admission"]["path"])
            _digest(household["admission"]["sha256"])
            _digest(household["runtime_correspondence_sha256"])
            _closed(household["service_profiles"], HOUSEHOLD)
            _closed(household["predecessor_artifacts"], HOUSEHOLD)
            for service in HOUSEHOLD:
                _digest(household["service_profiles"][service])
                artifact = household["predecessor_artifacts"][service]
                _closed(artifact, {"image", "source_revision"})
                _digest(artifact["image"])
                _revision(artifact["source_revision"])
            if household["predecessor_artifacts"][p["roles"]["web"]] != {
                "image": p["predecessor"]["image"],
                "source_revision": p["predecessor"]["source_revision"],
            }:
                raise ControllerRefusal("household web predecessor differs")

        else:
            root = _path(p["fixture_root"])
            if (
                not p["compose"]["project_name"].startswith("remediation-")
                or not ipaddress.ip_address(u.hostname).is_loopback
            ):
                raise ControllerRefusal("isolated target identity/origin invalid")
            for path in [p["compose"]["cwd"]] + [d["path"] for d in descriptors]:
                if not _path(path).is_relative_to(root):
                    raise ControllerRefusal("isolated target config leaves fixture root")

    def __init__(self, path, digest, data):
        self.path, self.digest, self.data = Path(path), digest, data
        self.state = _path(data["state_root"])
        reject_captured_paths(self.state, _path(data["source_root"]))
        if not self.state.is_dir() or self.state.is_symlink():
            raise ControllerRefusal("target state directory not installed")
        self.marker = "Marginalia governed remediation " + data["id"] + " " + digest + "\n"
        self._candidate_source_root = _path(data["source_root"])
        self._execution_context = None

    def bind_execution_context(self, context):
        """The installed handler supplies the already validated C1 context.

        Incident metadata cannot create this binding. Every effect checks the
        live journal again; holding this object is not continuing authority.
        """
        if self.data["kind"] != "household-compose":
            return
        if context.config.target_profile_digest != self.digest:
            raise ControllerRefusal("household execution target differs")
        context.config.validate_plan(context.plan, current=False)
        self._execution_context = context

    def _original_execution(self):
        context = getattr(self, "_execution_context", None)
        if context is None or context.plan.action_kind not in {"deploy", "rollback"}:
            raise ControllerRefusal("household effect lacks admitted execution context")
        context.config.validate_plan(context.plan, current=True)
        root = self._candidate_source_root.parent / "mechanics" / context.plan.action_id
        # The process receipt is created by execute_action before the handler.
        record = strict_json(_exact(root / "executor-process.json"), 1048576)
        return {
            "plan": context.plan.data,
            "dispatch": context.dispatch.canonical_value(),
            "record": record,
        }

    def bind_candidate_source(self, candidate, *, jobs_root, job_id):
        """Bind only the validated plan's checkout in the installed job namespace."""
        _id(job_id)
        candidate_text, jobs_text = str(candidate), str(jobs_root)
        candidate, jobs = _path(candidate_text), _path(jobs_text)
        original = _path(self.data["source_root"])
        if (
            str(candidate) != candidate_text
            or str(jobs) != jobs_text
            or str(original) != self.data["source_root"]
            or original.name != "candidate"
            or original.parent.parent != jobs
            or candidate != jobs / job_id / "candidate"
        ):
            raise ControllerRefusal("candidate source leaves enrolled job namespace")
        _id(original.parent.name)
        self._check_candidate_path(candidate)
        self._candidate_source_root = candidate

    @staticmethod
    def _check_candidate_path(candidate):
        current = candidate
        while True:
            if current.is_symlink() or not current.is_dir():
                raise ControllerRefusal("candidate source pathname is not an installed directory")
            if current == current.parent:
                break
            current = current.parent

    def _current(self):
        _exact(self.path, self.digest)
        for d in [self.data["compose"]["env_file"]] + self.data["compose"]["files"]:
            _exact(d["path"], d["sha256"], 1048576)

    def _command(self, *args, timeout=45):
        # Do not retain arbitrary Docker/config output in public evidence.
        try:
            result = subprocess.run(
                ["/usr/bin/docker", *args],
                capture_output=True,
                timeout=timeout,
                check=False,
                cwd=self.data["compose"]["cwd"],
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": "/nonexistent",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ControllerRefusal("fixed target command did not settle within bound") from exc
        if result.returncode or len(result.stdout) > 1048576:
            raise ControllerRefusal("fixed target command refused or exceeded result bound")
        return result.stdout

    def _base(self):
        c = self.data["compose"]
        args = ["compose", "--project-name", c["project_name"], "--env-file", c["env_file"]["path"]]
        for d in c["files"]:
            args += ["-f", d["path"]]
        return args

    def _containers(self):
        result = {}
        for service in self.data["services"]:
            ids = self._command(*self._base(), "ps", "-q", service).decode().split()
            if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{64}", ids[0]):
                raise ControllerRefusal("target service has no unique original container")
            fmt = '{"id":{{json .Id}},"image":{{json .Image}},"running":{{json .State.Running}},"service":{{json (index .Config.Labels "com.docker.compose.service")}},"project":{{json (index .Config.Labels "com.docker.compose.project")}}}'
            raw = self._command("inspect", "--format", fmt, ids[0])
            rows = json.loads(raw)
            # Docker inspect format emits one object, not an array.
            if (
                not isinstance(rows, dict)
                or rows["id"] != ids[0]
                or rows.get("service") != service
                or rows.get("project") != self.data["compose"]["project_name"]
            ):
                raise ControllerRefusal("target container binding differs")
            result[service] = {
                "id": ids[0],
                "image": rows["image"],
                "running": rows.get("running") is True,
            }
        return result

    def _image(self, image):
        _digest(image)
        fmt = '{"image":{{json .Id}},"source":{{json (index .Config.Labels "org.opencontainers.image.revision")}},"provider_source":{{json (index .Config.Labels "marginalia.provider.source")}},"provider_binary":{{json (index .Config.Labels "marginalia.provider.binary.sha256")}}}'
        value = json.loads(self._command("image", "inspect", "--format", fmt, image))
        if value.get("image") != image:
            raise ControllerRefusal("target exact image differs")
        _revision(value.get("source"))
        if value.get("provider_source") != self.data["companions"]["provider_source"] or value.get(
            "provider_binary"
        ) != self.data["companions"]["provider_binary_sha256"].removeprefix("sha256:"):
            raise ControllerRefusal("target provider companion changed")
        return value

    def _http(self, method, path, body=None):
        origin = self.data["endpoint"].rstrip("/")
        request = urllib.request.Request(
            origin + path,
            data=canonical(body) if body is not None else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            response = opener.open(request, timeout=self.data["budgets"]["http_timeout_seconds"])
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            if (
                urllib.parse.urlsplit(response.geturl()).netloc
                != urllib.parse.urlsplit(origin).netloc
            ):
                raise ControllerRefusal("target HTTP redirect leaves installed origin")
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise ControllerRefusal("target HTTP result exceeds bound")
            value = strict_json(raw, 1048576)
            if not isinstance(value, dict):
                raise ControllerRefusal("target HTTP result shape invalid")
            return response.status, value

    def inspect(self):
        self._current()
        rows = self._containers()
        images = {r["image"] for r in rows.values()}
        if self.data["kind"] == "household-compose":
            if any(row.get("running") is not True for row in rows.values()):
                raise ControllerRefusal("household service is not running")
            # A legitimate mixed predecessor remains exact per service. A
            # candidate is the homogeneous artifact already admitted by C1.
            mapping = self.data["household"]["predecessor_artifacts"]
            if len(images) != 1:
                for service, row in rows.items():
                    expected = mapping[service]
                    actual = self._image(row["image"])
                    if (
                        row["image"] != expected["image"]
                        or actual["source"] != expected["source_revision"]
                    ):
                        raise ControllerRefusal(
                            "household mixed artifacts differ from installed predecessor"
                        )
            image = rows[self.data["roles"]["web"]]["image"]
        else:
            if len(images) != 1:
                raise ControllerRefusal("target service images diverged")
            image = images.pop()
        metadata = self._image(image)
        try:
            status, ready = self._http("GET", "/health/ready")
            healthy = (
                status == 200
                and ready.get("status") == "ready"
                and ready.get("runtime", {}).get("status") == "healthy"
                and ready.get("deployment", {}).get("build_sha") == metadata["source"]
                and all(r["running"] for r in rows.values())
            )
        except (OSError, ValueError, ControllerRefusal):
            healthy = False
        return {"image": image, "source_revision": metadata["source"], "ready": healthy}

    def inspect_pre_effect_refusal(self, image, source_revision):
        """Observe absence of this attempt's intent, never replay its deployment.

        Caller must separately prove original execution closure and same host
        boot. Protected target custody must not have been independently removed.
        Every target mutation in deploy follows the durable inner intent.
        """
        _digest(image)
        _revision(source_revision)
        with self._lock(create=False):
            directory = self.state / (
                "deploy-" + hashlib.sha256(canonical([image, source_revision])).hexdigest()
            )
            if directory.is_symlink() or (
                directory.exists() and (not directory.is_dir() or any(directory.iterdir()))
            ):
                raise ControllerRefusal("original target intent absence not established")
            predecessor = self.data["predecessor"]
            expected = {
                "image": predecessor["image"],
                "source_revision": predecessor["source_revision"],
                "ready": True,
            }
            if self.inspect() != expected:
                raise ControllerRefusal("pre-effect predecessor identity or readiness differs")
            return {
                "schema": "marginalia.remediation-pre-effect-refusal/v1",
                "target_id": self.data["id"],
                **expected,
                "requested_image": image,
                "requested_source_revision": source_revision,
                "no_target_mutation": True,
            }

    def _rollback_proof(self):
        d = self.data["predecessor"]
        raw = _exact(d["verification_receipt"]["path"], d["verification_receipt"]["sha256"])
        receipt = strict_json(raw, 65536)
        fields = {"target_id", "image", "source_revision", "verification"}
        if self.data["kind"] == "household-compose":
            fields.add("service_artifacts")
        _closed(receipt, fields)
        if self.data["kind"] == "household-compose":
            mapping = self.data["household"]["predecessor_artifacts"]
            if receipt["service_artifacts"] != mapping:
                raise ControllerRefusal("household rollback artifacts lack exact scoped receipt")
            for artifact in mapping.values():
                if self._image(artifact["image"])["source"] != artifact["source_revision"]:
                    raise ControllerRefusal("household predecessor source differs")
        _closed(receipt["verification"], VERIFY)
        if (
            receipt["target_id"] != self.data["id"]
            or receipt["image"] != d["image"]
            or receipt["source_revision"] != d["source_revision"]
            or any(type(v) is not bool for v in receipt["verification"].values())
            or not all(receipt["verification"][k] for k in VERIFY - {"reproducer_passed"})
        ):
            raise ControllerRefusal("predecessor has no verified scoped rollback proof")
        self._image(d["image"])

    @contextmanager
    def _lock(self, *, create=True):
        if create:
            reject_captured_paths(self.state)
        self._current()
        try:
            fd = os.open(
                self.state / "owner.lock",
                os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0),
                0o600,
            )
        except FileNotFoundError as exc:
            raise ControllerRefusal("target inspection requires existing owner lock/state") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                raise ControllerRefusal("target owner lock binding invalid")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _retained_provider_credential(self, service, mount):
        """Retain one enrolled native-provider handle; never admit a new bind.

        This checks declarations, not secret bytes or atomic host file custody.
        The operator must keep the protected host source stable during rollout.
        """
        destination = "/run/credentials/marginalia-providerd/openrouter-api-key"
        if (
            service != self.data["roles"]["provider"]
            or mount.get("target") != destination
            or mount.get("read_only") is not True
        ):
            return False
        current = _path(mount["source"])
        while True:
            if current.is_symlink():
                return False
            if current == current.parent:
                break
            current = current.parent
        provider = self._containers()[service]
        allowed = {self.data["predecessor"]["image"]}
        # Household UP records one selected artifact in its governed action
        # intent. Keep that exact existing native handle across its candidate
        # and rollback; do not enroll or read new credential material.
        if self.data["kind"] == "household-compose":
            context = getattr(self, "_execution_context", None)
            if context is not None:
                context.config.validate_plan(context.plan, current=True)
                original_id = (
                    context.plan.action_id
                    if context.plan.action_kind == "deploy"
                    else context.descriptor["bindings"].get("deployment_action_id")
                )
                if original_id is not None:
                    intent_path = self.state / ("household-" + original_id) / "intent.json"
                    if intent_path.exists():
                        held = strict_json(_exact(intent_path, maximum=1048576), 1048576)
                        if held.get("action_id") != original_id:
                            raise ControllerRefusal(
                                "native handle household action binding differs"
                            )
                        allowed.add(_digest(held["image"]))
        # Rollback may retain the same handle on our recorded candidate.
        for intent in self.state.glob("deploy-*/up-intent.json"):
            value = strict_json(_exact(intent), 65536)
            _closed(value, {"image"})
            allowed.add(_digest(value["image"]))
        if provider["image"] not in allowed:
            return False
        rows = json.loads(self._command("inspect", "--format", "{{json .Mounts}}", provider["id"]))
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            return False
        matches = [r for r in rows if r.get("Destination") == destination]
        return (
            len(matches) == 1
            and matches[0].get("RW") is False
            and all(
                matches[0].get(key) == value
                for key, value in {
                    "Type": "bind",
                    "Source": mount["source"],
                    "Destination": destination,
                }.items()
            )
        )

    def _config(self):
        value = json.loads(self._command(*self._base(), "config", "--format", "json"))
        if set(value.get("services", {})) != set(self.data["services"]):
            raise ControllerRefusal("effective compose service set differs")
        if self.data["kind"] == "isolated-docker":
            root = Path(self.data["fixture_root"])
            project = self.data["compose"]["project_name"]
            for descriptor in value.get("networks", {}).values():
                if (
                    descriptor.get("external")
                    or descriptor.get("name")
                    and not descriptor["name"].startswith(project + "_")
                ):
                    raise ControllerRefusal("isolated network not fixture-owned")
            for kind in ("configs", "secrets"):
                for descriptor in value.get(kind, {}).values():
                    if (
                        descriptor.get("external")
                        or "file" not in descriptor
                        or not _path(descriptor["file"]).is_relative_to(root)
                    ):
                        raise ControllerRefusal("isolated runtime file leaves admitted fixture")
                    _exact(descriptor["file"], maximum=1048576)
            for descriptor in value.get("volumes", {}).values():
                if descriptor.get("external") or not descriptor.get("name", "").startswith(
                    project + "_"
                ):
                    raise ControllerRefusal("isolated named volume not fixture-owned")
            retained_credentials = 0
            for service_name, service in value["services"].items():
                if (
                    service.get("privileged")
                    or service.get("network_mode") == "host"
                    or service.get("pid") == "host"
                    or service.get("ipc") == "host"
                    or service.get("devices")
                    or service.get("cap_add")
                    or service.get("volumes_from")
                ):
                    raise ControllerRefusal("isolated runtime broadens fixed permissions")
                for mount in service.get("volumes", []):
                    if mount.get("type") == "bind":
                        path = _path(mount["source"])
                        if not path.is_relative_to(root) and not path.is_symlink():
                            if self._retained_provider_credential(service_name, mount):
                                retained_credentials += 1
                                if retained_credentials != 1:
                                    raise ControllerRefusal(
                                        "duplicate retained provider credential"
                                    )
                                continue
                        if (
                            not path.is_relative_to(root)
                            or path.is_symlink()
                            or path.name == "docker.sock"
                        ):
                            raise ControllerRefusal("isolated bind mount leaves admitted fixture")
                        current = path
                        while current != root:
                            if current.is_symlink():
                                raise ControllerRefusal(
                                    "isolated bind parent is a substituted pathname"
                                )
                            current = current.parent
                    elif mount.get("type") != "volume" or mount.get("source") not in value.get(
                        "volumes", {}
                    ):
                        raise ControllerRefusal("isolated mount is not enrolled")
                for port in service.get("ports", []):
                    if port.get("host_ip") not in {"127.0.0.1", "::1"}:
                        raise ControllerRefusal("isolated port is not loopback-only")
        return value

    def _web_container(self):
        return self._containers()[self.data["roles"]["web"]]["id"]

    def _worker_container(self):
        return self._containers()[self.data["roles"]["generation"]]["id"]

    def _gate(self, enable):
        self._command(
            "exec",
            self._web_container(),
            "python3",
            "-m",
            "gov_webui.target_maintenance",
            "create" if enable else "remove",
            "--data-root",
            "/data",
            "--marker",
            self.marker,
        )

    def _quiescence(self):
        result = json.loads(
            self._command(
                "exec", self._worker_container(), "python3", "-c", QUIESCENCE, timeout=180
            )
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"active_or_unproven", "closed_count"}
            or type(result["active_or_unproven"]) is not int
            or type(result["closed_count"]) is not int
            or result["closed_count"] < 0
            or result["active_or_unproven"] != 0
        ):
            raise ControllerRefusal("target has active or unproven provider custody")
        return result

    def _up(self, image, directory):
        if self.data["kind"] == "household-compose":
            raise ControllerRefusal("household UP requires its current prepared action")
        override = directory / "compose.image.json"
        install(
            override,
            {
                "services": {
                    s: {
                        "image": image,
                        "pull_policy": "never",
                        "environment": {"MARGINALIA_IMAGE_REF": image},
                    }
                    for s in self.data["services"]
                }
            },
        )
        self._command(
            *self._base(),
            "-f",
            str(override),
            "up",
            "-d",
            "--no-build",
            "--pull",
            "never",
            *self.data["services"],
            timeout=180,
        )

    def _ready(self, image, source):
        deadline = time.monotonic() + self.data["budgets"]["ready_timeout_seconds"]
        while time.monotonic() < deadline:
            try:
                observed = self.inspect()
                if observed == {"image": image, "source_revision": source, "ready": True}:
                    return observed
            except (ControllerRefusal, OSError, ValueError):
                pass
            time.sleep(1)
        raise ControllerRefusal("target identity/readiness did not settle within bound")

    def _household_replace(self, image, source_revision, *, rollback):
        """Fixed household compound effect; independent C1 verification follows."""
        from .household_mechanics import FixedHouseholdMechanics

        _digest(image)
        _revision(source_revision)
        execution = self._original_execution()
        context = getattr(self, "_execution_context", None)
        expected_kind = "rollback" if rollback else "deploy"
        if context.plan.action_kind != expected_kind:
            raise ControllerRefusal("household replacement action kind differs")
        with self._lock():
            self._current()
            self.inspect_household_admission()
            self._config()
            self._rollback_proof()
            if self._image(image)["source"] != source_revision:
                raise ControllerRefusal("household replacement source label differs")
            if not rollback:
                self._check_candidate_path(self._candidate_source_root)
                inspect_clean_commit(self._candidate_source_root, source_revision)
            storage_admission(self.data["budgets"]["expected_storage_bytes"])
            mechanics = FixedHouseholdMechanics.from_installed(self)
            baseline_path = self.state / ("household-history-" + context.plan.action_id + ".json")
            if (
                rollback
                and context.store.action(context.descriptor["bindings"]["deployment_action_id"])[
                    "result"
                ]["outcome"]
                == "failed"
            ):
                # In the closed all-stopped prefix, web GET is unavailable. Read
                # the exact original baseline; do not restart ingress to capture it.
                baseline = strict_json(
                    _exact(
                        self.state
                        / (
                            "household-history-"
                            + context.descriptor["bindings"]["deployment_action_id"]
                            + ".json"
                        ),
                        maximum=1048576,
                    ),
                    1048576,
                )
            else:
                baseline = {
                    label: self._session(self.data["verification"][label])["messages"]
                    for label in ("primary", "unrelated")
                }
            install(baseline_path, baseline)
            # No cached previous result grants this occurrence another effect.
            if rollback:
                original_action_id = context.descriptor["bindings"]["deployment_action_id"]
                original = context.store.action(original_action_id)
                if original["result"]["outcome"] == "failed":
                    # Exact old failed verification and terminal prefix are
                    # independently bound by inspect_household_admission.
                    self.inspect_household_admission(
                        inspection=True, original_action_id=original_action_id
                    )
                    prepared = mechanics.prepare_from_closed(
                        context.plan.action_id,
                        image,
                        source_revision,
                        original_execution=execution,
                        original_action_id=original_action_id,
                    )
                else:
                    prepared = mechanics.prepare(
                        context.plan.action_id, image, source_revision, original_execution=execution
                    )
            else:
                prepared = mechanics.prepare(
                    context.plan.action_id, image, source_revision, original_execution=execution
                )
            artifacts = (
                self.data["household"]["predecessor_artifacts"]
                if rollback
                else {
                    s: {"image": image, "source_revision": source_revision}
                    for s in self.data["services"]
                }
            )
            if rollback:
                self._up_artifacts(artifacts, self.state / ("household-" + context.plan.action_id))
            else:
                mechanics.up(context.plan.action_id, prepared, artifacts)
            observation = self._ready(image, source_revision)
            return {
                "status": "ROLLED_BACK" if rollback else "DEPLOYED",
                "observation": observation,
                "target_id": self.data["id"],
            }

    def inspect_household_replacement(self, image, source_revision, action_id):
        """Inspect the original UP and exact resulting service generations."""
        from .household_mechanics import FixedHouseholdMechanics

        proof = FixedHouseholdMechanics.from_installed(self).inspect_up(action_id)
        if proof["image"] != image or proof["source_revision"] != source_revision:
            raise ControllerRefusal("observed household UP artifact differs")
        return proof

    def deploy(self, image, source_revision):
        if self.data["kind"] == "household-compose":
            return self._household_replace(image, source_revision, rollback=False)
        _digest(image)
        _revision(source_revision)
        with self._lock():
            directory = self.state / (
                "deploy-" + hashlib.sha256(canonical([image, source_revision])).hexdigest()
            )
            if (directory / "result.json").exists():
                held = strict_json(_exact(directory / "result.json"), 65536)
                if self.inspect() != held["observation"]:
                    raise ControllerRefusal("held deployment differs from current target")
                return held
            if (directory / "intent.json").exists():
                raise ControllerRefusal("recorded deployment needs original effect reconciliation")
            self._config()
            self._rollback_proof()
            metadata = self._image(image)
            if metadata["source"] != source_revision:
                raise ControllerRefusal("candidate image source identity differs")
            self._check_candidate_path(self._candidate_source_root)
            inspect_clean_commit(self._candidate_source_root, source_revision)
            predecessor = self.data["predecessor"]
            if self.inspect() != {
                "image": predecessor["image"],
                "source_revision": predecessor["source_revision"],
                "ready": True,
            }:
                raise ControllerRefusal("target predecessor or readiness differs")
            storage_admission(self.data["budgets"]["expected_storage_bytes"])
            history = {
                label: self._session(self.data["verification"][label])["messages"]
                for label in ("primary", "unrelated")
            }
            install(directory / "history-baseline.json", history)
            install(
                directory / "intent.json",
                {"image": image, "source_revision": source_revision, "target_profile": self.digest},
            )
            gated = False
            started = False
            try:
                self._gate(True)
                gated = True
                install(directory / "quiescence.json", self._quiescence())
                install(directory / "up-intent.json", {"image": image})
                started = True
                self._up(image, directory)
                self._ready(image, source_revision)
                self._gate(False)
                gated = False
                observation = self._ready(image, source_revision)
                result = {
                    "status": "DEPLOYED",
                    "observation": observation,
                    "target_id": self.data["id"],
                }
                install(directory / "result.json", result)
                return result
            finally:
                if gated and not started:
                    self._gate(False)

    def rollback(self, predecessor_image):
        if self.data["kind"] == "household-compose":
            if predecessor_image != self.data["predecessor"]["image"]:
                raise ControllerRefusal("rollback cannot select another household artifact")
            return self._household_replace(
                predecessor_image, self.data["predecessor"]["source_revision"], rollback=True
            )
        if predecessor_image != self.data["predecessor"]["image"]:
            raise ControllerRefusal("rollback cannot choose another artifact")
        with self._lock():
            self._rollback_proof()
            self._config()
            source = self.data["predecessor"]["source_revision"]
            directory = self.state / ("rollback-" + predecessor_image[7:])
            if (directory / "result.json").exists():
                held = strict_json(_exact(directory / "result.json"), 65536)
                if self.inspect() != held["observation"]:
                    raise ControllerRefusal("held rollback differs from current target")
                return held
            if (directory / "intent.json").exists():
                raise ControllerRefusal("recorded rollback needs original effect reconciliation")
            attempts = list(self.state.glob("deploy-*/up-intent.json"))
            if len(attempts) != 1:
                raise ControllerRefusal("rollback lacks one exact attempted candidate")
            candidate = strict_json(_exact(attempts[0]), 65536)["image"]
            if any(
                r["image"] not in {candidate, predecessor_image}
                for r in self._containers().values()
            ):
                raise ControllerRefusal("rollback target has unrelated image transition")
            history = {
                label: self._session(self.data["verification"][label])["messages"]
                for label in ("primary", "unrelated")
            }
            install(directory / "history-baseline.json", history)
            install(
                directory / "intent.json",
                {"image": predecessor_image, "candidate_image": candidate},
            )
            # Own maintenance marker may already exist following failed promotion.
            script = (
                "from pathlib import Path;import json;p=Path('/data/.marginalia/shared/maintenance.txt');print(json.dumps({'exists':p.exists(),'ours':p.exists() and p.read_text()=="
                + repr(self.marker)
                + "}))"
            )
            marker = json.loads(
                self._command("exec", self._web_container(), "python3", "-c", script)
            )
            if marker["exists"] and not marker["ours"]:
                raise ControllerRefusal("rollback cannot remove another maintenance owner")
            if not marker["exists"]:
                self._gate(True)
            self._quiescence()
            self._up(predecessor_image, directory)
            self._ready(predecessor_image, source)
            self._gate(False)
            observation = self._ready(predecessor_image, source)
            result = {
                "status": "ROLLED_BACK",
                "observation": observation,
                "target_id": self.data["id"],
            }
            install(directory / "result.json", result)
            return result

    def _session(self, identity):
        status, session = self._http(
            "GET", "/sessions/" + urllib.parse.quote(identity["session_id"], safe="")
        )
        if (
            status != 200
            or session.get("project_id") != identity["project_id"]
            or session.get("id") != identity["session_id"]
            or not isinstance(session.get("messages"), list)
        ):
            raise ControllerRefusal("probe session is not the exact enrolled synthetic session")
        return session

    def _verification_directory(self, image, source):
        scope = [image, source]
        if self.data["kind"] == "household-compose":
            context = getattr(self, "_execution_context", None)
            if context is None or context.plan.action_kind != "verify":
                raise ControllerRefusal("household verification requires admitted verify action")
            scope.append(context.plan.action_id)
        return self.state / ("verify-" + hashlib.sha256(canonical(scope)).hexdigest())

    def _verification_identity(self, image, source):
        observation = self.inspect()
        if observation != {"image": image, "source_revision": source, "ready": True}:
            raise ControllerRefusal(
                "verification is historical; current target identity or readiness differs"
            )

    def _observe_probe(self, label, image, source, directory):
        """Read the exact original probe only; this method cannot submit work."""
        identity = self.data["verification"][label]
        path = directory / (label + "-intent.json")
        raw = _exact(path, maximum=1048576)
        intent = strict_json(raw, 1048576)
        prompt = self.data["verification"]["prompt"] + " [" + label + "]"
        cid = (
            "remediation-verify-"
            + hashlib.sha256(
                canonical(
                    [self.digest, image, source, label, str(directory)]
                    if self.data["kind"] == "household-compose"
                    else [self.digest, image, source, label]
                )
            ).hexdigest()
        )
        if (
            intent.get("identity") != identity
            or intent.get("input") != prompt
            or intent.get("client_request_id") != cid
            or not isinstance(intent.get("before"), dict)
            or intent["before"].get("id") != identity["session_id"]
            or intent["before"].get("project_id") != identity["project_id"]
            or not isinstance(intent["before"].get("messages"), list)
        ):
            raise ControllerRefusal("probe intent identity differs")
        body = intent.get("body")
        expected = {
            "model": self.data["verification"]["model_alias"],
            **identity,
            "client_request_id": cid,
            "stream": False,
            "messages": [
                {"role": m["role"], "content": m["content"]} for m in intent["before"]["messages"]
            ]
            + [{"role": "user", "content": prompt}],
        }
        if body != expected:
            raise ControllerRefusal("probe frozen request differs")
        admission = directory / (label + "-admission.json")
        outcome = {}
        admitted_rid = None
        if admission.exists():
            outcome = strict_json(_exact(admission, maximum=1048576), 1048576)["outcome"]
            admitted_rid = outcome.get("request_id")
        rid = None
        deadline = time.monotonic() + self.data["budgets"]["poll_timeout_seconds"]
        while time.monotonic() < deadline:
            if rid is None:
                status, listing = self._http(
                    "GET",
                    "/v1/generations?"
                    + urllib.parse.urlencode({**identity, "client_request_id": cid}),
                )
                if status != 200 or not isinstance(listing.get("generations"), list):
                    raise ControllerRefusal("probe acknowledgement reconciliation refused")
                found = [r for r in listing["generations"] if r.get("client_request_id") == cid]
                if len(found) > 1:
                    raise ControllerRefusal("probe has alternate request identities")
                if found:
                    rid = found[0].get("request_id")
                    if (
                        not isinstance(rid, str)
                        or not IDENTIFIER.fullmatch(rid)
                        or admitted_rid
                        and admitted_rid != rid
                    ):
                        raise ControllerRefusal("probe original request identity differs")
                elif admission.exists():
                    break
                else:
                    time.sleep(1)
                    continue
            status, outcome = self._http(
                "GET",
                "/v1/generations/"
                + urllib.parse.quote(rid, safe="")
                + "?"
                + urllib.parse.urlencode({"project_id": identity["project_id"]}),
            )
            if (
                status != 200
                or outcome.get("request_id") != rid
                or outcome.get("client_request_id", cid) != cid
                or outcome.get("project_id", identity["project_id"]) != identity["project_id"]
                or outcome.get("session_id", identity["session_id"]) != identity["session_id"]
            ):
                raise ControllerRefusal("probe generation binding differs")
            if (
                outcome.get("outcome") in {"authored", "failure", "blocked"}
                or outcome.get("outcome") == "unknown"
                and outcome.get("execution_terminal") is True
            ):
                break
            time.sleep(1)
        after = self._session(identity)
        prefix = intent["before"]["messages"]
        messages = after["messages"]
        preserved = messages[: len(prefix)] == prefix
        authored = (
            outcome.get("outcome") == "authored"
            and len(messages) == len(prefix) + 2
            and messages[-2].get("role") == "user"
            and messages[-2].get("content") == prompt
            and messages[-1].get("role") == "assistant"
            and bool(messages[-1].get("content"))
        )
        q = {**identity, "client_request_id": cid, "input": prompt}
        custody = json.loads(
            self._command(
                "exec",
                self._worker_container(),
                "python3",
                "-c",
                INPUT_CUSTODY,
                canonical(q).decode(),
            )
        )
        found = custody.get("matches", [])
        input_preserved = (
            len(found) == 1
            and found[0].get("input_preserved") is True
            and found[0].get("request_id") == rid
        )
        diagnostics = safe_projection(
            {"source": {"provider_diagnostics": outcome.get("provider_diagnostics")}}
        )["provider_diagnostics"]
        result = {
            "utc": datetime.now(timezone.utc).isoformat(),
            "configured_model_alias": self.data["verification"]["model_alias"],
            "provider_diagnostics": diagnostics,
            "authored": authored,
            "history_preserved": preserved,
            "input_preserved": input_preserved,
            "execution_terminal": outcome.get("outcome") in {"authored", "failure", "blocked"}
            or outcome.get("outcome") == "unknown"
            and outcome.get("execution_terminal") is True,
            "generation_id": rid,
            "client_request_id": cid,
            "outcome": outcome.get("outcome"),
            "intent_sha256": hashlib.sha256(raw).hexdigest(),
            "before_sha256": hashlib.sha256(canonical(prefix)).hexdigest(),
            "after_sha256": hashlib.sha256(canonical(messages)).hexdigest(),
        }
        install(
            directory
            / (
                "probe-observation-"
                + label
                + "-"
                + hashlib.sha256(canonical(result)).hexdigest()
                + ".json"
            ),
            result,
        )
        return result

    def _probe(self, label, image, source, directory):
        identity = self.data["verification"][label]
        path = directory / (label + "-intent.json")
        prompt = self.data["verification"]["prompt"] + " [" + label + "]"
        if not path.exists():
            before = self._session(identity)
            cid = (
                "remediation-verify-"
                + hashlib.sha256(
                    canonical(
                        [self.digest, image, source, label, str(directory)]
                        if self.data["kind"] == "household-compose"
                        else [self.digest, image, source, label]
                    )
                ).hexdigest()
            )
            body = {
                "model": self.data["verification"]["model_alias"],
                **identity,
                "client_request_id": cid,
                "stream": False,
                "messages": [
                    {"role": m["role"], "content": m["content"]} for m in before["messages"]
                ]
                + [{"role": "user", "content": prompt}],
            }
            intent = {
                "identity": identity,
                "client_request_id": cid,
                "input": prompt,
                "body": body,
                "before": before,
            }
            install(path, intent)
            if self.data["kind"] == "household-compose":
                context = getattr(self, "_execution_context", None)
                if context is None or context.plan.action_kind != "verify":
                    raise ControllerRefusal("household probe requires admitted verifier")
                # Old proof grants no new dispatch after owner/lease changes.
                context.config.validate_plan(context.plan, current=True)
                self.inspect_household_admission(
                    inspection=True,
                    original_action_id=context.descriptor["bindings"]["deployment_action_id"],
                )
            try:
                status, outcome = self._http("POST", "/v1/chat/completions", body)
                install(
                    directory / (label + "-admission.json"),
                    {
                        "http_status": status,
                        "utc": datetime.now(timezone.utc).isoformat(),
                        "outcome": outcome,
                    },
                )
            except (OSError, ValueError, ControllerRefusal):
                pass
        result = self._observe_probe(label, image, source, directory)
        path = directory / (label + "-result.json")
        if not path.exists():
            install(path, result)
        return result

    def _verification_result(self, image, source, probes, missing=()):
        result = {k: False for k in VERIFY}
        result.update(
            identity_matches=True,
            ready=True,
            image=image,
            source_revision=source,
            target_id=self.data["id"],
            execution_terminal=all(p["execution_terminal"] for p in probes.values()),
            verification_complete=not missing,
            requires_new_authority=bool(missing),
            diagnostic_code="unsubmitted_probe_requires_new_authority"
            if missing
            else "verification_observed",
        )
        result.update(
            reproducer_passed=probes.get("primary", {}).get("authored", False),
            unrelated_project_passed=probes.get("unrelated", {}).get("authored", False),
            history_preserved=bool(probes) and all(p["history_preserved"] for p in probes.values()),
            input_preserved=bool(probes) and all(p["input_preserved"] for p in probes.values()),
        )
        return result

    def _inspect_verification_locked(self, image, source, directory):
        if (
            not directory.is_dir()
            or directory.is_symlink()
            or not any(
                (directory / name).exists()
                for name in (
                    "result.json",
                    "completed.json",
                    "primary-intent.json",
                    "unrelated-intent.json",
                )
            )
        ):
            raise ControllerRefusal("target inspection requires existing verification state")
        self._verification_identity(image, source)
        complete = directory / "completed.json"
        if complete.exists():
            return strict_json(_exact(complete), 65536)
        original = directory / "result.json"
        if original.exists():
            held = strict_json(_exact(original), 65536)
            if held.get("execution_terminal") is True:
                install(complete, held)
                return held
        probes = {}
        missing = []
        for label in ("primary", "unrelated"):
            if not (directory / (label + "-intent.json")).exists():
                missing.append(label)
                continue
            probes[label] = self._observe_probe(label, image, source, directory)
        result = self._verification_result(image, source, probes, missing)
        install(
            directory
            / (
                "verification-observation-"
                + hashlib.sha256(canonical(result)).hexdigest()
                + ".json"
            ),
            result,
        )
        if result["execution_terminal"] and result["verification_complete"]:
            install(complete, result)
        return result

    def inspect_verification(self, image, source_revision):
        """Only GET/read-only custody of original requests; never submits probes.

        Initial partial facts stay immutable. Closed started work with an
        unsubmitted probe requires a separate authorization, not implicit replay.
        """
        _digest(image)
        _revision(source_revision)
        with self._lock(create=False):
            return self._inspect_verification_locked(
                image, source_revision, self._verification_directory(image, source_revision)
            )

    def verify(self, image, source_revision):
        if self.data["kind"] == "household-compose":
            context = getattr(self, "_execution_context", None)
            if context is None or context.plan.action_kind != "verify":
                raise ControllerRefusal("household probe requires admitted verifier")
            context.config.validate_plan(context.plan, current=True)
            self.inspect_household_admission(
                inspection=True,
                original_action_id=context.descriptor["bindings"]["deployment_action_id"],
            )
        _digest(image)
        _revision(source_revision)
        with self._lock():
            directory = self._verification_directory(image, source_revision)
            if directory.exists():
                return self._inspect_verification_locked(image, source_revision, directory)
            observation = self.inspect()
            matching = (
                observation["image"] == image and observation["source_revision"] == source_revision
            )
            result = {k: False for k in VERIFY}
            result.update(
                identity_matches=matching,
                ready=observation["ready"],
                image=image,
                source_revision=source_revision,
                target_id=self.data["id"],
                execution_terminal=True,
                verification_complete=True,
                requires_new_authority=False,
                diagnostic_code="target_identity_or_history_refused",
            )
            if not matching or not observation["ready"]:
                return result
            if self.data["kind"] == "household-compose":
                # Exact admitted predecessor action, rather than a global glob
                # over unrelated earlier deployments or verification attempts.
                original_id = self._execution_context.descriptor["bindings"]["deployment_action_id"]
                captured = [self.state / ("household-history-" + original_id + ".json")]
            else:
                captured = (
                    list(self.state.glob("deploy-*/history-baseline.json"))
                    if image != self.data["predecessor"]["image"]
                    else list(self.state.glob("rollback-*/history-baseline.json"))
                )
            if len(captured) > 1:
                raise ControllerRefusal("alternate deployment history baselines require review")
            prior = strict_json(_exact(captured[0], maximum=1048576), 1048576) if captured else None
            preserved = True
            if prior:
                for label in ("primary", "unrelated"):
                    existing = self._session(self.data["verification"][label])["messages"]
                    preserved &= existing[: len(prior[label])] == prior[label]
            if not preserved:
                install(directory / "result.json", result)
                return result
            probes = {
                label: self._probe(label, image, source_revision, directory)
                for label in ("primary", "unrelated")
            }
            result = self._verification_result(image, source_revision, probes)
            install(directory / "result.json", result)
            if result["execution_terminal"]:
                install(directory / "completed.json", result)
            return result

    def _household_original_read(self, connection, current, original_action_id, descriptor):
        """Read old terminal proof without transferring its former effect authority."""
        if current["action_id"] == original_action_id and current["state"] in {
            "INTENDED",
            "UNCERTAIN",
        }:
            return {"observed_effect": dict(current), "observed_terminal_prefix": None}
        row = connection.execute(
            "SELECT a.action_id,a.job_id,a.owner_id,a.owner_generation,a.kind,a.state,j.policy_digest,a.descriptor,a.result FROM actions a JOIN jobs j ON j.job_id=a.job_id WHERE a.action_id=?",
            (original_action_id,),
        ).fetchone()
        context = getattr(self, "_execution_context", None)
        if (
            row is not None
            and row[1] == current["job_id"]
            and row[4] in {"deploy", "rollback"}
            and row[5] == "TERMINAL"
            and row[6] == descriptor["policy_digest"]
        ):
            result = strict_json(row[8], 1048576)
            if result.get("outcome") == "succeeded":
                if context is None or context.plan.action_kind != "verify":
                    raise ControllerRefusal(
                        "successful terminal effect read requires admitted verifier"
                    )
                context.config.validate_plan(context.plan, current=False)
                bindings = context.descriptor["bindings"]
                receipt_key = "rollback_receipt" if row[4] == "rollback" else "deployment_receipt"
                if (
                    context.plan.job_id != row[1]
                    or context.plan.policy_digest != row[6]
                    or current["action_id"] != original_action_id
                    or bindings.get("deployment_action_id") != original_action_id
                    or bindings.get(receipt_key) != result.get("receipt_digest")
                ):
                    raise ControllerRefusal("verifier original successful effect binding differs")
                return {
                    "observed_effect": dict(current),
                    "observed_terminal_prefix": None,
                    "observed_terminal_receipt_digest": result["receipt_digest"],
                }
        if (
            row is None
            or row[1] != current["job_id"]
            or row[4] != "deploy"
            or row[5] != "TERMINAL"
            or row[6] != descriptor["policy_digest"]
        ):
            raise ControllerRefusal("old household proof lacks exact same-job terminal deployment")
        old_result = strict_json(row[8], 1048576)
        old = old_result.get("facts", {})
        prefix = old.get("closed_stop_prefix")
        if (
            old_result.get("outcome") != "failed"
            or old.get("execution_terminal") is not True
            or old.get("deployment_completed") is not False
            or not isinstance(prefix, dict)
            or prefix.get("schema")
            not in {
                "marginalia.household-closed-stop-prefix/v1",
                "marginalia.household-closed-stop-prefix/v2",
            }
            or prefix.get("action_id") != original_action_id
            or prefix.get("target_id") != self.data["id"]
            or prefix.get("target_profile_digest") != self.digest
            or prefix.get("image") != old.get("image")
            or prefix.get("source_revision") != old.get("source_revision")
            or old.get("closed_stop_prefix_digest")
            != "sha256:" + hashlib.sha256(canonical(prefix)).hexdigest()
        ):
            raise ControllerRefusal("old terminal household prefix receipt differs")
        if current["action_id"] != original_action_id:
            if current["kind"] != "rollback":
                raise ControllerRefusal("old proof can only be bound by separate rollback")
            from gov_webui.remediation_boundaries import RemediationActionPlan

            current_row = connection.execute(
                "SELECT descriptor FROM actions WHERE action_id=?",
                (current["action_id"],),
            ).fetchone()
            current_descriptor = strict_json(current_row[0], 1048576)
            plan = RemediationActionPlan.from_dict(current_descriptor["plan"])
            if (
                plan.action_id,
                plan.job_id,
                plan.action_kind,
                plan.owner_generation,
                plan.policy_digest,
            ) != (
                current["action_id"],
                current["job_id"],
                "rollback",
                current["owner_generation"],
                current["policy_digest"],
            ):
                raise ControllerRefusal("current rollback exact plan differs")
            job_root = _path(descriptor["worker_state_root"]) / "jobs" / plan.job_id
            runtime = strict_json(_exact(job_root / "runtime-config.json"), 1048576)
            if (
                runtime.get("job_id") != plan.job_id
                or runtime.get("registry") != descriptor["registry_path"]
                or runtime.get("policy_digest") != plan.policy_digest
                or runtime.get("target_profile_digest") != self.digest
                or runtime.get("descriptors_root") != str(job_root / "descriptors")
            ):
                raise ControllerRefusal("current rollback job/runtime scope differs")
            role = strict_json(
                _exact(job_root / "descriptors" / (plan.detail["descriptor_digest"][7:] + ".json")),
                1048576,
            )
            if (
                "sha256:" + hashlib.sha256(canonical(role)).hexdigest()
                != plan.detail["descriptor_digest"]
                or role.get("schema") != "marginalia.remediation-mechanics-descriptor/v1"
                or role.get("role") != "rollback"
                or role.get("producer") != current_descriptor["producer"]
            ):
                raise ControllerRefusal("current rollback immutable role descriptor differs")
            bindings = role.get("bindings", {})
            if bindings.get("deployment_action_id") != original_action_id:
                raise ControllerRefusal("current rollback original deployment binding differs")
            verified = []
            for (value,) in connection.execute(
                "SELECT result FROM actions WHERE job_id=? AND kind='verify' AND state='TERMINAL'",
                (current["job_id"],),
            ):
                result = strict_json(value, 1048576)
                if result.get("outcome") == "failed":
                    verified.append(result)
            if len(verified) != 1:
                raise ControllerRefusal("rollback proof read requires exact failed verification")
            result = verified[0]
            facts = result.get("facts", {})
            v = facts.get("verification", {})
            if (
                result.get("receipt_digest") != bindings.get("failed_verification_receipt")
                or facts.get("deployment_action_id") != original_action_id
                or facts.get("image") != old.get("image")
                or facts.get("source_revision") != old.get("source_revision")
                or facts.get("target_id") != self.data["id"]
                or facts.get("closed_stop_prefix") != prefix
                or facts.get("closed_stop_prefix_digest") != old.get("closed_stop_prefix_digest")
                or v.get("execution_terminal") is not True
                or v.get("verification_complete") is not True
                or any(
                    v.get(k) is not False
                    for k in (
                        "identity_matches",
                        "ready",
                        "reproducer_passed",
                        "unrelated_project_passed",
                        "history_preserved",
                        "input_preserved",
                    )
                )
            ):
                raise ControllerRefusal("rollback failed verification exact prefix binding differs")
        return {
            "observed_effect": dict(
                zip(
                    (
                        "action_id",
                        "job_id",
                        "owner_id",
                        "owner_generation",
                        "kind",
                        "state",
                        "policy_digest",
                    ),
                    row[:7],
                )
            ),
            "observed_terminal_prefix": prefix,
            "observed_terminal_receipt_digest": old_result["receipt_digest"],
        }

    def _up_artifacts(self, artifacts, directory):
        if (
            self.data["kind"] != "household-compose"
            or artifacts != self.data["household"]["predecessor_artifacts"]
        ):
            raise ControllerRefusal(
                "rollback mapping must be exact installed household predecessor"
            )
        from .household_mechanics import FixedHouseholdMechanics

        context = getattr(self, "_execution_context", None)
        if (
            context is None
            or context.plan.action_kind != "rollback"
            or directory != self.state / ("household-" + context.plan.action_id)
        ):
            raise ControllerRefusal("household rollback UP lacks exact current action")
        self.inspect_household_admission()
        mechanics = FixedHouseholdMechanics.from_installed(self)
        return mechanics.up(
            context.plan.action_id,
            strict_json(_exact(directory / "prepared.json"), 1048576),
            artifacts,
        )

    def inspect_closed_transition(self, image, source, action_id, expected_digest=None):
        """Only a completed original five-service stop with no UP intent.

        Original local executor/process closure is an independent required fact
        checked by the Observer before calling this method. No stop, update, UP,
        initialization or provider RPC is issued by this observation.
        """
        _digest(image)
        _revision(source)
        # A present fixed operator profile is still gated by independent
        # physical admission plus actual current C1/worker/caller ownership.
        # Missing configuration preserves the original refusal below.
        if (self.state / "household-mechanics.json").exists():
            from .household_mechanics import FixedHouseholdMechanics

            proof = FixedHouseholdMechanics.from_installed(self).inspect(action_id)
            if proof["image"] != image or proof["source_revision"] != source:
                raise ControllerRefusal("original household prefix artifact differs")
            digest = "sha256:" + hashlib.sha256(canonical(proof)).hexdigest()
            if expected_digest is not None and digest != expected_digest:
                raise ControllerRefusal("original household prefix digest differs")
            return proof
        raise ControllerRefusal("installed household mechanics profile required")

    def inspect_household_admission(self, *, inspection=False, original_action_id=None):
        """Original installed authority only; no effects or registry creation.

        Current C1 validates its exact plan before invoking this boundary. Its
        sole installed Worker retains cycle authority in the ancestor process.
        Slot absence is not independently a future-caller exclusion proof.
        """
        if original_action_id is not None and (
            not inspection or not re.fullmatch(r"[0-9a-f]{64}", original_action_id)
        ):
            raise ControllerRefusal("original household proof read requires inspection identity")
        if self.data["kind"] != "household-compose":
            raise ControllerRefusal("household admission requires installed household target")
        from contextlib import closing
        import sqlite3
        from gov_webui.remediation_retirement import inspect_installed_worker

        self._current()
        context = getattr(self, "_execution_context", None)
        if not inspection:
            if context is None or context.plan.action_kind not in {"deploy", "rollback"}:
                raise ControllerRefusal("household effect lacks admitted execution context")
            context.config.validate_plan(context.plan, current=True)
        pinned = self.data["household"]["admission"]
        descriptor = strict_json(_exact(pinned["path"], pinned["sha256"]), 65536)
        proof = inspect_installed_worker(descriptor)
        registry = _path(descriptor["registry_path"])
        # Opening mode=ro cannot synthesize a missing journal or initialize it.
        with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True, timeout=2)) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            if c.execute("SELECT action_id FROM coding_slot").fetchone() is not None:
                raise ControllerRefusal("installed coding effect still owns native admission")
            rows = c.execute(
                "SELECT a.action_id,a.job_id,a.owner_id,a.owner_generation,a.kind,a.state,j.policy_digest FROM deploy_slot s JOIN actions a ON a.action_id=s.action_id JOIN jobs j ON j.job_id=a.job_id"
            ).fetchall()
            if (
                len(rows) != 1
                or rows[0][4] not in {"deploy", "rollback"}
                or rows[0][5]
                not in (
                    {"INTENDED", "UNCERTAIN", "TERMINAL"}
                    if original_action_id is not None
                    else ({"INTENDED", "UNCERTAIN"} if inspection else {"INTENDED"})
                )
                or rows[0][6] != proof["policy_digest"]
            ):
                raise ControllerRefusal("household target lacks exact active C1 effect custody")
            job_id = _id(rows[0][1])
            job_admission = strict_json(
                _exact(_path(descriptor["worker_state_root"]) / "jobs" / job_id / "admission.json"),
                65536,
            )
            if (
                job_admission.get("schema") != "marginalia.remediation-operator-admission/v1"
                or job_admission.get("job_id") != job_id
                or job_admission.get("policy_digest") != proof["policy_digest"]
                or job_admission.get("worker_configuration_digest") != proof["config_sha256"]
                or (
                    context is not None
                    and "sha256:" + hashlib.sha256(canonical(job_admission)).hexdigest()
                    != context.config.admission_digest
                )
            ):
                raise ControllerRefusal(
                    "current household job does not bind full worker configuration"
                )
            proof["effect"] = dict(
                zip(
                    (
                        "action_id",
                        "job_id",
                        "owner_id",
                        "owner_generation",
                        "kind",
                        "state",
                        "policy_digest",
                    ),
                    rows[0],
                )
            )
            if not inspection:
                effect = proof["effect"]
                if (
                    effect["action_id"],
                    effect["job_id"],
                    effect["owner_id"],
                    effect["owner_generation"],
                    effect["kind"],
                    effect["policy_digest"],
                ) != (
                    context.plan.action_id,
                    context.plan.job_id,
                    context.owner_id,
                    context.plan.owner_generation,
                    context.plan.action_kind,
                    context.plan.policy_digest,
                ) or Path(context.config.registry) != registry:
                    raise ControllerRefusal("household current effect authority differs")
                context.config.validate_plan(context.plan, current=True)
            if original_action_id is not None:
                proof.update(
                    self._household_original_read(
                        c,
                        proof["effect"],
                        original_action_id,
                        {**descriptor, "policy_digest": proof["policy_digest"]},
                    )
                )
        return proof
