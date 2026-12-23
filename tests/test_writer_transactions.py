from pathlib import Path
import subprocess
import sys


def test_writer_matrix_has_no_unresolved_blocked_writers() -> None:
    matrix = (Path(__file__).parents[1] / "docs/WRITER_TRANSACTIONS.md").read_text()
    assert "**blocked**" not in matrix.lower()
    assert "open cross-stage obligation" not in matrix.lower()
    assert "overall task 5 remains incomplete" not in matrix.lower()


def test_writer_matrix_classifies_every_mutation_sink() -> None:
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            ".",
            "--matrix",
            "docs/WRITER_TRANSACTIONS.md",
        ],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_audit_rejects_unclassified_low_level_mutations(tmp_path: Path) -> None:
    source = tmp_path / "src" / "gov_webui" / "example.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "from subprocess import run\n\n"
        "class Store:\n"
        "    def save(self, path):\n"
        "        path.write_text('new')\n"
        "        run(['true'])\n"
        "    async def invoke(self, connection, target):\n"
        "        import asyncio, os\n"
        "        os.fchmod(1, 0o600)\n"
        "        os.chown('state', 1, 1)\n"
        "        connection.backup(target)\n"
        "        await asyncio.create_subprocess_exec('true')\n"
        "        await asyncio.open_unix_connection('socket')\n"
        "    def handles(self, handle):\n"
        "        import io, os\n"
        "        os.fdopen(1, 'w')\n"
        "        io.open('record', 'w')\n"
        "        handle.writelines(['new'])\n",
        encoding="utf-8",
    )
    monitor = tmp_path / "tools" / "monitoring" / "probe.py"
    monitor.parent.mkdir(parents=True)
    monitor.write_text("def publish(path):\n    path.chmod(0o600)\n", encoding="utf-8")
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        cwd=Path(__file__).parents[1],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "src/gov_webui/example.py:5:Store.save:write_text" in result.stdout
    assert "src/gov_webui/example.py:6:Store.save:run" in result.stdout
    assert "tools/monitoring/probe.py:2:publish:chmod" in result.stdout
    assert "src/gov_webui/example.py:9:Store.invoke:fchmod" in result.stdout
    assert "src/gov_webui/example.py:10:Store.invoke:chown" in result.stdout
    assert "src/gov_webui/example.py:11:Store.invoke:backup" in result.stdout
    assert "src/gov_webui/example.py:12:Store.invoke:create_subprocess_exec" in result.stdout
    assert "src/gov_webui/example.py:13:Store.invoke:open_unix_connection" in result.stdout
    assert "src/gov_webui/example.py:16:Store.handles:fdopen" in result.stdout
    assert "src/gov_webui/example.py:17:Store.handles:open" in result.stdout
    assert "src/gov_webui/example.py:18:Store.handles:writelines" in result.stdout


def test_audit_lists_unsupported_writer_dispositions() -> None:
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            ".",
            "--matrix",
            "docs/WRITER_TRANSACTIONS.md",
        ],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "UNSUPPORTED EXT-05" in result.stdout
    assert "UNSUPPORTED EXT-06" in result.stdout
    assert "UNSUPPORTED REM-AGENT-01" not in result.stdout


def test_audit_rejects_an_unlocked_creative_public_boundary(tmp_path: Path) -> None:
    source = tmp_path / "src" / "gov_webui" / "session_store.py"
    source.parent.mkdir(parents=True)
    source.write_text("class SessionStore:\n    def create(self):\n        return None\n")
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "UNLOCKED src/gov_webui/session_store.py:SessionStore.create" in result.stdout


import pytest


@pytest.mark.parametrize(
    "filename,source,owner",
    [
        (
            "writer_continuity.py",
            "class AnchorRegistry:\n    def save(self, path):\n        path.write_text('{}')\n",
            "AnchorRegistry.save",
        ),
        (
            "canon_context.py",
            "def replace_context(context_root, value, expected_version):\n    return None\n",
            "replace_context",
        ),
    ],
)
def test_audit_rejects_missing_direct_canon_guard(tmp_path, filename, source, owner):
    path = tmp_path / "src/gov_webui" / filename
    path.parent.mkdir(parents=True)
    path.write_text(source)
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/{filename}:{owner} (canon authority)" in result.stdout


@pytest.mark.parametrize(
    "filename,removed,diagnostic",
    [
        (
            "writer_placement.py",
            "(Path(path).parent, Path(path))",
            "require_path_lock (publication directory)",
        ),
        ("project_state.py", " | os.O_NOFOLLOW", "project_state_lock (non-following project lock)"),
        ("project_state.py", "path.lstat()", "project_state_lock (non-following project lock)"),
        (
            "project_state.py",
            "directory.resolve().is_relative_to(root)",
            "project_state_lock (non-following project lock)",
        ),
        (
            "project_state.py",
            "validate_project_lock(context_root)",
            "project_state_lock (non-following project lock)",
        ),
        (
            "project_state.py",
            "os.fchmod(handle.fileno(), 0o600)",
            "project_state_lock (non-following project lock)",
        ),
    ],
)
def test_audit_rejects_missing_canon_alias_guard(tmp_path, filename, removed, diagnostic):
    source = tmp_path / "src/gov_webui" / filename
    source.parent.mkdir(parents=True)
    original = (Path(__file__).parents[1] / "src/gov_webui" / filename).read_text()
    replacement = {
        "(Path(path).parent, Path(path))": "(Path(path),)",
        "directory.resolve().is_relative_to(root)": "True",
    }.get(removed, "None" if removed.endswith(")") else "")
    source.write_text(original.replace(removed, replacement))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/{filename}:{diagnostic}" in result.stdout


