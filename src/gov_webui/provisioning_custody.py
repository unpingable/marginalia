"""External provisioning with full-set admission and conservative named-entry retention."""

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from gov_webui.writer_lock import WriterLockRequired
from gov_webui.writer_placement import reject_captured_paths


def _safe_path(path):
    path = Path(path)
    if ".." in path.parts:
        raise WriterLockRequired("provisioning paths cannot contain parent components")
    return path.absolute()


@dataclass(frozen=True)
class OwnedEntry:
    """Creation identity and a held descriptor, never authority to unlink a name."""

    identity: tuple[int, int]
    descriptor: int


class DirectoryOwnershipUncertain(WriterLockRequired):
    def __init__(self, path):
        self.path = path
        super().__init__("directory cleanup refused: mkdir cannot prove creation ownership")


class EntryRetentionRequired(WriterLockRequired):
    def __init__(self, path, expected_identity, observed_identity):
        self.path = path
        self.expected_identity = expected_identity
        self.observed_identity = observed_identity
        super().__init__(
            f"named cleanup refused; operator review required: {path}; "
            f"expected device/inode={expected_identity}; observed={observed_identity}; "
            "namespace deletion authority unavailable"
        )


def _retained_entries(errors):
    for error in errors:
        if isinstance(error, EntryRetentionRequired):
            yield error
        report = getattr(error, "retained_entry", None)
        if report is not None:
            yield report
        children = getattr(error, "failures", getattr(error, "exceptions", ()))
        yield from _retained_entries(children)


def _cleanup_message(failures):
    kinds = ", ".join(type(e).__name__ for e in failures)
    message = f"Provisioning cleanup failures ({len(failures)}): {kinds}"
    reports = {
        (r.path, r.expected_identity, r.observed_identity): r for r in _retained_entries(failures)
    }
    if reports:
        message += "; " + "; ".join(str(r) for r in reports.values())
    return message


class CustodyCleanupError(WriterLockRequired):
    def __init__(self, failures):
        self.failures = tuple(failures)
        super().__init__(_cleanup_message(self.failures))


def _cleanup_failure(error, failures):
    if isinstance(error, WriterLockRequired):
        return CustodyCleanupError((error, *failures))
    return ExceptionGroup(_cleanup_message((error, *failures)), [error, *failures])


