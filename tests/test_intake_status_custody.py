"""External intake publication: process exclusion, custody, CLI and failure controls."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from gov_webui.backup_store import WorkspaceBackupManager
from gov_webui.library_store import LibraryStore
from gov_webui.writer_lock import WriterLock


def fingerprint(root):
    return {
        str(path.relative_to(root)): (
            path.lstat().st_mode,
            os.readlink(path) if path.is_symlink() else None,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
        for path in (root, *root.rglob("*"))
    }


@pytest.mark.parametrize("entry", ["cycle", "main_once"])
@pytest.mark.parametrize("layout", ["substitution", "external", "captured", "inspect_only"])
def test_intake_status_cannot_publish_under_exclusive_root(tmp_path, entry, layout):
    root = tmp_path / "data"
    lock = WriterLock(root, create=True)
    library = LibraryStore(
        root / ".marginalia/shared/library.json", default_context_id="project", writer_lock=lock
    )
    captured = root / ".marginalia/contexts/project/marginalia/intake-status"
    captured.mkdir(parents=True, mode=0o700)
    external = tmp_path / "recovery-status"
    external.mkdir(mode=0o700)
    output = captured if layout == "captured" else external
    reports = tmp_path / "reports"
    reports.mkdir()
    incident_id = "incident-" + "a" * 32
    report = {
        "schema": "marginalia.incident/v1",
        "incident_id": incident_id,
        "project_id": "project",
        "source": {"session_id": "fixture-session", "occurrence_id": "fixture-occurrence"},
        "created_at": "2026-11-04T00:00:00+00:00",
    }
    report["envelope_sha256"] = hashlib.sha256(
        json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    (reports / (incident_id + ".json")).write_text(json.dumps(report))
    config = tmp_path / "intake.json"
    config.write_text(
        json.dumps(
            {
                "schema": "marginalia.remediation-intake/v1",
                "reports": [
                    {"project_id": "project", "path": str(reports), "status_path": str(output)}
                ],
                "poll_seconds": 5,
                "max_reports_per_scan": 32,
            }
        )
    )
    config.chmod(0o600)
    program = r"""
import contextlib, io, json, os, sys, tempfile
from pathlib import Path
from gov_webui import remediation_intake as intake_module
config, output, captured, root = map(Path, sys.argv[1:5])
entry, layout = sys.argv[5:]
observations = {"substituted": False, "captured_staging": False}
path_stat, mkstemp, read_bounded, opened = Path.stat, tempfile.mkstemp, intake_module.read_bounded, os.open
def record_missing_target(path, *args, **kwargs):
    try:
        return read_bounded(path, *args, **kwargs)
    except FileNotFoundError:
        if path.parent == output:
            observations["missing_target"] = True
        raise
intake_module.read_bounded = record_missing_target
def after_output_validation(path, *args, **kwargs):
    result = path_stat(path, *args, **kwargs)
    if path == output and layout == "substitution" and observations.get("missing_target") and not observations["substituted"]:
        output.rename(output.with_name("retained-status-directory"))
        output.symlink_to(captured, target_is_directory=True)
        observations["substituted"] = True
    return result
def observe_staging(*args, **kwargs):
    result = mkstemp(*args, **kwargs)
    observations["captured_staging"] |= Path(result[1]).resolve().is_relative_to(root)
    return result
Path.stat = after_output_validation
def after_parent_open(path, flags, *args, **kwargs):
    descriptor = opened(path, flags, *args, **kwargs)
    if layout == "substitution" and flags & os.O_DIRECTORY and not observations["substituted"]:
        actual = Path("/proc/self/fd") / str(descriptor)
        if actual.resolve() == output:
            output.rename(output.with_name("retained-status-directory"))
            output.symlink_to(captured, target_is_directory=True)
            observations["substituted"] = True
    return descriptor
os.open = after_parent_open
tempfile.mkstemp = observe_staging
try:
    if entry == "cycle":
        result = intake_module.RemediationIntake(config).cycle(inspect_only=layout == "inspect_only")
    else:
        sys.argv = ["remediation-intake", "status" if layout == "inspect_only" else "once", "--config", str(config)]
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            assert intake_module.main() == 0
        result = json.loads(stream.getvalue())
    observations["reports"] = len(result["reports"])
    observations["errors"] = len(result["errors"])
except Exception as error:
    observations["error_type"] = type(error).__name__
    print(json.dumps(observations, sort_keys=True))
    raise SystemExit(1)