@pytest.mark.parametrize(
    "filename,owner,removed",
    [
        (filename, owner, removed)
        for filename, owner in [
            ("writer_continuity.py", "AnchorRegistry.save"),
            ("canon_context.py", "replace_context"),
        ]
        for removed in ["precheck", "ownership", "recheck"]
    ]
    + [
        ("canon_context.py", "replace_context", "project_precheck"),
        ("canon_context.py", "replace_context", "project_recheck"),
    ],
)
def test_audit_rejects_removed_real_canon_guard(tmp_path, filename, owner, removed):
    import ast

    source = tmp_path / "src/gov_webui" / filename
    source.parent.mkdir(parents=True)
    tree = ast.parse((Path(__file__).parents[1] / "src/gov_webui" / filename).read_text())
    if "." in owner:
        cls, method = owner.split(".")
        container = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)
    else:
        container, method = tree, owner
    function = next(
        n for n in container.body if isinstance(n, ast.FunctionDef) and n.name == method
    )
    check = next(n for n in function.body if isinstance(n, ast.Assign))
    scope = next(n for n in function.body if isinstance(n, ast.With))
    if removed == "precheck":
        check.value = ast.Constant(None)
    elif removed == "recheck":
        scope.body.pop(0)
    elif removed == "project_precheck":
        function.body.remove(
            next(
                n
                for n in function.body
                if isinstance(n, ast.Expr)
                and isinstance(n.value, ast.Call)
                and ast.unparse(n.value) == "validate_project_lock(context_root)"
            )
        )
    elif removed == "project_recheck":
        scope.body.pop(1)
    else:
        function.body[function.body.index(scope) :] = scope.body
    source.write_text(ast.unparse(tree))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/{filename}:{owner} (canon authority)" in result.stdout


@pytest.mark.parametrize(
    "name",
    [
        "add_character",
        "remove_character",
        "add_world_rule",
        "add_forbidden",
        "accept_capture",
        "add_constraint",
        "import_governor_state",
        "put_canon_context",
    ],
)
def test_audit_rejects_missing_web_canon_authority_propagation(tmp_path, name):
    source = tmp_path / "src/gov_webui/adapter.py"
    source.parent.mkdir(parents=True)
    original = (Path(__file__).parents[1] / "src/gov_webui/adapter.py").read_text()
    import ast

    tree = ast.parse(original)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    # Remove explicit authority from the real caller, retaining its outer wrapper.
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"create_registry", "replace_context"}
        ):
            node.keywords = [k for k in node.keywords if k.arg != "writer_lock"]
    source.write_text(ast.unparse(tree))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/adapter.py:{name} (canon lock propagation)" in result.stdout


@pytest.mark.parametrize(
    "name,wrapper",
    [
        ("create_session", "_web_writer_transaction"),
        ("fork_session", "_web_writer_transaction"),
        ("update_session", "_web_writer_transaction"),
        ("delete_session", "_web_writer_transaction"),
        ("create_library_workspace", "_web_writer_transaction"),
        ("update_library_workspace", "_web_writer_transaction"),
        ("create_library_project", "_web_writer_transaction"),
        ("update_library_project", "_web_writer_transaction"),
        ("create_project_snapshot", "_export_snapshot_transaction"),
        ("accept_capture", "_project_mutation_locked"),
        ("add_constraint", "_project_mutation_locked"),
        ("import_governor_state", "_project_mutation_locked"),
        ("_create_store_context", "_root_writer_locked"),
        ("_initialize_context_manager", "_root_writer_locked"),
        ("_enroll_legacy_sessions", "_root_writer_locked"),
    ],
)
def test_audit_rejects_removed_compound_web_wrapper(tmp_path, name, wrapper):
    source = tmp_path / "src" / "gov_webui" / "adapter.py"
    source.parent.mkdir(parents=True)
    original = (Path(__file__).parents[1] / "src/gov_webui/adapter.py").read_text()
    marker = f"@{wrapper}\ndef {name}("
    assert marker in original
    source.write_text(original.replace(marker, f"def {name}(", 1))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/adapter.py:{name}" in result.stdout


@pytest.mark.parametrize(
    "name,wrapper",
    [
        ("_get_library_store", "_root_writer_locked"),
        ("_get_default_session_store", "_root_writer_locked"),
        ("_get_session_store", "_root_writer_locked"),
        ("_get_prompt_draft_store", "_root_writer_locked"),
        ("_get_creative_project_store", "_root_writer_locked"),
        ("_get_canon_review_store", "_root_writer_locked"),
        ("_get_manuscript_store", "_root_writer_locked"),
        ("_get_snapshot_store", "_root_writer_locked"),
        ("_get_artifact_store", "_root_writer_locked"),
        ("artifacts_compare_canon", "_web_writer_transaction"),
    ],
)
def test_audit_rejects_writer_wrappers_on_existing_state_reads(tmp_path, name, wrapper):
    source = tmp_path / "src" / "gov_webui" / "adapter.py"
    source.parent.mkdir(parents=True)
    original = (Path(__file__).parents[1] / "src/gov_webui/adapter.py").read_text()
    source.write_text(original.replace(f"def {name}(", f"@{wrapper}\ndef {name}(", 1))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert f"UNLOCKED src/gov_webui/adapter.py:{name}" in result.stdout