class OutputCustody:
    def __init__(self, directory: Path, targets, *, parent=None):
        self.directory = _safe_path(directory)
        self.targets = tuple(_safe_path(p) for p in targets)
        if any(not p.is_relative_to(self.directory) for p in self.targets):
            raise WriterLockRequired("provisioning output escapes its declared directory")
        self.parent = parent
        if parent is not None:
            parent.require_targets(self.directory, self.targets)
        self._fds = {}
        self._leases = []
        self._created_files = {}
        self._uncertain_dirs = []
        self._modes = {}

    @staticmethod
    def _identity(metadata):
        return metadata.st_dev, metadata.st_ino

    def require_targets(self, directory, targets):
        if not directory.is_relative_to(self.directory) or not set(targets) <= set(self.targets):
            raise WriterLockRequired("nested provisioning exceeds the complete output set")
        self.check()

    def check(self):
        if self.parent is not None:
            return self.parent.check()
        reject_captured_paths(
            self.directory, *(p for path in self.targets for p in (path.parent, path))
        )
        for path, descriptor in self._fds.items():
            # Absence of a previously pinned directory demonstrates loss of custody.
            # Permission, I/O and descriptor errors retain their original categories.
            try:
                current = path.stat()
            except FileNotFoundError as exc:
                raise WriterLockRequired("provisioning directory disappeared") from exc
            opened = os.fstat(descriptor)
            if self._identity(current) != self._identity(opened):
                raise WriterLockRequired("provisioning directory identity changed")
            if path.is_relative_to(self.directory):
                reject_captured_paths(Path("/proc/self/fd") / str(descriptor))

    def __enter__(self):
        if self.parent is not None:
            self.parent.check()
            return self.parent
        self.check()
        return self

    def _retain(self, descriptor):
        retained = os.dup(descriptor)
        try:
            owned = OwnedEntry(self._identity(os.fstat(retained)), retained)
            self._leases.append(retained)
        except BaseException:
            os.close(retained)
            raise
        return owned

    def _verify_entry(self, parent, name, owned):
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if self._identity(current) != owned.identity:
            raise WriterLockRequired("provisioning entry identity changed")
        if self._identity(os.fstat(owned.descriptor)) != owned.identity:
            raise WriterLockRequired("provisioning ownership descriptor changed")

    def _pin_created_directory(self, path, parent):
        # mkdir returns no descriptor. Pin the observed location for subsequent
        # effects, but never infer creation/removal ownership from this lookup.
        self.check()
        observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent
        )
        self._fds[path] = descriptor
        if self._identity(observed) != self._identity(os.fstat(descriptor)):
            raise WriterLockRequired("new provisioning directory was substituted")
        return descriptor

    def _directory(self, path):
        path = _safe_path(path)
        if path in self._fds:
            return self._fds[path]
        if path == path.parent:
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        else:
            parent = self._directory(path.parent)
            try:
                descriptor = os.open(
                    path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=parent
                )
            except FileNotFoundError:
                self.check()
                reject_captured_paths(path)
                os.mkdir(path.name, 0o700, dir_fd=parent)
                self._uncertain_dirs.append(path)
                descriptor = self._pin_created_directory(path, parent)
        self._fds[path] = descriptor
        self.check()
        return descriptor

    def mkdir(self, path: Path, *, exclusive=False, chmod=False):
        path = _safe_path(path)
        if not path.is_relative_to(self.directory):
            raise WriterLockRequired("provisioning directory is outside the declared set")
        self.check()
        if exclusive:
            parent = self._directory(path.parent)
            self.check()
            os.mkdir(path.name, 0o700, dir_fd=parent)
            self._uncertain_dirs.append(path)
            self._pin_created_directory(path, parent)
        descriptor = self._directory(path)
        if chmod:
            self.check()
            previous = stat.S_IMODE(os.fstat(descriptor).st_mode)
            self._modes.setdefault(path, (previous, self._identity(os.fstat(descriptor))))
            os.fchmod(descriptor, 0o700)

    def _parent(self, path):
        path = _safe_path(path)
        if path not in self.targets:
            raise WriterLockRequired("undeclared provisioning destination")
        self.check()
        parent = self._directory(path.parent)
        self.check()
        return path, parent

    def create(self, path: Path, content: bytes):
        path, parent = self._parent(path)
        self.check()
        descriptor = os.open(
            path.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            owned = self._retain(descriptor)
            self._created_files[path] = owned
            with os.fdopen(descriptor, "wb", closefd=False) as handle:
                self._verify_entry(parent, path.name, owned)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            self._verify_entry(parent, path.name, owned)
            self.check()
        finally:
            os.close(descriptor)

    def _verify_stage(self, owned, content, links):
        metadata = os.fstat(owned.descriptor)
        if self._identity(metadata) != owned.identity:
            raise WriterLockRequired("provisioning staging identity changed")
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != links
        ):
            raise WriterLockRequired("provisioning staging mode/type/links changed")
        if os.pread(owned.descriptor, len(content) + 1, 0) != content:
            raise WriterLockRequired("provisioning staging content changed")

    def atomic(self, path: Path, content: bytes):
        path, parent = self._parent(path)
        self.check()
        # A replaceable named stage cannot be safely deleted on success or error.
        # Anonymous staging is reclaimed by closing descriptors, never by name.
        descriptor = os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            owned = self._retain(descriptor)
            with os.fdopen(descriptor, "wb", closefd=False) as handle:
                self.check()
                os.fchmod(descriptor, 0o600)
                handle.write(content)
                handle.flush()
                os.fsync(descriptor)
            self.check()
            self._verify_stage(owned, content, 0)
            os.link(
                Path("/proc/self/fd") / str(owned.descriptor),
                path.name,
                dst_dir_fd=parent,
                follow_symlinks=True,
            )
            self._created_files[path] = owned
            self._verify_entry(parent, path.name, owned)
            self._verify_stage(owned, content, 1)
            os.fsync(parent)
            self.check()
            self._verify_entry(parent, path.name, owned)
        finally:
            os.close(descriptor)

    def _retain_for_review(self, path, parent, owned):
        # These metadata samples support diagnostics only. They cannot authorize
        # a later unlink of a name that another process can replace at any time.
        observation_error = None
        try:
            self._verify_entry(parent, path.name, owned)
        except (FileNotFoundError, WriterLockRequired) as error:
            observation_error = error
        except OSError as error:
            error.retained_entry = EntryRetentionRequired(path, owned.identity, None)
            error.add_note(str(error.retained_entry))
            raise
        try:
            observed = self._identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
        except FileNotFoundError:
            observed = None
        except OSError as error:
            error.retained_entry = EntryRetentionRequired(path, owned.identity, None)
            error.add_note(str(error.retained_entry))
            raise
        raise EntryRetentionRequired(path, owned.identity, observed) from observation_error

    def unlink(self, path: Path):
        """Legacy cleanup entry point: retain/report, never unlink a mutable name."""
        path = _safe_path(path)
        if path not in self.targets or path not in self._created_files:
            raise WriterLockRequired("provisioning cleanup has no entry ownership")
        parent = self._fds[path.parent]
        self._retain_for_review(path, parent, self._created_files[path])

    def cleanup_created(self, paths, error):
        failures = []
        for path in reversed(tuple(paths)):
            try:
                self.unlink(path)
            except Exception as failure:
                failures.append(failure)
        if failures:
            raise _cleanup_failure(error, failures) from error

    def _restore_mode(self, path, mode, identity):
        descriptor = self._fds[path]
        reject_captured_paths(Path("/proc/self/fd") / str(descriptor))
        if self._identity(os.fstat(descriptor)) != identity:
            raise WriterLockRequired("provisioning mode ownership changed")
        os.fchmod(descriptor, mode)

    def _rollback(self):
        failures = []
        # Each action is independent: one substituted entry cannot stop siblings.
        for path in tuple(self._created_files):
            try:
                self.unlink(path)
            except Exception as failure:
                failures.append(failure)
        for path, (mode, identity) in self._modes.items():
            try:
                self._restore_mode(path, mode, identity)
            except Exception as failure:
                failures.append(failure)
        # Post-mkdir metadata cannot distinguish creation from substitution.
        # Preserve all such directories, even when they still look unchanged.
        failures.extend(DirectoryOwnershipUncertain(path) for path in self._uncertain_dirs)
        return failures

    def __exit__(self, kind, error, traceback):
        if self.parent is not None:
            return False
        try:
            if isinstance(error, WriterLockRequired):
                failures = self._rollback()
                if failures:
                    raise _cleanup_failure(error, failures) from error
        finally:
            for descriptor in (*self._leases, *self._fds.values()):
                os.close(descriptor)