print(json.dumps(observations, sort_keys=True))
"""
    with lock.exclusive():
        before = fingerprint(root)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                program,
                str(config),
                str(output),
                str(captured),
                str(root),
                entry,
                layout,
            ],
            env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
            text=True,
            capture_output=True,
            timeout=10,
        )
        observations = json.loads(result.stdout)
        after = fingerprint(root)
        observations["captured_tree_changed"] = after != before
        if layout == "substitution":
            assert observations["substituted"], observations
        if layout == "substitution" and (captured / (incident_id + ".json")).exists():
            manager = WorkspaceBackupManager(
                data_root=root, backup_root=tmp_path / "backups", default_context_id="project"
            )
            entries = manager._collect(library.snapshot().default_workspace_id)
            member = "payload/contexts/project/marginalia/intake-status/" + incident_id + ".json"
            assert member in entries
            projection = json.loads(entries[member])
            assert projection["schema"] == "marginalia.incident-intake-status/v1"
            assert projection["status"] == "needs_review"
            observations["published_in_actual_capture"] = True
        if layout in {"external", "inspect_only"}:
            assert result.returncode == 0, observations
            assert observations["reports"] == 1 and observations["errors"] == 0
            assert (external / (incident_id + ".json")).exists() == (layout == "external")
        else:
            assert result.returncode != 0 or observations.get("errors", 0) > 0, (
                f"{entry} published intake status under independent exclusive root ownership: {observations}"
            )
        assert observations["captured_staging"] is False, observations
        assert after == before, "intake publication changed captured tree under exclusive ownership"


@pytest.fixture
def status_case(tmp_path, monkeypatch):
    from test_remediation_intake import enrolled

    captured = tmp_path / "data"
    captured.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    store, report, config = enrolled(tmp_path)
    intake = __import__(
        "gov_webui.remediation_intake", fromlist=["RemediationIntake"]
    ).RemediationIntake(config)
    output = store.root / "status"
    target = output / (report["incident_id"] + ".json")
    return intake, output, target, captured


def assert_report_refused(result, incident_id):
    assert result["reports"] == []
    assert result["errors"] == [
        {
            "project_id": "project-one",
            "incident_id": incident_id,
            "reason": "intake_requires_review",
        }
    ]
    assert "private testimony" not in json.dumps(result)


@pytest.mark.parametrize(
    "shape",
    [
        "mode",
        "owner",
        "hardlink",
        "symlink",
        "dangling",
        "directory",
        "fifo",
        "conflict",
        "bad_time",
    ],
)
def test_unsafe_existing_status_refuses_without_replacement(status_case, tmp_path, shape):
    intake, output, target, captured = status_case
    assert intake.cycle()["errors"] == []
    if shape == "mode":
        target.chmod(0o644)
    elif shape == "owner":
        if os.geteuid() != 0:
            pytest.skip("ownership injection requires fixture root")
        os.chown(target, 12345, -1)
    elif shape == "hardlink":
        os.link(target, tmp_path / "held-status")
    elif shape in {"symlink", "dangling"}:
        saved = tmp_path / "saved-status"
        target.rename(saved)
        target.symlink_to(saved if shape == "symlink" else tmp_path / "absent-status")
    elif shape in {"directory", "fifo"}:
        target.unlink()
        target.mkdir() if shape == "directory" else os.mkfifo(target)
    else:
        value = json.loads(target.read_text())
        value["status" if shape == "conflict" else "updated_at"] = "invalid"
        target.write_text(json.dumps(value))
    # Do not follow FIFOs while fingerprinting the refusal oracle.
    before = (target.lstat(), target.read_bytes() if target.is_file() else None)
    result = intake.cycle()
    assert_report_refused(result, target.stem)
    after = target.lstat()
    assert (after.st_ino, after.st_mode, after.st_uid, after.st_nlink) == (
        before[0].st_ino,
        before[0].st_mode,
        before[0].st_uid,
        before[0].st_nlink,
    )
    if before[1] is not None:
        assert target.read_bytes() == before[1]
    assert not any(p.name.startswith(".intake-") for p in output.iterdir())
    assert fingerprint(captured) == {".": (captured.lstat().st_mode, None, None)}


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("invalid", ["missing", "mode", "owner"])
def test_status_directory_must_remain_provisioned_and_safe(status_case, existing, invalid):
    intake, output, target, _ = status_case
    if existing:
        assert intake.cycle()["errors"] == []
    if invalid == "missing":
        if target.exists():
            target.unlink()
        output.rmdir()
    elif invalid == "mode":
        output.chmod(0o755)
    else:
        if os.geteuid() != 0:
            pytest.skip("ownership injection requires fixture root")
        os.chown(output, 12345, -1)
    before = fingerprint(output) if output.exists() else None
    assert_report_refused(intake.cycle(), target.stem)
    assert (fingerprint(output) if output.exists() else None) == before


def test_exact_retry_preserves_all_file_metadata_and_content(status_case, monkeypatch):
    import stat

    intake, output, target, _ = status_case
    first = intake.cycle()
    wanted = target.read_bytes()
    document = json.loads(wanted)
    assert set(document) == {
        "schema",
        "incident_id",
        "project_id",
        "report_sha256",
        "status",
        "reason",
        "updated_at",
    }
    assert document["schema"] == "marginalia.incident-intake-status/v1"
    assert document["status"] == "needs_review"
    assert document["reason"] == "automatic_repair_disabled"
    report_path = Path(intake.data["reports"][0]["path"]) / target.name
    assert document["report_sha256"] == hashlib.sha256(report_path.read_bytes()).hexdigest()
    os.utime(target, ns=(946684800000000000, target.stat().st_mtime_ns))
    before = target.stat()
    opened = os.open

    def no_staging(path, flags, *args, **kwargs):
        assert not flags & (os.O_CREAT | os.O_TRUNC)
        assert flags & os.O_TMPFILE != os.O_TMPFILE
        return opened(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_staging)
    assert intake.cycle() == first
    after = target.stat()
    signature = lambda s: (
        s.st_dev,
        s.st_ino,
        s.st_mode,
        s.st_uid,
        s.st_nlink,
        s.st_atime_ns,
        s.st_mtime_ns,
        s.st_ctime_ns,
    )
    assert signature(after) == signature(before)
    assert stat.S_IMODE(after.st_mode) == 0o600
    assert target.read_bytes() == wanted
    assert list(output.iterdir()) == [target]


@pytest.mark.parametrize("existing", [False, True])
def test_inspection_never_enters_custody_or_opens_writable_outputs(
    status_case, monkeypatch, existing
):
    from gov_webui.provisioning_custody import OutputCustody

    intake, output, _, captured = status_case
    if existing:
        intake.cycle()
    before = fingerprint(output), fingerprint(captured)

    def forbidden(*args, **kwargs):
        pytest.fail("inspection attempted output mutation/custody")

    opened = os.open

    def read_only(path, flags, *args, **kwargs):
        assert not flags & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR)
        assert flags & os.O_TMPFILE != os.O_TMPFILE
        return opened(path, flags, *args, **kwargs)

    monkeypatch.setattr(OutputCustody, "__enter__", forbidden)
    monkeypatch.setattr(os, "open", read_only)
    for name in ("mkdir", "chmod", "fchmod", "link", "unlink", "replace", "rename"):
        monkeypatch.setattr(os, name, forbidden)
    result = intake.cycle(inspect_only=True)
    assert len(result["reports"]) == 1 and result["errors"] == []
    assert (fingerprint(output), fingerprint(captured)) == before


@pytest.mark.parametrize(
    "module,operation",
    [
        ("remediation_intake", "once"),
        ("remediation_intake", "serve"),
        ("remediation_intake", "status"),
        ("remediation_worker", "intake-once"),
        ("remediation_worker", "intake-serve"),
        ("remediation_worker", "intake-status"),
    ],
)
def test_actual_cli_modes_keep_write_and_inspection_dispositions(status_case, module, operation):
    import select

    intake, _, target, captured = status_case
    lock = WriterLock(captured, create=True)
    with lock.exclusive():
        before = fingerprint(captured)
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                "gov_webui." + module,
                operation,
                "--config",
                str(intake.configuration),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        try:
            assert select.select([process.stdout], [], [], 10)[0], (
                "CLI did not produce a bounded result"
            )
            line = process.stdout.readline()
            assert line, process.stderr.read()
            result = json.loads(line)
            assert len(result["reports"]) == 1 and result["errors"] == []
            assert target.exists() == ("status" not in operation)
            assert fingerprint(captured) == before
            if "serve" not in operation:
                assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)


@pytest.mark.parametrize(
    "seam",
    ["parent_open", "stage_open", "stage_fsync", "before_link", "after_link", "directory_fsync"],
)
def test_parent_substitution_never_publishes_captured_status(status_case, monkeypatch, seam):
    import stat

    intake, output, target, captured = status_case
    destination = captured / "status"
    destination.mkdir(mode=0o700)
    retained = output.with_name("retained-external-status")
    opened, synced, linked = os.open, os.fsync, os.link
    changed = []

    def swap():
        if not changed:
            output.rename(retained)
            output.symlink_to(destination, target_is_directory=True)
            changed.append(True)

    def open_seam(path, flags, *args, **kwargs):
        descriptor = opened(path, flags, *args, **kwargs)
        if seam == "parent_open" and flags & os.O_DIRECTORY:
            if (Path("/proc/self/fd") / str(descriptor)).resolve() == output:
                swap()
        if seam == "stage_open" and flags & os.O_TMPFILE == os.O_TMPFILE:
            swap()
        return descriptor

    def fsync_seam(descriptor):
        synced(descriptor)
        metadata = os.fstat(descriptor)
        if seam == "stage_fsync" and stat.S_ISREG(metadata.st_mode):
            swap()
        if seam == "directory_fsync" and stat.S_ISDIR(metadata.st_mode) and target.exists():
            swap()

    def link_seam(*args, **kwargs):
        if seam == "before_link":
            swap()
        result = linked(*args, **kwargs)
        if seam == "after_link":
            swap()
        return result

    before = fingerprint(captured)
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_seam)
        patch.setattr(os, "fsync", fsync_seam)
        patch.setattr(os, "link", link_seam)
        assert_report_refused(intake.cycle(), target.stem)
    assert changed == [True]
    assert output.is_symlink(), "cleanup removed substituted output alias"
    assert fingerprint(captured) == before
    # A complete published external fact survives refused post-publication cleanup.
    entries = list(retained.iterdir())
    if seam in {"before_link", "after_link", "directory_fsync"}:
        assert entries == [retained / target.name]
        row = json.loads(entries[0].read_bytes())
        assert row["incident_id"] == target.stem and row["status"] == "needs_review"
    else:
        assert entries == []


def test_replaced_published_entry_is_not_deleted(status_case, monkeypatch):
    intake, output, target, _ = status_case
    saved = output / "retained-complete-status"
    linked = os.link

    def replace_after_link(*args, **kwargs):
        linked(*args, **kwargs)
        target.rename(saved)
        target.write_bytes(b"foreign replacement must survive")

    monkeypatch.setattr(os, "link", replace_after_link)
    assert_report_refused(intake.cycle(), target.stem)
    assert target.read_bytes() == b"foreign replacement must survive"
    assert json.loads(saved.read_bytes())["incident_id"] == target.stem


@pytest.mark.parametrize("kind", ["parent", "destination", "dangling", "ancestor", "descendant"])
def test_effect_helper_refuses_aliases_and_overlap_without_mutation(status_case, tmp_path, kind):
    from gov_webui.remediation_intake import _publish_status
    from gov_webui.writer_lock import WriterLockRequired

    _, output, target, captured = status_case
    destination = captured / "output"
    destination.mkdir(mode=0o700)
    if kind == "parent":
        target = tmp_path / "alias" / "status.json"
        target.parent.symlink_to(destination, target_is_directory=True)
    elif kind in {"destination", "dangling"}:
        external = captured / "existing" if kind == "destination" else captured / "absent"
        if kind == "destination":
            external.write_bytes(b"captured original")
        target.symlink_to(external)
    elif kind == "ancestor":
        target = tmp_path / "status.json"
    else:
        target = destination / "status.json"
    before = fingerprint(captured)
    with pytest.raises(WriterLockRequired):
        _publish_status(target, {})
    assert fingerprint(captured) == before
    assert not target.exists() or target.is_symlink()


def open_descriptors():
    result = {}
    for path in Path("/proc/self/fd").iterdir():
        try:
            result[int(path.name)] = os.readlink(path)
        except FileNotFoundError:
            pass
    return result


@pytest.mark.parametrize(
    "failure", ["unsupported", "dup", "retained_fstat", "write", "file_fsync", "directory_fsync"]
)
def test_ordinary_io_failures_are_secret_safe_and_close_all_descriptors(
    status_case, monkeypatch, failure
):
    import errno
    import stat

    intake, output, target, _ = status_case
    opened, duplicate, metadata, synced, fdopened = os.open, os.dup, os.fstat, os.fsync, os.fdopen
    stages, leases = [], []

    def fail_open(path, flags, *args, **kwargs):
        if flags & os.O_TMPFILE == os.O_TMPFILE and failure == "unsupported":
            raise OSError(errno.EOPNOTSUPP, "PRIVATE IO PAYLOAD")
        descriptor = opened(path, flags, *args, **kwargs)
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            stages.append(descriptor)
        return descriptor

    def fail_dup(descriptor):
        if descriptor in stages and failure == "dup":
            raise OSError(errno.EMFILE, "PRIVATE IO PAYLOAD")
        retained = duplicate(descriptor)
        if descriptor in stages:
            leases.append(retained)
        return retained

    def fail_metadata(descriptor):
        if descriptor in leases and failure == "retained_fstat":
            raise OSError(errno.EIO, "PRIVATE IO PAYLOAD")
        return metadata(descriptor)

    def fail_sync(descriptor):
        is_dir = stat.S_ISDIR(metadata(descriptor).st_mode)
        if (failure == "directory_fsync" and is_dir) or (
            failure == "file_fsync" and descriptor in stages
        ):
            raise OSError(errno.EIO, "PRIVATE IO PAYLOAD")
        return synced(descriptor)

    class FailedWriter:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, content):
            raise OSError(errno.EIO, "PRIVATE IO PAYLOAD")

    def fail_writer(descriptor, *args, **kwargs):
        if failure == "write" and descriptor in stages:
            return FailedWriter()
        return fdopened(descriptor, *args, **kwargs)

    before = open_descriptors()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail_open)
        patch.setattr(os, "dup", fail_dup)
        patch.setattr(os, "fstat", fail_metadata)
        patch.setattr(os, "fsync", fail_sync)
        patch.setattr(os, "fdopen", fail_writer)
        result = intake.cycle()
    assert_report_refused(result, target.stem)
    assert "PRIVATE" not in json.dumps(result)
    assert open_descriptors() == before
    if failure == "directory_fsync":
        assert list(output.iterdir()) == [target]
        assert json.loads(target.read_bytes())["status"] == "needs_review"
    else:
        assert list(output.iterdir()) == []


def test_anonymous_stage_tampering_cannot_publish_or_leave_a_named_stage(status_case, monkeypatch):
    from gov_webui import remediation_intake

    intake, output, target, _ = status_case
    publish = remediation_intake._publish_fact

    def replace_staged_bytes(custody, path, parent, owned, content, mode):
        os.pwrite(owned.descriptor, b"wrong bytes", 0)
        return publish(custody, path, parent, owned, content, mode)

    monkeypatch.setattr(remediation_intake, "_publish_fact", replace_staged_bytes)
    before = open_descriptors()
    assert_report_refused(intake.cycle(), target.stem)
    assert list(output.iterdir()) == []
    assert open_descriptors() == before


def test_concurrent_valid_winner_is_retained_without_replacement(status_case, monkeypatch):
    intake, _, target, _ = status_case
    linked = os.link
    winner = []

    def publish_competitor_first(*args, **kwargs):
        source = Path(args[0])
        row = json.loads(source.read_bytes())
        row["updated_at"] = "2026-01-01T00:00:00+00:00"
        target.write_text(json.dumps(row, sort_keys=True) + "\n")
        target.chmod(0o600)
        winner.append(target.stat())
        return linked(*args, **kwargs)

    monkeypatch.setattr(os, "link", publish_competitor_first)
    result = intake.cycle()
    assert result["errors"] == []
    assert result["reports"][0]["updated_at"] == "2026-01-01T00:00:00+00:00"
    assert target.stat().st_ino == winner[0].st_ino


def test_missing_report_root_is_not_recreated(status_case):
    intake, output, _, _ = status_case
    reports = Path(intake.data["reports"][0]["path"])
    for path in reports.iterdir():
        path.unlink()
    reports.rmdir()
    before = fingerprint(output)
    assert intake.cycle()["reports"] == []
    assert not reports.exists()
    assert fingerprint(output) == before


@pytest.mark.parametrize("change", ["content", "inode", "root_mode"])
def test_identical_retry_revalidates_after_sync(status_case, monkeypatch, change):
    from gov_webui import remediation_intake
    import stat

    intake, output, target, _ = status_case
    assert intake.cycle()["errors"] == []
    original = target.read_bytes()
    synced = os.fsync
    changed = []

    def change_during_sync(descriptor):
        synced(descriptor)
        if stat.S_ISREG(os.fstat(descriptor).st_mode) and not changed:
            if change == "content":
                target.write_bytes(original.replace(b"needs_review", b"other_status"))
            elif change == "inode":
                target.rename(output / "retained-original")
                target.write_bytes(original)
                target.chmod(0o600)
            else:
                output.chmod(0o755)
            changed.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", change_during_sync)
        if change == "content":
            # Metadata alone cannot establish byte stability (same-tick writes).
            patch.setattr(remediation_intake, "_fact_signature", lambda metadata: ())
        assert_report_refused(intake.cycle(), target.stem)
    assert changed == [True]
    if change == "content":
        assert target.read_bytes() == original.replace(b"needs_review", b"other_status")
    elif change == "inode":
        assert target.read_bytes() == (output / "retained-original").read_bytes() == original
    else:
        assert output.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("fault", ["oversize", "invalid_utf8", "file_open", "file_fstat"])
def test_existing_status_failure_is_bounded_and_secret_safe(status_case, monkeypatch, fault):
    import errno

    intake, output, target, _ = status_case
    intake.cycle()
    if fault == "oversize":
        target.write_bytes(b"PRIVATE PAYLOAD" * 5000)
    elif fault == "invalid_utf8":
        target.write_bytes(b"\xffPRIVATE PAYLOAD")
    content = target.read_bytes()
    opened, metadata = os.open, os.fstat
    descriptors = []

    def fail_open(path, flags, *args, **kwargs):
        if str(path) == target.name:
            if fault == "file_open":
                raise OSError(errno.EIO, "PRIVATE PAYLOAD")
            descriptor = opened(path, flags, *args, **kwargs)
            descriptors.append(descriptor)
            return descriptor
        return opened(path, flags, *args, **kwargs)

    def fail_fstat(descriptor):
        if descriptor in descriptors and fault == "file_fstat":
            raise OSError(errno.EIO, "PRIVATE PAYLOAD")
        return metadata(descriptor)

    before = open_descriptors()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail_open)
        patch.setattr(os, "fstat", fail_fstat)
        result = intake.cycle()
    assert_report_refused(result, target.stem)
    assert "PRIVATE" not in json.dumps(result)
    assert target.read_bytes() == content
    assert list(output.iterdir()) == [target]
    assert open_descriptors() == before


@pytest.mark.parametrize("unsafe", [None, "mode", "owner"])
def test_inspect_only_preserves_atime_and_refuses_unsafe_status(status_case, unsafe):
    intake, _, target, _ = status_case
    intake.cycle()
    if unsafe == "mode":
        target.chmod(0o644)
    elif unsafe == "owner":
        if os.geteuid() != 0:
            pytest.skip("ownership injection requires fixture root")
        os.chown(target, 12345, -1)
    os.utime(target, ns=(946684800000000000, target.stat().st_mtime_ns))
    before = target.stat()
    result = intake.cycle(inspect_only=True)
    if unsafe:
        assert_report_refused(result, target.stem)
    else:
        assert len(result["reports"]) == 1 and not result["errors"]
    after = target.stat()
    signature = lambda s: (
        s.st_dev,
        s.st_ino,
        s.st_mode,
        s.st_uid,
        s.st_atime_ns,
        s.st_mtime_ns,
        s.st_ctime_ns,
    )
    assert signature(after) == signature(before)


def test_inspect_reader_closes_descriptor_if_fdopen_fails(status_case, monkeypatch):
    import errno

    intake, _, target, _ = status_case
    intake.cycle()
    fdopened = os.fdopen
    failed = []

    def fail_status_fdopen(descriptor, *args, **kwargs):
        if (Path("/proc/self/fd") / str(descriptor)).resolve() == target:
            failed.append(descriptor)
            raise OSError(errno.ENOMEM, "PRIVATE FDOPEN PAYLOAD")
        return fdopened(descriptor, *args, **kwargs)

    before = open_descriptors()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "fdopen", fail_status_fdopen)
            assert_report_refused(intake.cycle(inspect_only=True), target.stem)
        assert len(failed) == 1
        assert open_descriptors() == before
    finally:
        # Do not leak the demonstrated descriptor during a RED run.
        for descriptor in set(open_descriptors()) - set(before):
            os.close(descriptor)
