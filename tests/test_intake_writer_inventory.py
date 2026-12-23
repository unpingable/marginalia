"""Executable guard-removal fixtures for intake's direct and CLI boundaries."""

import ast
from pathlib import Path
import runpy

import pytest

REPO = Path(__file__).parents[1]


def functions(tree):
    result = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            result[node.name] = node
        elif isinstance(node, ast.ClassDef):
            result.update(
                {node.name + "." + n.name: n for n in node.body if isinstance(n, ast.FunctionDef)}
            )
    return result


GUARDS = [
    ("read_bounded", "call:os.close", 1),
    ("read_bounded", "noatime", 0),
    ("read_bounded", "condition", 3),
    ("RemediationIntake.cycle", "inspect_mode", 0),
    ("_publish_status", "call:reject_captured_paths", 0),
    ("_publish_status", "call:_StatusCustody", 0),
    ("_publish_status", "call:custody._parent", 0),
    ("_publish_status", "call:custody.check", 0),
    ("_publish_status", "call:custody.check", 1),
    ("_publish_status", "call:custody.check", 2),
    ("_publish_status", "call:custody.check", 3),
    ("_publish_status", "call:_publish_fact", 0),
    ("_publish_status", "call:custody._verify_entry", 0),
    ("_publish_status", "call:_check_fact_stage", 0),
    ("_publish_status", "call:os.close", 0),
    ("_publish_status", "call:custody._retain", 0),
    ("_publish_status", "call:os.fsync", 0),
    ("_publish_status", "call:os.fsync", 1),
    ("_StatusCustody.check", "call:super().check", 0),
    ("_StatusCustody.check", "condition", 1),
    ("_StatusCustody._directory", "call:self.check", 0),
    ("_StatusCustody._directory", "call:self.check", 1),
    ("_StatusCustody._directory", "call:self.check", 2),
    ("_StatusCustody._directory", "nofollow", 0),
    ("_StatusCustody._directory", "mkdir_fallback", 0),
    ("_existing_status", "call:custody.check", 0),
    ("_existing_status", "call:custody.check", 1),
    ("_existing_status", "call:custody.check", 2),
    ("_existing_status", "call:custody._verify_entry", 0),
    ("_existing_status", "call:custody._verify_entry", 1),
    ("_existing_status", "call:_validate_status", 0),
    ("_existing_status", "call:os.close", 0),
    ("_existing_status", "condition", 0),
    ("_existing_status", "condition", 1),
    ("_existing_status", "condition", 2),
    ("_existing_status", "condition", 3),
    ("_existing_status", "nofollow", 0),
    ("_existing_status", "noatime", 0),
    ("_validate_status", "condition", 0),
    ("_validate_status", "call:datetime.fromisoformat", 0),
    ("RemediationIntake.cycle", "call:_publish_status", 0),
    ("RemediationIntake.cycle", "per_report_error", 0),
]


@pytest.mark.parametrize("owner,guard,index", GUARDS)
def test_inventory_rejects_removed_intake_guard(tmp_path, owner, guard, index):
    tree = ast.parse((REPO / "src/gov_webui/remediation_intake.py").read_text())
    method = functions(tree)[owner]
    nodes = sorted(ast.walk(method), key=lambda n: getattr(n, "lineno", 0))
    if guard.startswith("call:"):
        call = [n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == guard[5:]][
            index
        ]
        call.func = ast.Name(id="removed_guard", ctx=ast.Load())
    elif guard == "condition":
        condition = [n for n in nodes if isinstance(n, ast.If)][index]
        condition.test = ast.Constant(False)
    elif guard in {"nofollow", "noatime"}:
        for node in nodes:
            if isinstance(node, ast.Attribute) and node.attr == (
                "O_NOFOLLOW" if guard == "nofollow" else "O_NOATIME"
            ):
                node.attr = "O_CLOEXEC"
    elif guard == "inspect_mode":
        call = next(
            n
            for n in nodes
            if isinstance(n, ast.Call)
            and ast.unparse(n.func) == "read_bounded"
            and any(k.arg == "owner_mode" for k in n.keywords)
        )
        next(k for k in call.keywords if k.arg == "owner_mode").value = ast.Constant(None)
    elif guard == "mkdir_fallback":
        method.body.insert(0, ast.parse("path.mkdir(parents=True, exist_ok=True)").body[0])
    else:
        handler = next(
            n
            for n in nodes
            if isinstance(n, ast.ExceptHandler)
            and isinstance(n.type, ast.Tuple)
            and any(ast.unparse(v) == "WriterLockRequired" for v in n.type.elts)
        )
        handler.type.elts = [v for v in handler.type.elts if ast.unparse(v) != "WriterLockRequired"]
    path = tmp_path / "src/gov_webui/remediation_intake.py"
    path.parent.mkdir(parents=True)
    path.write_text(ast.unparse(ast.fix_missing_locations(tree)))
    audit = runpy.run_path(str(REPO / "tools/audit_writers.py"))
    failures = audit["unlocked_creative_boundaries"](tmp_path)
    assert any(
        "remediation_intake.py:" + owner in f and "intake status custody" in f for f in failures
    ), failures


@pytest.mark.parametrize(
    "filename,operation",
    [
        ("remediation_intake.py", "once"),
        ("remediation_intake.py", "serve"),
        ("remediation_intake.py", "status"),
        ("remediation_worker.py", "intake-once"),
        ("remediation_worker.py", "intake-serve"),
        ("remediation_worker.py", "intake-status"),
    ],
)
def test_inventory_rejects_each_cli_mode_misrouting(tmp_path, filename, operation):
    tree = ast.parse((REPO / "src/gov_webui" / filename).read_text())
    main = functions(tree)["main"]
    call = next(
        n
        for n in ast.walk(main)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "intake.cycle"
    )
    # Turning off writes for one write mode, or enabling them for status, loses
    # that mode's disposition while leaving the other modes' parser intact.
    keyword = next(k for k in call.keywords if k.arg == "inspect_only")
    keyword.value = ast.parse(
        f"not ({ast.unparse(keyword.value)}) if args.operation == {operation!r} else {ast.unparse(keyword.value)}",
        mode="eval",
    ).body
    path = tmp_path / "src/gov_webui" / filename
    path.parent.mkdir(parents=True)
    path.write_text(ast.unparse(ast.fix_missing_locations(tree)))
    audit = runpy.run_path(str(REPO / "tools/audit_writers.py"))
    failures = audit["unlocked_creative_boundaries"](tmp_path)
    assert any(filename + ":main" in f and "intake status custody" in f for f in failures), failures


def test_inventory_accepts_current_intake_and_shared_guards():
    audit = runpy.run_path(str(REPO / "tools/audit_writers.py"))
    assert audit["unlocked_creative_boundaries"](REPO) == []
