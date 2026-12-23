"""Fixed household preparation under the installed current governed action.

The operator acceptance binds this mechanism once. Each action captures its own
original generations and intent receipts. Preparation never performs UP; UP has
a distinct durable intent within that action, and independent verification is
still a separate C1 action. Uncertain original effects are inspection-only.
"""

from dataclasses import asdict
from pathlib import Path
import hashlib
import json
import re
import os
import stat
import time
from gov_webui.writer_placement import reject_captured_paths

from gov_webui.remediation_controllers import (
    ControllerRefusal,
    canonical,
    install,
    tree_inventory,
)
from gov_webui.remediation_target import _exact, _id, _path
from gov_webui.remediation_policy import strict_json
from gov_webui.remediation_fence import FenceTransition, NativeInventoryProof, _hash
from gov_webui.remediation_retirement import NativeRetirementInspector

ROLES = ("web", "synthetic", "generation", "provider", "backup")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")


class FixedRetirementInspector(NativeRetirementInspector):
    """Complete mount entry order is not part of Docker's profile identity."""

    def _inspect(self, cid):
        row = super()._inspect(cid)
        row["profile"]["mounts"] = sorted(row["profile"]["mounts"], key=canonical)
        return row


class FixedHouseholdMechanics:
    def __init__(self, target, profile, profile_digest, *, command=None):
        self.target = target
        self.profile = profile
        self.profile_digest = profile_digest
        self.command = target._command if command is None else command
        if _hash(profile) != profile_digest:
            raise ControllerRefusal("fixed household mechanics profile digest differs")
        fields = {
            "schema",
            "target_profile_digest",
            "runtime_correspondence_sha256",
            "helper_image",
            "helper_root",
            "helper_inventory_sha256",
            "controller_root",
            "controller_inventory_sha256",
            "cut_root",
            "maximum_data_bytes",
            "context_id",
            "native_descriptor",
            "app_volume",
            "native_volume",
            "physical_admission",
        }
        if set(profile) != fields or profile["schema"] != "marginalia.household-fixed-mechanics/v2":
            raise ControllerRefusal("fixed household mechanics profile invalid")
        if (
            target.data["kind"] != "household-compose"
            or profile["target_profile_digest"] != target.digest
        ):
            raise ControllerRefusal("mechanics target correspondence differs")
        if (
            profile["maximum_data_bytes"] != 2147483648
            or profile["app_volume"] != "marginalia_data_live"
            or profile["native_volume"] != "marginalia_providerd_data_live"
        ):
            raise ControllerRefusal("fixed household storage/mount scope differs")
        for key in (
            "helper_image",
            "runtime_correspondence_sha256",
            "helper_inventory_sha256",
            "controller_inventory_sha256",
        ):
            if not DIGEST.fullmatch(profile[key]):
                raise ControllerRefusal("mechanics digest invalid")
        self.inspector = FixedRetirementInspector(
            runtime_correspondence_sha256=profile["runtime_correspondence_sha256"],
            observe=lambda *args: self.command(*args, timeout=15),
        )
        self.base = Path(profile["cut_root"])
        reject_captured_paths(self.base, target.state)
        self.root = self.base
        if self.base != target.state / "household-cuts":
            raise ControllerRefusal("copied-state base differs from installed target custody")
        self.base_identity = self._base_identity()
        _id(profile["context_id"])
        for name in ("helper_root", "controller_root"):
            root = _path(profile[name])
            if root.is_relative_to(target._candidate_source_root):
                raise ControllerRefusal(
                    "trusted household helper cannot come from candidate source"
                )

    def _base_identity(self):
        parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in self.base.parts[1:]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = child
            info = os.fstat(parent)
            if (
                info.st_uid != self.target.state.lstat().st_uid
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise ControllerRefusal("copied-state base owner or mode differs")
            return {
                "device": info.st_dev,
                "inode": info.st_ino,
                "uid": info.st_uid,
                "mode": stat.S_IMODE(info.st_mode),
            }
        except OSError as exc:
            raise ControllerRefusal("copied-state base pathname refused") from exc
        finally:
            os.close(parent)

    def _create_cut(self):
        reject_captured_paths(self.root)
        if self._base_identity() != self.base_identity:
            raise ControllerRefusal("copied-state base pathname replaced")
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.mkdir(self.root.name, mode=0o700, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)
        (self.root / "states").mkdir(mode=0o700)
        info = self.root.lstat()
        install(
            self.target.state / ("household-" + self.root.name) / "cut-binding.json",
            {
                "base": self.base_identity,
                "device": info.st_dev,
                "inode": info.st_ino,
                "uid": info.st_uid,
                "mode": stat.S_IMODE(info.st_mode),
            },
        )

    @classmethod
    def from_installed(cls, target):
        # Fixed operator path, outside every candidate checkout. The original
        # action stores the resulting full digest before effects; replacement
        # config during recovery therefore fails closed.
        if os.geteuid() != 0 or target.state.lstat().st_uid != 0:
            raise ControllerRefusal(
                "installed household controller custody requires fixed UID0 owner"
            )
        profile = strict_json(
            _exact(target.state / "household-mechanics.json", maximum=65536), 65536
        )
        return cls(target, profile, _hash(profile))

    def _current(self, action_id, *, inspection=False):
        self.target._current()
        self.root = self.base / action_id
        if not HEX.fullmatch(action_id):
            raise ControllerRefusal("exact original action required")
        if self._base_identity() != self.base_identity or self.root.is_symlink():
            raise ControllerRefusal("copied-state custody pathname replaced")
        binding = self.target.state / ("household-" + action_id) / "cut-binding.json"
        if binding.exists():
            recorded = self._read(binding)
            info = self.root.lstat()
            actual = {
                "base": self.base_identity,
                "device": info.st_dev,
                "inode": info.st_ino,
                "uid": info.st_uid,
                "mode": stat.S_IMODE(info.st_mode),
            }
            if (
                recorded != actual
                or actual["uid"] != self.base_identity["uid"]
                or actual["mode"] != 0o700
            ):
                raise ControllerRefusal("original copied-state directory binding changed")
        admission = self.target.inspect_household_admission(
            inspection=inspection,
            **({"original_action_id": action_id} if inspection else {}),
        )
        observed = (
            admission.get("observed_effect", admission["effect"])
            if inspection
            else admission["effect"]
        )
        if observed["action_id"] != action_id or observed["kind"] not in {
            "deploy",
            "rollback",
        }:
            raise ControllerRefusal("current held C1 effect differs")
        for root, key in [
            ("helper_root", "helper_inventory_sha256"),
            ("controller_root", "controller_inventory_sha256"),
        ]:
            if _hash(tree_inventory(Path(self.profile[root]))) != self.profile[key]:
                raise ControllerRefusal("trusted fixed helper source changed")
        # Separate immutable root runtime admission. No model/incident boolean
        # constitutes it; missing admission prevents every mutation.
        p = self.profile["physical_admission"]
        if not isinstance(p, dict) or set(p) != {"path", "sha256"}:
            raise ControllerRefusal("physical admission missing")
        a = json.loads(_exact(p["path"], p["sha256"]))
        expected = {
            "schema": "marginalia.household-mechanism-acceptance/v1",
            "target_profile_digest": self.target.digest,
            "mechanics_binding_sha256": _hash(
                {k: v for k, v in self.profile.items() if k != "physical_admission"}
            ),
            "maximum_data_bytes": self.profile["maximum_data_bytes"],
        }
        # The admission binds all mechanics fields except its own descriptor,
        # avoiding circular digests. The full profile pins its admission bytes.
        if a != expected:
            raise ControllerRefusal("physical admission does not bind current exact mechanics")
        authority = _hash(
            {
                "admission": admission["admission_sha256"],
                "effect": {k: v for k, v in observed.items() if k != "state"},
            }
        )
        return authority

    @staticmethod
    def _read(path):
        return strict_json(_exact(path, maximum=1048576), 1048576)

    def _effect(self, directory, name, args, *, action_id, authority, timeout=45):
        path = directory / (name + "-intent.json")
        if path.exists():
            raise ControllerRefusal("original effect already intended; inspection only")
        try:
            (directory / (name + "-claim")).mkdir(mode=0o700)
        except FileExistsError:
            raise ControllerRefusal("original effect already claimed; inspection only") from None
        intent = {
            "schema": "marginalia.household-original-effect/v1",
            "action_id": action_id,
            "authority_sha256": authority,
            "target_profile_digest": self.target.digest,
            "argv": list(args),
        }
        install(path, intent)
        # Owner/current-policy is re-read after durable intent, before effect.
        if self._current(action_id) != authority:
            raise ControllerRefusal("owner changed before effect")
        result = self.command(*args, timeout=timeout)
        install(
            directory / (name + "-ack.json"),
            {
                "intent_sha256": _hash(intent),
                "stdout_sha256": "sha256:" + hashlib.sha256(result).hexdigest(),
            },
        )
        return result

    def _helper(self, directory, phase, image, request, *, action_id, authority):
        d = directory / phase
        d.mkdir(mode=0o700)
        receipt = d / "receipt"
        receipt.mkdir(mode=0o700)
        install(d / "request.json", request)
        suffix = (
            phase
            if directory == self.target.state / ("household-" + action_id)
            else directory.name + "-" + phase
        )
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,95}", suffix):
            raise ControllerRefusal("fixed helper occurrence suffix invalid")
        name = "marginalia-cut-" + action_id + "-" + suffix
        args = [
            "create",
            "--name",
            name,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--no-healthcheck",
            "--restart",
            "no",
            "--memory",
            "256m",
            "--memory-swap",
            "256m",
            "--pids-limit",
            "32",
            "--tmpfs",
            "/tmp:rw,nosuid,size=32m",
            "--user",
            "0:0",
            "--label",
            "marginalia.household.action=" + action_id,
            "--label",
            "marginalia.household.phase=" + phase,
            "--mount",
            "type=bind,source=" + self.profile["helper_root"] + ",target=/runner/helper,readonly",
            "--mount",
            "type=bind,source="
            + self.profile["controller_root"]
            + ",target=/runner/controller,readonly",
            "--mount",
            "type=bind,source=" + str(d / "request.json") + ",target=/runner/request.json,readonly",
            "--mount",
            "type=bind,source=" + str(receipt) + ",target=/receipt",
            "--env",
            "PYTHONPATH=/runner/helper/src:/runner/controller/src",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        if phase in {"input-before", "input-after", "native-inventory", "capture-cut"}:
            args += [
                "--mount",
                "type=volume,source=" + self.profile["app_volume"] + ",target=/live-data,readonly",
                "--mount",
                "type=volume,source="
                + self.profile["native_volume"]
                + ",target=/live-native,readonly",
            ]
        if phase == "capture-cut":
            args += [
                "--mount",
                "type=bind,source=" + str(self.root / "states") + ",target=/custody",
            ]
        if phase in {"candidate-init", "predecessor-init"}:
            copy = "candidate" if phase == "candidate-init" else "predecessor"
            args += [
                "--mount",
                "type=bind,source=" + str(self.root / "states" / copy) + ",target=/data",
            ]
        args += [
            "--entrypoint",
            "/usr/bin/timeout",
            image,
            "--signal=TERM",
            "--kill-after=2s",
            "120s",
            "/usr/local/bin/python",
            "-m",
            "gov_webui.household_helper",
        ]
        raw = self._effect(d, "create", args, action_id=action_id, authority=authority)
        cid = raw.decode().strip()
        if not HEX.fullmatch(cid):
            raise ControllerRefusal("original helper create identity not acknowledged")
        install(
            d / "original.json",
            {
                "container_id": cid,
                "image": image,
                "name": name,
                "request_sha256": _hash(request),
            },
        )
        self._inspect_helper(d, request, created_only=True)
        self._effect(
            d,
            "start",
            ["start", "--attach", cid],
            action_id=action_id,
            authority=authority,
            timeout=130,
        )
        return self._inspect_helper(d, request)

    def _inspect_helper(self, directory, request, *, created_only=False, allow_failed_closed=False):
        original = self._read(directory / "original.json")
        if set(original) != {
            "container_id",
            "image",
            "name",
            "request_sha256",
        } or not HEX.fullmatch(original["container_id"]):
            raise ControllerRefusal("original helper identity record invalid")
        raw = self.command(
            "inspect",
            "--format",
            '{"Id":{{json .Id}},"Image":{{json .Image}},"Name":{{json .Name}},"State":{{json .State}},"RestartCount":{{json .RestartCount}},"HostConfig":{{json .HostConfig}},"Mounts":{{json .Mounts}},"Labels":{{json .Config.Labels}},"Entrypoint":{{json .Config.Entrypoint}},"Cmd":{{json .Config.Cmd}},"User":{{json .Config.User}},"Healthcheck":{{json .Config.Healthcheck}}}',
            original["container_id"],
            timeout=15,
        )
        row = json.loads(raw)
        s = row["State"]
        p = row["HostConfig"]
        if (
            row["Id"] != original["container_id"]
            or row["Image"] != original["image"]
            or row["Name"] != "/" + original["name"]
            or row["Labels"].get("marginalia.household.action") != request["action_id"]
            or row["Labels"].get("marginalia.household.phase") != request["phase"]
        ):
            raise ControllerRefusal("original helper identity differs")
        if created_only:
            if (
                s.get("Status") != "created"
                or s.get("Running") is not False
                or type(s.get("Pid")) is not int
                or s["Pid"] != 0
                or not s.get("StartedAt", "").startswith("0001")
            ):
                raise ControllerRefusal("helper not original never-started creation")
        elif (
            s.get("Running") is not False
            or s.get("Status") != "exited"
            or type(s.get("Pid")) is not int
            or s["Pid"] != 0
            or type(s.get("ExitCode")) is not int
            or (s["ExitCode"] != 0 and not allow_failed_closed)
            or s.get("Paused") is not False
            or s.get("Restarting") is not False
            or s.get("Dead") is not False
            or s.get("StartedAt", "").startswith("0001")
            or s.get("FinishedAt", "") <= s.get("StartedAt", "")
        ):
            raise ControllerRefusal("original helper has not completed successfully")
        if (
            p.get("Memory") != 268435456
            or p.get("MemorySwap") != 268435456
            or p.get("PidsLimit") != 32
            or p.get("CapAdd")
            or p.get("Devices")
            or p.get("RestartPolicy", {}).get("MaximumRetryCount") != 0
            or set(p.get("CapDrop") or []) not in ({"ALL"}, {"CAP_ALL"})
        ):
            raise ControllerRefusal("helper resource/capability profile differs")
        if row.get("Healthcheck", {}).get("Test") != ["NONE"]:
            raise ControllerRefusal("helper inherited healthcheck not disabled")
        if (
            row.get("User") != "0:0"
            or p.get("Tmpfs") != {"/tmp": "rw,nosuid,size=32m"}
            or p.get("SecurityOpt") != ["no-new-privileges"]
        ):
            raise ControllerRefusal("helper user/tmpfs/no-new-privileges correspondence differs")
        if row.get("Entrypoint") != ["/usr/bin/timeout"] or row.get("Cmd") != [
            "--signal=TERM",
            "--kill-after=2s",
            "120s",
            "/usr/local/bin/python",
            "-m",
            "gov_webui.household_helper",
        ]:
            raise ControllerRefusal("helper original fixed command differs")
        if (
            p.get("PidMode") != ""
            or p.get("Privileged") is not False
            or p.get("ReadonlyRootfs") is not True
            or p.get("NetworkMode") != "none"
            or p.get("RestartPolicy", {}).get("Name") not in {"", "no"}
            or row["RestartCount"] != 0
        ):
            raise ControllerRefusal("helper outside original private bounded runtime")
        intent = self._read(directory / "create-intent.json")
        if (
            set(intent)
            != {
                "schema",
                "action_id",
                "authority_sha256",
                "target_profile_digest",
                "argv",
            }
            or intent["schema"] != "marginalia.household-original-effect/v1"
            or intent["action_id"] != request["action_id"]
            or intent["authority_sha256"] != request["authority_sha256"]
            or intent["target_profile_digest"] != request["target_profile_digest"]
        ):
            raise ControllerRefusal("helper create intent bindings differ")
        ack = self._read(directory / "create-ack.json")
        expected_ack = {
            "intent_sha256": _hash(intent),
            "stdout_sha256": "sha256:"
            + hashlib.sha256((original["container_id"] + "\n").encode()).hexdigest(),
        }
        if ack != expected_ack:
            raise ControllerRefusal("original helper create ACK correspondence differs")
        argv = intent["argv"]
        expected = {}
        for i, arg in enumerate(argv):
            if arg == "--mount":
                parts = dict(
                    x.split("=", 1) if "=" in x else (x, "") for x in argv[i + 1].split(",")
                )
                expected[parts["target"]] = parts
        if len(row["Mounts"]) != len(expected) or {x["Destination"] for x in row["Mounts"]} != set(
            expected
        ):
            raise ControllerRefusal("helper mount set differs")
        for mount in row["Mounts"]:
            wanted = expected[mount["Destination"]]
            if (
                mount["Type"] != wanted["type"]
                or mount["RW"] is not ("readonly" not in wanted)
                or (mount.get("Name") if wanted["type"] == "volume" else mount["Source"])
                != wanted["source"]
            ):
                raise ControllerRefusal("helper complete mount correspondence differs")
        if created_only:
            return {"original": original, "profile_checked": True}
        start = self._read(directory / "start-intent.json")
        expected_start = {
            "schema": "marginalia.household-original-effect/v1",
            "action_id": request["action_id"],
            "authority_sha256": request["authority_sha256"],
            "target_profile_digest": request["target_profile_digest"],
            "argv": ["start", "--attach", original["container_id"]],
        }
        if start != expected_start:
            raise ControllerRefusal("original helper start intent correspondence differs")
        from gov_webui.remediation_retirement import _utc
        from datetime import datetime, timezone

        self.inspector._runtime()
        events = [
            json.loads(x)
            for x in self.command(
                "events",
                "--since",
                s["StartedAt"],
                "--until",
                datetime.now(timezone.utc).isoformat(),
                "--filter",
                "container=" + original["container_id"],
                "--filter",
                "event=die",
                "--format",
                "{{json .}}",
                timeout=15,
            ).splitlines()
            if x
        ]
        if len(events) != 1:
            raise ControllerRefusal("helper original die event absent or ambiguous")
        event = events[0]
        actor = event.get("Actor", {})
        if (
            event.get("Type") != "container"
            or event.get("Action") != "die"
            or actor.get("ID") != original["container_id"]
            or actor.get("Attributes", {}).get("exitCode") != str(s["ExitCode"])
            or type(event.get("timeNano")) is not int
            or not int(_utc(s["StartedAt"]).timestamp() * 1e9)
            < event["timeNano"]
            <= int(_utc(s["FinishedAt"]).timestamp() * 1e9) + 1000000000
        ):
            raise ControllerRefusal("helper original die event correspondence differs")
        if s["ExitCode"] != 0:
            return {
                "schema": "marginalia.household-helper-failed-closed/v1",
                "container_id": original["container_id"],
                "image": original["image"],
                "request_sha256": _hash(request),
                "native_die_event_sha256": _hash(event),
                "execution_terminal": True,
                "mechanics_succeeded": False,
            }
        result = self._read(directory / "receipt" / "result.json")
        if (
            set(result)
            != {
                "schema",
                "request_sha256",
                "action_id",
                "phase",
                "target_profile_digest",
                "authority_sha256",
                "result",
            }
            or result["schema"] != "marginalia.household-helper-result/v1"
            or result["request_sha256"] != original["request_sha256"]
            or result["request_sha256"] != _hash(request)
            or any(
                result[k] != request[k]
                for k in (
                    "action_id",
                    "phase",
                    "target_profile_digest",
                    "authority_sha256",
                )
            )
        ):
            raise ControllerRefusal("original helper receipt correspondence differs")
        raw_receipt = _exact(directory / "receipt" / "result.json", maximum=1048576)
        terminal = {
            "schema": "marginalia.household-helper-terminal/v1",
            "action_id": request["action_id"],
            "phase": request["phase"],
            "receipt_sha256": "sha256:" + hashlib.sha256(raw_receipt).hexdigest(),
        }
        expected_stdout = (json.dumps(terminal, separators=(",", ":")) + "\n").encode()
        stdout = self.command("logs", original["container_id"], timeout=15)
        if stdout != expected_stdout:
            raise ControllerRefusal("original helper stdout does not bind retained full receipt")
        return result

    def _native_proof(self, result, producers):
        fields = {
            "schema",
            "source_fileset",
            "snapshot_inventory",
            "source_descriptor_sha256",
            "producer_fence_sha256",
            "source_bytes_unchanged",
        }
        if (
            not isinstance(result, dict)
            or set(result) != fields
            or result["schema"] != "marginalia.household-native-snapshot-proof/v1"
            or result["source_bytes_unchanged"] is not True
            or result["source_descriptor_sha256"] != _hash(self.profile["native_descriptor"])
            or result["producer_fence_sha256"] != producers.digest
        ):
            raise ControllerRefusal("native snapshot source/authority correspondence differs")
        source = result["source_fileset"]
        required = {
            "schema",
            "file_hashes",
            "source_file_count",
            "copied_bytes",
            "source_database_dev",
            "source_database_inode",
            "original_identity_sha256",
            "source_bytes_unchanged",
        }
        if (
            not isinstance(source, dict)
            or set(source) != required
            or source["schema"] != "marginalia.sqlite-whole-fileset/v1"
            or source["source_bytes_unchanged"] is not True
            or set(source["file_hashes"]) - {"providerd.db", "providerd.db-wal", "providerd.db-shm"}
            or "providerd.db" not in source["file_hashes"]
            or source["source_file_count"] != len(source["file_hashes"])
            or type(source["copied_bytes"]) is not int
            or not 0 < source["copied_bytes"] <= 25165824
            or any(not HEX.fullmatch(x) for x in source["file_hashes"].values())
            or not DIGEST.fullmatch(source["original_identity_sha256"])
            or any(
                type(source[k]) is not int or source[k] < 0
                for k in ("source_database_dev", "source_database_inode")
            )
        ):
            raise ControllerRefusal("native snapshot original fileset proof invalid")
        proof = NativeInventoryProof(**result["snapshot_inventory"])
        if (
            proof.producer_fence_sha256 != producers.digest
            or proof.original_provider_container_id != producers.original_provider_container_id
        ):
            raise ControllerRefusal("native snapshot query producer correspondence differs")
        return proof

    def _request(self, phase, action_id, authority, *, producers=None):
        return {
            "schema": "marginalia.household-helper-request/v1",
            "phase": phase,
            "action_id": action_id,
            "target_profile_digest": self.target.digest,
            "authority_sha256": authority,
            "maximum_bytes": self.profile["maximum_data_bytes"],
            "context_id": self.profile["context_id"],
            "native_descriptor": self.profile["native_descriptor"]
            if phase == "native-inventory"
            else None,
            "producers": producers,
        }

    def _wait_native(self, directory, action_id, authority, producers):
        # Existing isolated quiescence callable is bounded at 180 seconds.
        # Each read-only helper has the same 120-second intrinsic deadline and
        # 130-second host bound; do not start one outside the remaining budget.
        deadline = time.monotonic() + 180
        for index in range(180):
            if deadline - time.monotonic() < 130:
                raise ControllerRefusal(
                    "original provider census did not close within quiescence budget"
                )
            parent = directory / ("native-observation-" + str(index))
            parent.mkdir(mode=0o700)
            native = self._helper(
                parent,
                "native-inventory",
                self.profile["helper_image"],
                self._request(
                    "native-inventory", action_id, authority, producers=asdict(producers)
                ),
                action_id=action_id,
                authority=authority,
            )
            proof = self._native_proof(native["result"], producers)
            if proof.complete is not True:
                raise ControllerRefusal("native census is incomplete")
            if proof.reserved_count == 0:
                install(
                    directory / "native-observation.json",
                    {"directory": parent.name, "receipt_sha256": _hash(native)},
                )
                return native
            # The original provider may continue. No prepare/execute/ACK/burn is
            # permitted, and a later observation always has its own intent.
            if self._current(action_id) != authority:
                raise ControllerRefusal("current authority changed while provider remains active")
            time.sleep(1)
        raise ControllerRefusal("original native observation bound exhausted")

    def _capture_current_artifacts(self, image, source_revision):
        """Read current enrolled services; historical occurrence CIDs are absent."""
        context = self.target._execution_context
        admission = self.target.inspect_household_admission()
        rows = self.target._containers()
        role_services = {
            **self.target.data["roles"],
            "synthetic": "marginalia-synthetic",
            "backup": "marginalia-backup",
        }
        if admission["effect"]["kind"] == "deploy":
            expected = self.target.data["household"]["predecessor_artifacts"]
        else:
            deployed = context.store.action(context.descriptor["bindings"]["deployment_action_id"])
            facts = deployed["result"]["facts"]
            if deployed["state"] != "TERMINAL" or deployed["result"]["outcome"] != "succeeded":
                raise ControllerRefusal("running rollback lacks successful original deployment")
            expected = {
                s: {"image": facts["image"], "source_revision": facts["source_revision"]}
                for s in rows
            }
        result = {}
        for role, service in role_services.items():
            row, artifact = rows[service], expected[service]
            if row["running"] is not True or row["image"] != artifact["image"]:
                raise ControllerRefusal("current original role artifact or liveness differs")
            if self.target._image(row["image"])["source"] != artifact["source_revision"]:
                raise ControllerRefusal("current original source label differs")
            result[role] = {"container_id": row["id"], **artifact}
        return result

    def up(self, action_id, prepared, artifacts):
        """One separately recorded UP inside the current admitted action.

        An existing intent always requires original-effect inspection. Receipt
        absence never authorizes a second Compose invocation.
        """
        authority = self._current(action_id)
        d = self.target.state / ("household-" + action_id)
        if self._read(d / "prepared.json") != prepared or prepared["authority_sha256"] != authority:
            raise ControllerRefusal("UP lacks exact current completed preparation")
        if set(artifacts) != set(self.target.data["services"]):
            raise ControllerRefusal("UP requires the complete fixed service map")
        expected = (
            self.target.data["household"]["predecessor_artifacts"]
            if self.target._execution_context.plan.action_kind == "rollback"
            else {
                s: {"image": prepared["image"], "source_revision": prepared["source_revision"]}
                for s in self.target.data["services"]
            }
        )
        if artifacts != expected:
            raise ControllerRefusal("UP artifact map differs from current admitted action")
        originals = self._read(d / "originals.json")
        self._reinspect_retirement(d, originals, authority)
        override = d / "compose.up.json"
        install(
            override,
            {
                "services": {
                    s: {
                        "image": a["image"],
                        "pull_policy": "never",
                        "environment": {"MARGINALIA_IMAGE_REF": a["image"]},
                    }
                    for s, a in artifacts.items()
                }
            },
        )
        self._effect(
            d,
            "up",
            [
                *self.target._base(),
                "-f",
                str(override),
                "up",
                "-d",
                "--no-build",
                "--pull",
                "never",
                *self.target.data["services"],
            ],
            action_id=action_id,
            authority=authority,
            timeout=180,
        )
        install(
            d / "up-completed.json",
            {"action_id": action_id, "preparation_sha256": _hash(prepared), "artifacts": artifacts},
        )
        return {"execution_terminal": True, "deployment_completed": True}

    def inspect_up(self, action_id):
        """Observe original UP; no new Compose or initializer operation."""
        authority = self._current(action_id, inspection=True)
        d = self.target.state / ("household-" + action_id)
        original = self._read(d / "intent.json")
        prepared = self._read(d / "prepared.json")
        if (
            prepared["authority_sha256"] != authority
            or prepared["mechanics_profile_digest"] != self.profile_digest
        ):
            raise ControllerRefusal("original UP preparation correspondence differs")
        from gov_webui.remediation_process import execution_closed

        execution = self._bind_execution(action_id, original["original_execution"])
        if (
            execution_closed(
                execution["record"], execution["record"]["plan_identity"], execution["dispatch"]
            )
            is not True
        ):
            raise ControllerRefusal("original UP executor is not closed")
        intent = self._read(d / "up-intent.json")
        override = self._read(d / "compose.up.json")
        if intent != {
            "schema": "marginalia.household-original-effect/v1",
            "action_id": action_id,
            "authority_sha256": authority,
            "target_profile_digest": self.target.digest,
            "argv": [
                *self.target._base(),
                "-f",
                str(d / "compose.up.json"),
                "up",
                "-d",
                "--no-build",
                "--pull",
                "never",
                *self.target.data["services"],
            ],
        }:
            raise ControllerRefusal("original UP intent differs")
        rollback = execution["plan"]["action_kind"] == "rollback"
        artifacts = (
            self.target.data["household"]["predecessor_artifacts"]
            if rollback
            else {
                service: {
                    "image": original["image"],
                    "source_revision": original["source_revision"],
                }
                for service in self.target.data["services"]
            }
        )
        if override != {
            "services": {
                service: {
                    "image": a["image"],
                    "pull_policy": "never",
                    "environment": {"MARGINALIA_IMAGE_REF": a["image"]},
                }
                for service, a in artifacts.items()
            }
        }:
            raise ControllerRefusal("original UP rendered artifact map differs")
        rows = self.target._containers()
        config = self.target._config()
        old = self._read(d / "originals.json")
        old_ids = {v["container_id"] for v in old.values()}
        services = {
            **self.target.data["roles"],
            "synthetic": "marginalia-synthetic",
            "backup": "marginalia-backup",
        }
        for role, service in services.items():
            row = rows[service]
            artifact = artifacts[service]
            current = self.inspector.inspect_live(
                row["id"], restart=config["services"][service].get("restart", "no")
            )
            if (
                row["id"] in old_ids
                or row["image"] != artifact["image"]
                or row["running"] is not True
                or self.target._image(row["image"])["source"] != artifact["source_revision"]
                or _hash(current["profile"])
                != self.target.data["household"]["service_profiles"][service]
            ):
                raise ControllerRefusal("original UP resulting service generation differs")
        if self.target.inspect() != {
            "image": original["image"],
            "source_revision": original["source_revision"],
            "ready": True,
        }:
            raise ControllerRefusal("original UP identity/readiness differs")
        return {
            "schema": "marginalia.household-observed-up/v1",
            "action_id": action_id,
            "image": original["image"],
            "source_revision": original["source_revision"],
            "target_id": self.target.data["id"],
            "target_profile_digest": self.target.digest,
            "preparation_sha256": _hash(prepared),
            "up_intent_sha256": _hash(intent),
            "services_sha256": _hash(rows),
            "execution_terminal": True,
            "deployment_completed": True,
        }

    def prepare(self, action_id, image, source_revision, *, original_execution):
        """Original one-shot stop/census/copy/init. No UP/verify/rollback here."""
        if not DIGEST.fullmatch(image) or not re.fullmatch(r"[0-9a-f]{40}", source_revision):
            raise ControllerRefusal("candidate artifact identity invalid")
        authority = self._current(action_id)
        d = self.target.state / ("household-" + action_id)
        if d.exists():
            raise ControllerRefusal("original household operation exists; inspect only")
        d.mkdir(mode=0o700)
        install(
            d / "intent.json",
            {
                "action_id": action_id,
                "image": image,
                "source_revision": source_revision,
                "authority_sha256": authority,
                "mechanics_profile_digest": self.profile_digest,
                "original_execution": self._bind_execution(action_id, original_execution),
            },
        )
        self._create_cut()
        current_originals = self._capture_current_artifacts(image, source_revision)
        install(d / "current-artifacts.json", current_originals)
        originals = {}
        for role in ROLES:
            old = current_originals[role]
            self._effect(
                d,
                "restart-" + role,
                ["update", "--restart=no", old["container_id"]],
                action_id=action_id,
                authority=authority,
            )
            service = {
                **self.target.data["roles"],
                "synthetic": "marginalia-synthetic",
                "backup": "marginalia-backup",
            }[role]
            originals[role] = self.inspector.capture_original(
                role=role,
                **old,
                runtime_profile_sha256=self.target.data["household"]["service_profiles"][service],
                caller_and_owner_fence_sha256=authority,
            )
        install(d / "originals.json", originals)
        transition = FenceTransition(
            {r: v["container_id"] for r, v in originals.items()}, authority
        )
        # Both request creators (ordinary adapter and durable internal creation)
        # run in web's namespace. Synthetic only calls web HTTP; generation does
        # not create logical requests. Close ingress before baseline capture,
        # so an input admitted just before STOP is included, never erased.
        self._stop(d, "web", originals["web"], transition, action_id, authority)
        before = self._helper(
            d,
            "input-before",
            self.profile["helper_image"],
            self._request("input-before", action_id, authority),
            action_id=action_id,
            authority=authority,
        )
        for role in ("synthetic", "generation"):
            self._stop(d, role, originals[role], transition, action_id, authority)
        after = self._helper(
            d,
            "input-after",
            self.profile["helper_image"],
            self._request("input-after", action_id, authority),
            action_id=action_id,
            authority=authority,
        )
        producers = transition.bind_preserved_queue(
            before["result"]["input_custody_sha256"],
            after["result"]["input_custody_sha256"],
        )
        native = self._wait_native(d, action_id, authority, producers)
        transition.observe_native(self._native_proof(native["result"], transition.producers))
        install(d / "native-receipt.json", native)
        for role in ("provider", "backup"):
            self._stop(d, role, originals[role], transition, action_id, authority)
        install(
            d / "retirement-ready.json",
            {
                "schema": "marginalia.household-original-retirement/v1",
                "action_id": action_id,
                "authority_sha256": authority,
                "stopped_containers": {r: asdict(transition.stopped[r]) for r in ROLES},
                "producers": asdict(transition.producers),
                "native_inventory": asdict(transition.inventory),
                "native_source_snapshot_proof_sha256": _hash(native["result"]),
            },
        )
        return self._complete_preparation(
            d, transition, action_id, authority, image, source_revision
        )

    def _complete_preparation(self, d, transition, action_id, authority, image, source_revision):
        originals = self._read(d / "originals.json")
        cut = self._helper(
            d,
            "capture-cut",
            self.profile["helper_image"],
            self._request("capture-cut", action_id, authority),
            action_id=action_id,
            authority=authority,
        )
        candidate = self._helper(
            d,
            "candidate-init",
            image,
            self._request("candidate-init", action_id, authority),
            action_id=action_id,
            authority=authority,
        )
        predecessors = {}
        artifacts = sorted(
            {
                (a["image"], a["source_revision"])
                for a in self.target.data["household"]["predecessor_artifacts"].values()
            }
        )
        for index, (prior_image, prior_source) in enumerate(artifacts):
            parent = d / ("predecessor-" + str(index))
            parent.mkdir(mode=0o700)
            predecessors[prior_image] = self._helper(
                parent,
                "predecessor-init",
                prior_image,
                self._request("predecessor-init", action_id, authority),
                action_id=action_id,
                authority=authority,
            )
        predecessor = next(iter(predecessors.values()))
        c = cut["result"]
        a = candidate["result"]
        b = predecessor["result"]
        if (
            c["complete_durable_correspondence"] is not True
            or a["no_durable_change"] is not True
            or any(p["result"]["no_durable_change"] is not True for p in predecessors.values())
            or any(
                x["tree_sha256"] != c["app"]["tree_sha256"]
                for x in (
                    a["before"],
                    a["after"],
                    *(
                        x
                        for p in predecessors.values()
                        for x in (p["result"]["before"], p["result"]["after"])
                    ),
                )
            )
        ):
            raise ControllerRefusal(
                "actual candidate/predecessor no-op state correspondence differs"
            )
        proof = transition.replacement_proof(
            current_schema=c["app"]["sqlite_schema_sha256"],
            candidate_schema=a["after"]["sqlite_schema_sha256"],
            predecessor_schema=b["after"]["sqlite_schema_sha256"],
            current_layout=c["app"]["layout_sha256"],
            candidate_layout=a["after"]["layout_sha256"],
            predecessor_layout=b["after"]["layout_sha256"],
            data_custody_before=c["app"]["tree_sha256"],
            data_custody_after=a["after"]["tree_sha256"],
        )
        if self._current(action_id) != authority:
            raise ControllerRefusal("authority changed before replacement proof")
        # Reinspect every retained original, preventing any restart between copy
        # and publication. Namespace proof and native outcome proof stay distinct.
        self._reinspect_retirement(d, originals, authority)
        result = {
            "schema": "marginalia.household-prepared-replacement/v1",
            "action_id": action_id,
            "image": image,
            "source_revision": source_revision,
            "mechanics_profile_digest": self.profile_digest,
            "authority_sha256": authority,
            "replacement": proof,
            "current_cut_receipt_sha256": _hash(cut),
            "native_snapshot_receipt_sha256": _hash(self._read(d / "native-receipt.json")),
            "candidate_init_receipt_sha256": _hash(candidate),
            "predecessor_init_receipts": {key: _hash(value) for key, value in predecessors.items()},
            "up_intent_absent": True,
        }
        install(d / "prepared.json", result)
        return result

    def _reinspect_retirement(self, directory, originals, authority):
        retained = directory / "retained-original.json"
        if retained.exists():
            binding = self._read(retained)
            if _hash(self.inspect(binding["action_id"])) != binding["prefix_sha256"]:
                raise ControllerRefusal("original stopped prefix changed before UP")
            self._current(directory.name.removeprefix("household-"))
        else:
            for role in ROLES:
                self._reinspect_stop(directory, role, originals[role], authority)

    def prepare_from_closed(
        self, action_id, image, source_revision, *, original_execution, original_action_id
    ):
        """Fresh rollback cut/init from the exact retired old deployment.

        No old STOP, provider call, copy or initializer is replayed. The old
        terminal prefix remains evidence; the rollback owns new cut/init/UP.
        """
        authority = self._current(action_id)
        if self.target._execution_context.plan.action_kind != "rollback":
            raise ControllerRefusal("retained stopped preparation requires rollback")
        old = self.inspect(original_action_id)
        if old["all_original_services_retired"] is not True or old["up_intent_absent"] is not True:
            raise ControllerRefusal("rollback lacks exact all-stopped original prefix")
        original_dir = self.target.state / ("household-" + original_action_id)
        old_authority = self._current(original_action_id, inspection=True)
        transition, native, retirement = self._retired_transition(
            original_dir, original_action_id, old_authority
        )
        self._current(action_id)
        d = self.target.state / ("household-" + action_id)
        d.mkdir(mode=0o700)
        install(
            d / "intent.json",
            {
                "action_id": action_id,
                "image": image,
                "source_revision": source_revision,
                "authority_sha256": authority,
                "mechanics_profile_digest": self.profile_digest,
                "original_execution": self._bind_execution(action_id, original_execution),
            },
        )
        install(
            d / "retained-original.json",
            {"action_id": original_action_id, "prefix_sha256": _hash(old)},
        )
        install(d / "originals.json", self._read(original_dir / "originals.json"))
        install(d / "native-receipt.json", native)
        self._create_cut()
        return self._complete_preparation(
            d, transition, action_id, authority, image, source_revision
        )

    def _stop(self, d, role, capture, transition, action_id, authority):
        args = ["stop", "--timeout", "20", capture["container_id"]]
        self._effect(
            d,
            "stop-" + role,
            args,
            action_id=action_id,
            authority=authority,
            timeout=30,
        )
        current = self._reinspect_stop(d, role, capture, authority)
        install(d / (role + "-retired.json"), asdict(current))
        transition.observe_stopped(current)

    def _reinspect_stop(self, d, role, capture, authority):
        intent = self._read(d / ("stop-" + role + "-intent.json"))
        expected = {
            "schema": "marginalia.household-original-effect/v1",
            "action_id": d.name.removeprefix("household-"),
            "authority_sha256": authority,
            "target_profile_digest": self.target.digest,
            "argv": ["stop", "--timeout", "20", capture["container_id"]],
        }
        if intent != expected:
            raise ControllerRefusal("original stop intent correspondence differs")
        return self.inspector.inspect_original_stop(
            capture,
            original_stop_intent_sha256=_hash(intent),
            caller_and_owner_fence_sha256=authority,
        )

    @staticmethod
    def _bind_execution(action_id, value):
        from gov_webui.remediation_boundaries import RemediationActionPlan, PLAN_SCHEMA

        if not isinstance(value, dict) or set(value) != {"plan", "dispatch", "record"}:
            raise ControllerRefusal("original C1 execution binding missing")
        plan = RemediationActionPlan.from_dict(value["plan"])
        dispatch = value["dispatch"]
        record = value["record"]
        if (
            plan.action_id != action_id
            or plan.action_kind not in {"deploy", "rollback"}
            or set(dispatch) != {"attempt", "marker", "work_schema", "work", "subject", "scope"}
            or dispatch["work_schema"] != PLAN_SCHEMA
            or dispatch["work"] != plan.identity
            or dispatch["subject"] != plan.subject
            or dispatch["scope"] != plan.scope
            or record.get("plan_identity") != plan.identity
            or record.get("dispatch") != dispatch
        ):
            raise ControllerRefusal("original C1 execution correspondence differs")
        return value

    def _bind_terminal_prefix(self, action_id, proof):
        admission = self.target.inspect_household_admission(
            inspection=True, original_action_id=action_id
        )
        observed = admission.get("observed_terminal_prefix")
        if observed is not None and canonical(observed) != canonical(proof):
            raise ControllerRefusal(
                "reconstructed original prefix differs from terminal registry receipt"
            )
        return proof

    def _retired_transition(self, d, action_id, authority):
        retained = d / "retained-original.json"
        if retained.exists():
            binding = self._read(retained)
            old_id = binding["action_id"]
            old = self.inspect(old_id)
            if _hash(old) != binding["prefix_sha256"]:
                raise ControllerRefusal("retained original prefix changed")
            old_authority = self._current(old_id, inspection=True)
            value = self._retired_transition(
                self.target.state / ("household-" + old_id), old_id, old_authority
            )
            self._current(action_id, inspection=True)
            return value
        originals = self._read(d / "originals.json")
        transition = FenceTransition(
            {r: v["container_id"] for r, v in originals.items()}, authority
        )
        for role in ("web", "synthetic", "generation"):
            transition.observe_stopped(self._reinspect_stop(d, role, originals[role], authority))
        before = self._inspect_helper(
            d / "input-before", self._read(d / "input-before" / "request.json")
        )
        after = self._inspect_helper(
            d / "input-after", self._read(d / "input-after" / "request.json")
        )
        transition.bind_preserved_queue(
            before["result"]["input_custody_sha256"],
            after["result"]["input_custody_sha256"],
        )
        observation = self._read(d / "native-observation.json")
        if set(observation) != {"directory", "receipt_sha256"} or not re.fullmatch(
            r"native-observation-[0-9]{1,3}", observation["directory"]
        ):
            raise ControllerRefusal("original native observation binding invalid")
        native_directory = d / observation["directory"] / "native-inventory"
        for parent in d.glob("native-observation-*"):
            if not re.fullmatch(r"native-observation-[0-9]{1,3}", parent.name):
                raise ControllerRefusal("unknown native observation custody")
            previous = parent / "native-inventory"
            self._inspect_helper(previous, self._read(previous / "request.json"))
        native = self._inspect_helper(
            native_directory, self._read(native_directory / "request.json")
        )
        if _hash(native) != observation["receipt_sha256"]:
            raise ControllerRefusal("original native observation receipt differs")
        transition.observe_native(self._native_proof(native["result"], transition.producers))
        for role in ("provider", "backup"):
            transition.observe_stopped(self._reinspect_stop(d, role, originals[role], authority))
        retirement = {
            "schema": "marginalia.household-original-retirement/v1",
            "action_id": action_id,
            "authority_sha256": authority,
            "stopped_containers": {r: asdict(transition.stopped[r]) for r in ROLES},
            "producers": asdict(transition.producers),
            "native_inventory": asdict(transition.inventory),
            "native_source_snapshot_proof_sha256": _hash(native["result"]),
        }
        return transition, native, retirement

    def inspect(self, action_id):
        """Read original receipts only. Never resume effects under a new owner.

        Original C1 plan/dispatch/process capture is retained before effects.
        Its actual current group/namespace closure is re-observed here. Owner
        loss permits local observation, never a second stop/create/start/init.
        """
        authority = self._current(action_id, inspection=True)
        d = self.target.state / ("household-" + action_id)
        intent = self._read(d / "intent.json")
        if (
            intent["authority_sha256"] != authority
            or intent["mechanics_profile_digest"] != self.profile_digest
        ):
            raise ControllerRefusal("original household policy/action authority changed")
        if (d / "up-intent.json").exists():
            raise ControllerRefusal("UP must use its separate original effect reconciliation")
        from gov_webui.remediation_process import execution_closed

        original = self._bind_execution(action_id, intent["original_execution"])
        if (
            execution_closed(
                original["record"],
                original["record"]["plan_identity"],
                original["dispatch"],
            )
            is not True
        ):
            raise ControllerRefusal("original local execution is not proven closed")
        transition, native, retirement = self._retired_transition(d, action_id, authority)
        # Every intended helper must be proven closed. A missing create ACK or
        # active start remains unknown; absence/lease expiry is no closure proof.
        prior_phases = [p / "predecessor-init" for p in sorted(d.glob("predecessor-*"))]
        for phase in [d / "capture-cut", d / "candidate-init", *prior_phases]:
            if phase.exists():
                self._inspect_helper(
                    phase,
                    self._read(phase / "request.json"),
                    allow_failed_closed=True,
                )
        if (d / "prepared.json").exists():
            completed = {}
            for phase in ("capture-cut", "candidate-init"):
                completed[phase] = self._inspect_helper(
                    d / phase, self._read(d / phase / "request.json")
                )
            expected_images = sorted(
                {
                    v["image"]
                    for v in self.target.data["household"]["predecessor_artifacts"].values()
                }
            )
            if len(prior_phases) != len(expected_images):
                raise ControllerRefusal("distinct predecessor initializer custody missing")
            predecessors = {}
            for phase, expected_image in zip(prior_phases, expected_images):
                result = self._inspect_helper(phase, self._read(phase / "request.json"))
                if self._read(phase / "original.json")["image"] != expected_image:
                    raise ControllerRefusal("predecessor initializer artifact changed")
                predecessors[expected_image] = result
            completed["predecessor-init"] = next(iter(predecessors.values()))
            c = completed["capture-cut"]["result"]
            a = completed["candidate-init"]["result"]
            b = completed["predecessor-init"]["result"]
            if (
                c["complete_durable_correspondence"] is not True
                or a["no_durable_change"] is not True
                or any(p["result"]["no_durable_change"] is not True for p in predecessors.values())
                or any(
                    x["tree_sha256"] != c["app"]["tree_sha256"]
                    for x in (
                        a["before"],
                        a["after"],
                        *(
                            x
                            for p in predecessors.values()
                            for x in (p["result"]["before"], p["result"]["after"])
                        ),
                    )
                )
            ):
                raise ControllerRefusal("retained preparation no-op correspondence differs")
            replacement = transition.replacement_proof(
                current_schema=c["app"]["sqlite_schema_sha256"],
                candidate_schema=a["after"]["sqlite_schema_sha256"],
                predecessor_schema=b["after"]["sqlite_schema_sha256"],
                current_layout=c["app"]["layout_sha256"],
                candidate_layout=a["after"]["layout_sha256"],
                predecessor_layout=b["after"]["layout_sha256"],
                data_custody_before=c["app"]["tree_sha256"],
                data_custody_after=a["after"]["tree_sha256"],
            )
            prepared = self._read(d / "prepared.json")
            if (
                prepared["authority_sha256"] != authority
                or prepared["action_id"] != action_id
                or prepared["mechanics_profile_digest"] != self.profile_digest
                or prepared["native_snapshot_receipt_sha256"] != _hash(native)
                or canonical(prepared["replacement"]) != canonical(replacement)
                or prepared["current_cut_receipt_sha256"] != _hash(completed["capture-cut"])
                or prepared["candidate_init_receipt_sha256"] != _hash(completed["candidate-init"])
                or prepared["predecessor_init_receipts"]
                != {key: _hash(value) for key, value in predecessors.items()}
            ):
                raise ControllerRefusal("original prepared replacement receipt differs")
            return self._bind_terminal_prefix(
                action_id,
                {
                    "schema": "marginalia.household-closed-stop-prefix/v1",
                    "action_id": action_id,
                    "image": intent["image"],
                    "source_revision": intent["source_revision"],
                    "target_id": self.target.data["id"],
                    "target_profile_digest": self.target.digest,
                    "replacement_proof_digest": _hash(prepared["replacement"]),
                    "up_intent_absent": True,
                    "all_original_services_retired": True,
                    "native_execution_terminal": True,
                    "execution_terminal": True,
                },
            )
        # This interval has retired all originals but no completed replacement
        # proof. Keep it typed separately; rollback must authorize its OWN cut,
        # constructors and UP, never continue this deployment's old effects.
        return self._bind_terminal_prefix(
            action_id,
            {
                "schema": "marginalia.household-closed-stop-prefix/v2",
                "action_id": action_id,
                "image": intent["image"],
                "source_revision": intent["source_revision"],
                "target_id": self.target.data["id"],
                "target_profile_digest": self.target.digest,
                "retirement_proof_digest": _hash(retirement),
                "native_inventory_sha256": _hash(native["result"]),
                "original_operation_digest": _hash(intent),
                "preparation_complete": False,
                "up_intent_absent": True,
                "all_original_services_retired": True,
                "native_execution_terminal": True,
                "execution_terminal": True,
            },
        )
