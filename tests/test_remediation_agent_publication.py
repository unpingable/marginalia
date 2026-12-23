"""A lost witness publisher must leave one usable inode, without an alias."""

import os
from types import SimpleNamespace

from gov_webui.remediation_agent import CodingAgent
from gov_webui.remediation_witness import canonical_reproducer


def test_death_at_temporary_cleanup_preserves_single_link_witness(tmp_path):
    root = tmp_path / "candidate"
    directory = root / "tests/remediation_witness"
    directory.mkdir(parents=True)
    agent = object.__new__(CodingAgent)
    agent.candidate_root = root
    agent.budgets = {"max_source_bytes": 16384}
    agent._owner = lambda: None
    pid = os.fork()
    if pid == 0:
        original = os.unlink

        def stop_before_cleanup(path, *args, **kwargs):
            if str(path).startswith(".remediation-edit-"):
                os._exit(0)
            return original(path, *args, **kwargs)

        os.unlink = stop_before_cleanup
        try:
            agent._install_edit(
                "tests/remediation_witness/new.json",
                None,
                canonical_reproducer(),
                "0644",
                witness=True,
            )
        except BaseException:
            os._exit(2)
        os._exit(3)
    try:
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        witness = directory / "new.json"
        assert witness.read_bytes() == canonical_reproducer()
        assert witness.stat().st_nlink == 1
        assert list(directory.glob(".remediation-edit-*")) == []
    finally:
        # waitpid reaps the exact fixture child; no shared process is signalled.
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
