#!/usr/bin/env python3
"""Audit low-level mutation calls against the writer transaction matrix."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import re
import sys


MUTATION_NAMES = {
    "write_text",
    "write_bytes",
    "unlink",
    "replace",
    "rename",
    "mkdir",
    "chmod",
    "symlink",
    "rmtree",
    "move",
    "connect",
    "execute",
    "executemany",
    "executescript",
    "Popen",
    "run",
    "makedirs",
    "remove",
    "touch",
    "link",
    "symlink_to",
    "hardlink_to",
    "copy",
    "copy2",
    "copyfile",
    "copytree",
    "check_call",
    "check_output",
    "system",
    "NamedTemporaryFile",
    "TemporaryDirectory",
    "mkstemp",
    "mkdtemp",
    "bind",
    "truncate",
    "ftruncate",
    "fchmod",
    "chown",
    "lchown",
    "rmdir",
    "backup",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "open_unix_connection",
    "open_connection",
    "write",
    "writelines",
    "writestr",
    "ZipFile",
}

# Public creative mutations must retain their outer root transaction even when
# their sink is hidden behind another helper. This complements sink discovery.
CREATIVE_BOUNDARIES = {
    "context_ops.py": ("ContextOperations", "activate"),
    "context_summary.py": ("ContextSummaryStore", "_write set_enabled save_policy save save_work"),
    "context_store.py": (
        "GovernorContextManager",
        "_initialize create _create_missing delete _ensure_governor_init _write_meta",
    ),
    "incident_store.py": ("IncidentStore", "_install record_occurrence submit request_repair"),
    "project_store.py": (
        "CodeProjectStore",
        "_save update_intent update_contract add_phase update_phase add_plan_item update_item_status put_file",
    ),
    "remediation_store.py": (
        "RemediationStore",
        "_initialize register_incident record_user_request record_source_reconciliation claim renew require_budget_review release append_stage record_action_intent record_action_result release_pre_effect_deployment_slot release_deployment_slot reconcile_action close_job _append _record_result",
    ),
    "artifact_store.py": (
        "ArtifactStore",
        "create update apply_generated_revision set_lifecycle save_working_copy "
        "discard_working_copy delete",
    ),
    "session_store.py": (
        "SessionStore",
        "create delete update_title update_model set_performance append_message append_messages "
        "append_messages_if_revision append_candidate_if_revision move_to",
    ),
    "canon_review_store.py": (
        "CanonReviewStore",
        "allocate_anchor_id record_explicit_closure add resolve update",
    ),
    "manuscript_store.py": ("ManuscriptStore", "create update move delete"),
    "creative_project.py": ("CreativeProjectStore", "update"),
    "prompt_draft_store.py": ("PromptDraftStore", "create put submit delete"),
    "library_store.py": (
        "LibraryStore",
        "create_workspace update_workspace create_project update_project sync_legacy_sessions "
        "add_conversation update_conversation remove_conversation",
    ),
    "snapshot_store.py": ("ProjectSnapshotStore", "create"),
    "generation_store.py": (
        "GenerationStore",
        "_initialize set_dispatch_enabled set_settings create_request block_undispatched "
        "reserve_dispatch reserve_fallback _reserve_dispatch mark_executing record_candidate "
        "record_usage_basis record_usage_observation mark_unknown mark_failed "
        "record_provider_diagnostics record_execution_closure settle_unknown_dispatch "
        "schedule_reconciliation clear_reconciliation_backoff accept_candidate block_candidate "
        "record_candidate_resolution _dispatch_transition",
    ),
    "generation_executor.py": (
        "ExecutorAttemptStore",
        "_initialize reserve bind_provider_transaction stage_evidence begin finish",
    ),
    "evidence_store.py": (
        "EncryptedEvidenceStore",
        "_initialize write read read_reference purge_expired _audit",
    ),
}


# Administrative/external boundaries cannot be inferred from a mutation sink.
# Enforce the authority check and exact unsupported operation ID at the caller.
ADMIN_CALL_BOUNDARIES = {
    "ops.py": {"migration_preflight": ("require_root_lock", None)},
    "context_jobs.py": {
        "maintenance_lock": ("writer_scope", None),
        "MaintenanceQueue._locked": ("writer_scope", None),
    },
    "remediation_store.py": {"RemediationStore._transaction": ("writer_scope", None)},
    "state_layout.py": {"migrate_state_layout": ("require_root_lock", None)},
    "synthetic_worker.py": {"_append_record": ("writer_lock.shared", None)},
    "target_maintenance.py": {"mutate_marker": ("require_root_lock", None)},
    "unsupported_writers.py": {"mark_unsupported_writer": ("require_root_lock", None)},
    "model_providers.py": {"LocalCommandTransport.complete": ("mark_configured_command", "EXT-06")},
    "provider_cli.py": {
        "_delegate_native": ("mark_configured_command", "EXT-05"),
        "_run_local_command": ("mark_configured_command", "EXT-05"),
    },
    "adapter.py": {"code_run": ("mark_unsupported_writer", "CODE-02")},
    "remediation_controllers.py": {
        "install_bytes": ("reject_captured_paths", None),
        "TrustedSandbox.__init__": ("reject_captured_paths", None),
        "DeploymentController.__init__": ("reject_captured_paths", None),
    },
    "remediation_agent.py": {
        "CodingAgent.__init__": ("reject_captured_paths", None),
        "CodingAgent.run": ("reject_captured_paths", None),
    },
    "remediation_driver.py": {"RemediationActionDriver.__init__": ("reject_captured_paths", None)},
    "remediation_governed.py": {"GovernedRemediation.__init__": ("reject_captured_paths", None)},
    "remediation_image.py": {"QualifiedImageProof.__init__": ("reject_captured_paths", None)},
    "remediation_worker.py": {
        "RemediationWorker.__init__": ("reject_captured_paths", None),
        "RemediationWorker._publish": ("conditional_writer", None),
    },
    "remediation_executor_cli.py": {
        "RemediationExecutor.__init__": ("reject_captured_paths", None)
    },
    "remediation_intake.py": {"RemediationIntake.cycle": ("reject_captured_paths", None)},
    "remediation_target.py": {"TrustedTargetAdapter.__init__": ("reject_captured_paths", None)},
    "remediation_controller_handlers.py": {
        "PipelineMechanics.__init__": ("reject_captured_paths", None)
    },
    "household_mechanics.py": {"FixedHouseholdMechanics.__init__": ("reject_captured_paths", None)},
    "household_cut.py": {
        "_clone": ("reject_captured_paths", None),
        "capture_current_cut": ("reject_captured_paths", None),
        "sqlite_snapshot": ("reject_captured_paths", None),
    },
}


def unlocked_admin_boundaries(root: Path) -> list[str]:
    missing = []
    for filename, requirements in ADMIN_CALL_BOUNDARIES.items():
        path = root / "src/gov_webui" / filename
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        functions = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        functions[node.name + "." + method.name] = method
        for owner, (call_name, operation_id) in requirements.items():
            method = functions.get(owner)
            if method is None or not any(
                isinstance(call, ast.Call)
                and ast.unparse(call.func) == call_name
                and (
                    operation_id is None
                    or any(
                        isinstance(arg, ast.Constant) and arg.value == operation_id
                        for arg in call.args
                    )
                )
                for call in ast.walk(method)
            ):
                missing.append(
                    f"src/gov_webui/{filename}:{owner} (missing {call_name} {operation_id or ''})"
                )
        if filename == "remediation_target.py":
            gate = functions.get("TrustedTargetAdapter._gate")
            if gate is None or not any(
                isinstance(n, ast.Constant) and n.value == "gov_webui.target_maintenance"
                for n in ast.walk(gate)
            ):
                missing.append(
                    "src/gov_webui/remediation_target.py:TrustedTargetAdapter._gate (missing target protocol)"
                )
    return missing


def unlocked_creative_boundaries(root: Path) -> list[str]:
    missing = (
        unlocked_admin_boundaries(root)
        + unlocked_direct_canon_boundaries(root)
        + unlocked_controller_fact_boundaries(root)
        + unlocked_intake_boundaries(root)
    )
    for filename, (class_name, methods) in CREATIVE_BOUNDARIES.items():
        path = root / "src" / "gov_webui" / filename
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or cls.name != class_name:
                continue
            if filename in {"generation_store.py", "generation_executor.py", "evidence_store.py"}:
                present = {m.name for m in cls.body if isinstance(m, ast.FunctionDef)}
                for name in set(methods.split()) - present:
                    missing.append(
                        f"src/gov_webui/{filename}:{class_name}.{name} (missing boundary)"
                    )
            for method in cls.body:
                if not isinstance(method, ast.FunctionDef) or method.name not in methods.split():
                    continue
                if not any(
                    isinstance(d, ast.Name) and d.id == "writer_transaction"
                    for d in method.decorator_list
                ):
                    missing.append(f"src/gov_webui/{filename}:{class_name}.{method.name}")
    acceptance = root / "src/gov_webui/generation_acceptance.py"
    if acceptance.exists():
        functions = {
            n.name: n
            for n in ast.parse(acceptance.read_text()).body
            if isinstance(n, ast.FunctionDef)
        }
        method = functions.get("accept_candidate")
        if method is None or not any(
            isinstance(d, ast.Name) and d.id == "_acceptance_transaction"
            for d in method.decorator_list
        ):
            missing.append("src/gov_webui/generation_acceptance.py:accept_candidate")
    return missing


def unlocked_direct_canon_boundaries(root: Path) -> list[str]:
    """Public path-argument APIs need authority for the actual destination."""
    missing = []
    for filename, owner, destination, authority in (
        ("writer_continuity.py", "AnchorRegistry.save", "path", "self.writer_lock"),
        (
            "canon_context.py",
            "replace_context",
            'context_root / "marginalia" / "canon-context.json"',
            "writer_lock",
        ),
    ):
        path = root / "src/gov_webui" / filename
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        functions = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, ast.FunctionDef):
                        functions[node.name + "." + method.name] = method
        function = functions.get(owner)
        expected = ast.unparse(
            ast.parse(f"require_path_lock({destination}, {authority})", mode="eval")
        )
        statements = (
            []
            if function is None
            else [
                n
                for n in function.body
                if not isinstance(n, (ast.Import, ast.ImportFrom))
                and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
            ]
        )
        scope_index = 2 if owner == "replace_context" else 1
        guarded = (
            len(statements) == scope_index + 1
            and isinstance(statements[0], ast.Assign)
            and ast.unparse(statements[0]) == f"lock = {expected}"
            and isinstance(statements[scope_index], ast.With)
            and len(statements[scope_index].items) == 1
            and ast.unparse(statements[scope_index].items[0].context_expr) == "lock.shared()"
            and ast.unparse(statements[scope_index].body[0]) == expected
            and (
                owner != "replace_context"
                or (
                    ast.unparse(statements[1]) == "validate_project_lock(context_root)"
                    and len(statements[scope_index].body) >= 2
                    and ast.unparse(statements[scope_index].body[1])
                    == "validate_project_lock(context_root)"
                )
            )
        )
        if not guarded:
            missing.append(f"src/gov_webui/{filename}:{owner} (canon authority)")
        elif owner == "replace_context" and not any(
            isinstance(n, ast.With)
            and any(
                ast.unparse(i.context_expr) == "project_state_lock(context_root)" for i in n.items
            )
            for n in ast.walk(statements[scope_index])
        ):
            missing.append(f"src/gov_webui/{filename}:{owner} (canon project order)")
    missing.extend(unlocked_canon_alias_guards(root))
    return missing


def unlocked_canon_alias_guards(root: Path) -> list[str]:
    missing = []
    placement = root / "src/gov_webui/writer_placement.py"
    if placement.exists():
        function = next(
            (
                n
                for n in ast.parse(placement.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == "require_path_lock"
            ),
            None,
        )
        if function is None or not any(
            isinstance(n, ast.For)
            and ast.unparse(n.iter) == "(Path(path).parent, Path(path))"
            and any(
                isinstance(c, ast.Call)
                and ast.unparse(c) == "destination.resolve().is_relative_to(root.resolve())"
                for c in ast.walk(n)
            )
            and any(
                isinstance(c, ast.Call)
                and ast.unparse(c) == "validate_captured_lock(destination, writer_lock)"
                for c in ast.walk(n)
            )
            for n in ast.walk(function)
        ):
            missing.append(
                "src/gov_webui/writer_placement.py:require_path_lock (publication directory)"
            )
    project = root / "src/gov_webui/project_state.py"
    if project.exists():
        functions = {
            n.name: n for n in ast.parse(project.read_text()).body if isinstance(n, ast.FunctionDef)
        }
        function = functions.get("project_state_lock")
        validator = functions.get("validate_project_lock")
        calls = (
            [] if function is None else [n for n in ast.walk(function) if isinstance(n, ast.Call)]
        )
        if (
            validator is None
            or not any(
                isinstance(n, ast.Call) and ast.unparse(n) == "path.lstat()"
                for n in ast.walk(validator)
            )
            or not any(
                isinstance(n, ast.Call)
                and ast.unparse(n) == "directory.resolve().is_relative_to(root)"
                for n in ast.walk(validator)
            )
            or sum(ast.unparse(n) == "validate_project_lock(context_root)" for n in calls) < 2
            or not any(ast.unparse(n) == "os.fchmod(handle.fileno(), 384)" for n in calls)
            or any(ast.unparse(n.func) == "os.chmod" for n in calls)
            or not any(
                ast.unparse(n.func) == "os.open"
                and len(n.args) >= 2
                and any(
                    isinstance(flag, ast.Attribute) and ast.unparse(flag) == "os.O_NOFOLLOW"
                    for flag in ast.walk(n.args[1])
                )
                for n in calls
            )
        ):
            missing.append(
                "src/gov_webui/project_state.py:project_state_lock (non-following project lock)"
            )
    return missing


# Read-facing factories are intentionally unwrapped. Their stores coordinate
# bootstrap/migration and the explicit write helpers below own actual creation.
ADAPTER_BOUNDARIES = {
    **dict.fromkeys(
        (
            "_get_library_store",
            "_get_default_session_store",
            "_get_session_store",
            "_get_prompt_draft_store",
            "_get_creative_project_store",
            "_get_canon_review_store",
            "_get_manuscript_store",
            "_get_snapshot_store",
            "_get_artifact_store",
            "_get_generation_store",
            "_get_context_manager",
            "_get_store_context",
            "_enroll_missing_legacy_sessions",
            "_project_mutation_locked",
        ),
        (),
    ),
    **dict.fromkeys(
        (
            "_create_store_context",
            "_initialize_context_manager",
            "_enroll_legacy_sessions",
        ),
        ("_root_writer_locked",),
    ),
    **dict.fromkeys(
        (
            "create_session",
            "fork_session",
            "update_session",
            "delete_session",
            "create_library_workspace",
            "update_library_workspace",
            "create_library_project",
            "update_library_project",
            "submit_prompt_draft",
            "create_manuscript_node",
            "update_manuscript_node",
            "move_manuscript_node",
            "delete_manuscript_node",
            "put_canon_context",
            "add_character",
            "remove_character",
            "add_world_rule",
            "add_forbidden",
            "artifacts_propose_canon",
        ),
        ("_web_writer_transaction",),
    ),
    "create_project_snapshot": ("_export_snapshot_transaction",),
    **dict.fromkeys(
        (
            "accept_capture",
            "add_constraint",
            "import_governor_state",
        ),
        ("_project_mutation_locked",),
    ),
    "artifacts_compare_canon": ("_sync_endpoint",),
}


def unlocked_adapter_boundaries(root: Path) -> list[str]:
    path = root / "src" / "gov_webui" / "adapter.py"
    if not path.exists():
        return []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    missing = []
    for name, expected in ADAPTER_BOUNDARIES.items():
        function = functions.get(name)
        if function is None:
            missing.append(f"src/gov_webui/adapter.py:{name} (missing boundary)")
            continue
        wrappers = tuple(
            ast.unparse(decorator)
            for decorator in function.decorator_list
            if not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and isinstance(decorator.func.value, ast.Name)
                and decorator.func.value.id == "app"
            )
        )
        if wrappers != expected or (expected and not isinstance(function, ast.FunctionDef)):
            missing.append(
                f"src/gov_webui/adapter.py:{name} (expected {expected}, found {wrappers})"
            )
    for name in (
        "add_character",
        "remove_character",
        "add_world_rule",
        "add_forbidden",
        "accept_capture",
        "add_constraint",
        "import_governor_state",
        "put_canon_context",
    ):
        function = functions.get(name)
        callee = "replace_context" if name == "put_canon_context" else "create_registry"
        calls = (
            []
            if function is None
            else [
                n
                for n in ast.walk(function)
                if isinstance(n, ast.Call) and ast.unparse(n.func) == callee
            ]
        )
        if not calls or not all(
            any(
                k.arg == "writer_lock" and ast.unparse(k.value) == "_get_writer_lock()"
                for k in n.keywords
            )
            for n in calls
        ):
            missing.append(f"src/gov_webui/adapter.py:{name} (canon lock propagation)")
    # The canon wrapper must itself retain root ownership around project state.
    canon = functions.get("_project_mutation_locked")
    if canon is not None:
        root_before_project = any(
            isinstance(node, ast.With)
            and any(
                ast.unparse(item.context_expr) == "_get_writer_lock().shared()"
                for item in node.items
            )
            and any(
                isinstance(child, ast.With)
                and any(
                    ast.unparse(item.context_expr) == "project_state_lock(ctx.root)"
                    for item in child.items
                )
                for child in ast.walk(node)
            )
            for node in ast.walk(canon)
        )
        if not root_before_project:
            missing.append("src/gov_webui/adapter.py:_project_mutation_locked (root order)")
    return missing


def unlocked_provisioning_boundaries(root: Path) -> list[str]:
    missing = []
    requirements = {
        "evidence_store.py": {
            "create_keyring": ("OutputCustody(path.parent, (path,), parent=_custody)", 1)
        },
        "generation_secrets.py": {
            "create_generation_secrets": (
                "OutputCustody(directory, (issuer, evidence), parent=_custody)",
                2,
            ),
            "create_provider_rpc_identities": (
                "OutputCustody(directory, targets, parent=_custody)",
                1,
            ),
            "main": ("OutputCustody(directory, targets)", 3),
            "_create_ring_identity": (None, 1),
        },
        "ag_provider_config.py": {"main": ("OutputCustody(directory, targets)", 1)},
    }
    for filename, owners in requirements.items():
        path = root / "src/gov_webui" / filename
        if not path.exists():
            continue
        functions = {
            n.name: n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)
        }
        for owner, (scope, checks) in owners.items():
            function = functions.get(owner)
            calls = (
                []
                if function is None
                else [n for n in ast.walk(function) if isinstance(n, ast.Call)]
            )
            guarded = sum(ast.unparse(n) == "custody.check()" for n in calls) >= checks
            if scope is not None:
                expected = ast.unparse(ast.parse(scope, mode="eval"))
                guarded = guarded and any(ast.unparse(n) == expected for n in calls)
            else:
                guarded = guarded and any(ast.unparse(n.func) == "custody.create" for n in calls)
            if filename == "generation_secrets.py":
                handoffs = {
                    "create_generation_secrets": {"create_keyring": 1},
                    "main": {"create_generation_secrets": 1, "create_provider_rpc_identities": 2},
                }.get(owner, {})
                for callee, count in handoffs.items():
                    selected = [n for n in calls if ast.unparse(n.func) == callee]
                    guarded = (
                        guarded
                        and len(selected) == count
                        and all(
                            any(
                                k.arg == "_custody" and ast.unparse(k.value) == "custody"
                                for k in n.keywords
                            )
                            for n in selected
                        )
                    )
            if filename == "generation_secrets.py" and owner == "main":
                branches = (
                    []
                    if function is None
                    else [
                        n
                        for n in ast.walk(function)
                        if isinstance(n, ast.If)
                        and ast.unparse(n.test) == "arguments.provider_identities_only"
                    ]
                )
                if len(branches) != 1:
                    guarded = False
                else:
                    branch = branches[0]
                    for nodes, names in (
                        (branch.body, ("create_provider_rpc_identities",)),
                        (
                            branch.orelse,
                            ("create_generation_secrets", "create_provider_rpc_identities"),
                        ),
                    ):
                        found = [
                            ast.unparse(c.func)
                            for n in nodes
                            for c in ast.walk(n)
                            if isinstance(c, ast.Call)
                        ]
                        guarded = guarded and all(found.count(name) == 1 for name in names)
            if not guarded:
                missing.append(f"src/gov_webui/{filename}:{owner} (external provisioning)")
    missing.extend(unlocked_custody_implementation(root))
    return missing


def unlocked_custody_implementation(root: Path) -> list[str]:
    """Require substantive custody protections as well as public handoffs.

    These AST obligations deliberately describe the reviewed mechanism: pinned
    directory locations, retained file identities, full nested scope and safe
    independent rollback. A check() call alone does not establish custody.
    """
    path = root / "src/gov_webui/provisioning_custody.py"
    if not path.exists():
        return []
    tree = ast.parse(path.read_text())
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    cls = next(
        (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OutputCustody"), None
    )
    methods = {} if cls is None else {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    functions.update({"OutputCustody." + k: v for k, v in methods.items()})
    missing = set()

    def nodes(owner):
        function = functions.get(owner)
        return [] if function is None else list(ast.walk(function))

    def has(owner, expression):
        expected = ast.unparse(ast.parse(expression).body[0])
        return any(ast.unparse(n) == expected for n in nodes(owner))

    def refuses(owner, condition):
        expected = ast.unparse(ast.parse(condition, mode="eval").body)
        return any(
            isinstance(n, ast.If)
            and ast.unparse(n.test) == expected
            and any(
                isinstance(c, ast.Raise)
                and isinstance(c.exc, ast.Call)
                and ast.unparse(c.exc.func) == "WriterLockRequired"
                for statement in n.body
                for c in ast.walk(statement)
            )
            for n in nodes(owner)
        )

    def require(owner, *conditions):
        if not all(conditions):
            missing.add(f"src/gov_webui/provisioning_custody.py:{owner} (external provisioning)")

    require(
        "_safe_path",
        refuses("_safe_path", '".." in path.parts'),
        has("_safe_path", "return path.absolute()"),
    )
    require(
        "_cleanup_failure",
        has(
            "_cleanup_failure",
            "if isinstance(error, WriterLockRequired):\n    return CustodyCleanupError((error, *failures))",
        ),
        has(
            "_cleanup_failure",
            "return ExceptionGroup(_cleanup_message((error, *failures)), [error, *failures])",
        ),
    )
    for name, minimum in {
        "__enter__": 1,
        "_directory": 2,
        "mkdir": 3,
        "create": 2,
        "atomic": 4,
        "_parent": 2,
    }.items():
        owner = "OutputCustody." + name
        checks = [
            n for n in nodes(owner) if isinstance(n, ast.Call) and ast.unparse(n) == "self.check()"
        ]
        require(owner, len(checks) >= minimum)

    # mkdir cannot return creation authority: no method may remove directories
    # or resurrect the old guessed-ownership ledger.
    for name in methods:
        owner = "OutputCustody." + name
        require(
            owner,
            not any(
                (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and (
                        n.func.attr in {"rmdir", "rmtree", "removedirs", "remove"}
                        or (n.func.attr == "unlink" and ast.unparse(n.func) != "self.unlink")
                    )
                )
                or (isinstance(n, ast.Attribute) and n.attr == "_created_dirs")
                for n in nodes(owner)
            ),
        )

    def protected_file_creation(owner, callee):
        function = functions.get(owner)
        if function is None:
            return False
        for index, statement in enumerate(function.body[:-1]):
            if (
                isinstance(statement, ast.Assign)
                and isinstance(statement.value, ast.Call)
                and ast.unparse(statement.value.func) == callee
            ):
                scope = function.body[index + 1]
                return (
                    isinstance(scope, ast.Try)
                    and len(scope.finalbody) == 1
                    and ast.unparse(scope.finalbody[0]) == "os.close(descriptor)"
                    and any(
                        isinstance(n, ast.Call) and ast.unparse(n) == "self._retain(descriptor)"
                        for child in scope.body
                        for n in ast.walk(child)
                    )
                )
        return False

    for name, callee in (("create", "os.open"), ("atomic", "os.open")):
        owner = "OutputCustody." + name
        require(
            owner,
            protected_file_creation(owner, callee),
            has(owner, 'os.fdopen(descriptor, "wb", closefd=False)'),
        )
    for name in ("_directory", "mkdir"):
        owner = "OutputCustody." + name
        calls = [n for n in nodes(owner) if isinstance(n, ast.Call)]
        creates = [n.lineno for n in calls if ast.unparse(n.func) == "os.mkdir"]
        records = [n.lineno for n in calls if ast.unparse(n) == "self._uncertain_dirs.append(path)"]
        pins = [n.lineno for n in calls if ast.unparse(n.func) == "self._pin_created_directory"]
        require(
            owner,
            len(creates) == len(records) == len(pins) == 1 and creates[0] < records[0] < pins[0],
        )
    owner = "OutputCustody.__init__"
    require(
        owner,
        has(owner, "parent.require_targets(self.directory, self.targets)"),
        has(owner, "self._uncertain_dirs = []"),
    )
    owner = "OutputCustody.require_targets"
    require(
        owner,
        refuses(
            owner,
            "not directory.is_relative_to(self.directory) or not set(targets) <= set(self.targets)",
        ),
        has(owner, "self.check()"),
    )
    owner = "OutputCustody.__enter__"
    require(
        owner,
        has(owner, "if self.parent is not None:\n    self.parent.check()\n    return self.parent"),
    )
    owner = "OutputCustody.check"
    require(
        owner,
        has(owner, "if self.parent is not None:\n    return self.parent.check()"),
        has(
            owner,
            "reject_captured_paths(self.directory, *(p for path in self.targets for p in (path.parent, path)))",
        ),
        has(owner, 'reject_captured_paths(Path("/proc/self/fd") / str(descriptor))'),
        refuses(owner, "self._identity(current) != self._identity(opened)"),
        has(owner, "opened = os.fstat(descriptor)"),
        has(
            owner,
            'try:\n    current = path.stat()\nexcept FileNotFoundError as exc:\n    raise WriterLockRequired("provisioning directory disappeared") from exc',
        ),
        all(
            isinstance(n.type, ast.Name) and n.type.id == "FileNotFoundError"
            for n in nodes(owner)
            if isinstance(n, ast.ExceptHandler)
        ),
    )
    owner = "OutputCustody._retain"
    require(
        owner,
        has(owner, "retained = os.dup(descriptor)"),
        has(owner, "self._leases.append(retained)"),
        has(owner, "owned = OwnedEntry(self._identity(os.fstat(retained)), retained)"),
        has(owner, "return owned"),
        has(
            owner,
            "try:\n    owned = OwnedEntry(self._identity(os.fstat(retained)), retained)\n    self._leases.append(retained)\nexcept BaseException:\n    os.close(retained)\n    raise",
        ),
    )
    owner = "OutputCustody._verify_entry"
    require(
        owner,
        has(owner, "current = os.stat(name, dir_fd=parent, follow_symlinks=False)"),
        refuses(owner, "self._identity(current) != owned.identity"),
        refuses(owner, "self._identity(os.fstat(owned.descriptor)) != owned.identity"),
    )
    owner = "OutputCustody._pin_created_directory"
    require(
        owner,
        has(owner, "observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)"),
        has(
            owner,
            "os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent)",
        ),
        refuses(owner, "self._identity(observed) != self._identity(os.fstat(descriptor))"),
        has(owner, "self.check()"),
        not any(
            isinstance(n, ast.Call) and ast.unparse(n.func) == "self._retain" for n in nodes(owner)
        ),
    )
    owner = "OutputCustody._parent"
    require(
        owner,
        refuses(owner, "path not in self.targets"),
        has(owner, "parent = self._directory(path.parent)"),
    )
    owner = "OutputCustody.create"
    require(
        owner,
        has(owner, "owned = self._retain(descriptor)"),
        has(owner, "self._created_files[path] = owned"),
        sum(
            isinstance(n, ast.Call)
            and ast.unparse(n) == "self._verify_entry(parent, path.name, owned)"
            for n in nodes(owner)
        )
        == 2,
    )
    owner = "OutputCustody._verify_stage"
    require(
        owner,
        refuses(owner, "self._identity(metadata) != owned.identity"),
        refuses(
            owner,
            "not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.getuid() or metadata.st_nlink != links",
        ),
        refuses(owner, "os.pread(owned.descriptor, len(content) + 1, 0) != content"),
    )
    owner = "OutputCustody.atomic"
    calls = [n for n in nodes(owner) if isinstance(n, ast.Call)]
    lines = lambda name: sorted(n.lineno for n in calls if ast.unparse(n.func) == name)
    stages, links, syncs, checks, identities = (
        lines(name)
        for name in (
            "self._verify_stage",
            "os.link",
            "os.fsync",
            "self.check",
            "self._verify_entry",
        )
    )
    require(
        owner,
        has(owner, "owned = self._retain(descriptor)"),
        has(
            owner,
            'os.link(Path("/proc/self/fd") / str(owned.descriptor), path.name, dst_dir_fd=parent, follow_symlinks=True)',
        ),
        has(owner, 'os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)'),
        has(owner, "self._created_files[path] = owned"),
        has(owner, "self._verify_stage(owned, content, 0)"),
        has(owner, "self._verify_stage(owned, content, 1)"),
        bool(
            len(stages) == 2
            and len(links) == 1
            and len(identities) == 2
            and len(syncs) == 2
            and syncs[0]
            < stages[0]
            < links[0]
            < identities[0]
            < stages[1]
            < syncs[1]
            < identities[1]
            and any(syncs[0] < line < links[0] for line in checks)
        ),
    )
    owner = "OutputCustody._retain_for_review"
    require(
        owner,
        has(owner, "self._verify_entry(parent, path.name, owned)"),
        has(
            owner,
            "observed = self._identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False))",
        ),
        has(
            owner,
            "raise EntryRetentionRequired(path, owned.identity, observed) from observation_error",
        ),
        has(owner, "error.retained_entry = EntryRetentionRequired(path, owned.identity, None)"),
    )
    owner = "OutputCustody.unlink"
    require(
        owner,
        refuses(owner, "path not in self.targets or path not in self._created_files"),
        has(owner, "self._retain_for_review(path, parent, self._created_files[path])"),
    )
    owner = "OutputCustody._restore_mode"
    require(
        owner,
        has(owner, 'reject_captured_paths(Path("/proc/self/fd") / str(descriptor))'),
        refuses(owner, "self._identity(os.fstat(descriptor)) != identity"),
        has(owner, "os.fchmod(descriptor, mode)"),
    )
    for name, actions in {
        "_rollback": (
            "self.unlink(path)",
            "self._restore_mode(path, mode, identity)",
        ),
        "cleanup_created": ("self.unlink(path)",),
    }.items():
        owner = "OutputCustody." + name
        for action in actions:
            require(
                owner,
                has(
                    owner,
                    "try:\n    "
                    + action
                    + "\nexcept Exception as failure:\n    failures.append(failure)",
                ),
            )
        if name == "_rollback":
            require(
                owner,
                has(owner, "return failures"),
                has(
                    owner,
                    "failures.extend(DirectoryOwnershipUncertain(path) for path in self._uncertain_dirs)",
                ),
            )
        else:
            require(
                owner,
                has(owner, "if failures:\n    raise _cleanup_failure(error, failures) from error"),
            )
    owner = "OutputCustody.__exit__"
    require(
        owner,
        has(owner, "if self.parent is not None:\n    return False"),
        has(
            owner,
            "if isinstance(error, WriterLockRequired):\n    failures = self._rollback()\n    if failures:\n        raise _cleanup_failure(error, failures) from error",
        ),
        has(
            owner,
            "for descriptor in (*self._leases, *self._fds.values()):\n    os.close(descriptor)",
        ),
    )
    return sorted(missing)


def unlocked_intake_boundaries(root: Path) -> list[str]:
    """Intake requires live custody and explicit write/read CLI dispositions."""
    missing = set()
    for filename in ("remediation_intake.py", "remediation_worker.py"):
        source = root / "src/gov_webui" / filename
        if not source.exists():
            continue
        tree = ast.parse(source.read_text())
        functions = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                functions.update(
                    {
                        node.name + "." + n.name: n
                        for n in node.body
                        if isinstance(n, ast.FunctionDef)
                    }
                )

        def nodes(owner):
            return list(ast.walk(functions[owner])) if owner in functions else []

        def has(owner, statement):
            expected = ast.unparse(ast.parse(statement).body[0])
            return any(ast.unparse(n) == expected for n in nodes(owner))

        def count(owner, expression):
            expected = ast.unparse(ast.parse(expression, mode="eval").body)
            return sum(isinstance(n, ast.Call) and ast.unparse(n) == expected for n in nodes(owner))

        def require(owner, *conditions):
            if not all(conditions):
                missing.add(f"src/gov_webui/{filename}:{owner} (intake status custody)")

        status = "status" if filename == "remediation_intake.py" else "intake-status"
        serve = "serve" if filename == "remediation_intake.py" else "intake-serve"
        require(
            "main",
            count("main", f"intake.cycle(inspect_only=args.operation == {status!r})") == 1,
            count("main", "RemediationIntake(args.config)") == 1,
            has("main", f"if args.operation != {serve!r}:\n    return 0"),
            has("main", 'time.sleep(intake.data["poll_seconds"])'),
        )
        if filename == "remediation_worker.py":
            require(
                "main",
                any(
                    isinstance(n, ast.If)
                    and ast.unparse(n.test) == "args.operation.startswith('intake-')"
                    and any(
                        isinstance(c, ast.Call) and ast.unparse(c.func) == "intake.cycle"
                        for s in n.body
                        for c in ast.walk(s)
                    )
                    for n in nodes("main")
                ),
            )
            continue

        owner = "read_bounded"
        require(
            owner,
            has(owner, "if owner_mode is not None:\n    flags |= os.O_NOATIME"),
            has(
                owner,
                'if owner_mode is not None and (before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != owner_mode):\n    raise ValueError("intake file ownership or mode differs")',
            ),
        )
        require(
            "read_bounded",
            has("read_bounded", 'os.fdopen(fd, "rb", closefd=False)'),
            any(
                isinstance(n, ast.Try)
                and len(n.finalbody) == 1
                and ast.unparse(n.finalbody[0]) == "os.close(fd)"
                and any(
                    isinstance(c, ast.Call) and ast.unparse(c.func) == "os.fdopen"
                    for statement in n.body
                    for c in ast.walk(statement)
                )
                for n in nodes("read_bounded")
            ),
        )
        require(
            "RemediationIntake.cycle",
            has("RemediationIntake.cycle", "read_bounded(target, owner_mode=0o600)"),
        )
        owner = "_StatusCustody.check"
        require(
            owner,
            has(owner, "super().check()"),
            has(
                owner,
                'if self.directory in self._fds:\n    metadata = os.fstat(self._fds[self.directory])\n    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:\n        raise WriterLockRequired("status directory ownership or mode differs")',
            ),
        )
        owner = "_StatusCustody._directory"
        require(
            owner,
            count(owner, "self.check()") == 3,
            has(
                owner, "os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)"
            ),
            has(
                owner,
                "os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent)",
            ),
            has(owner, "self._fds[path] = descriptor"),
            not any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in {"mkdir", "chmod", "fchmod", "unlink", "rmdir"}
                for n in nodes(owner)
            ),
        )
        owner = "_validate_status"
        require(
            owner,
            has(
                owner,
                'if (not isinstance(row, dict) or {k: v for k, v in row.items() if k != "updated_at"} != expected or not isinstance(row.get("updated_at"), str)):\n    raise ValueError("existing intake status differs")',
            ),
            has(owner, 'datetime.fromisoformat(row["updated_at"])'),
        )
        owner = "_existing_status"
        require(
            owner,
            count(owner, "custody.check()") == 3,
            count(owner, "custody._verify_entry(parent, path.name, owned)") == 2,
            has(owner, "observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)"),
            has(
                owner,
                'if not _fact_metadata_matches(observed, 0o600, 1) or observed.st_size > 64_000:\n    raise ValueError("invalid existing intake status")',
            ),
            has(
                owner,
                "os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOATIME, dir_fd=parent)",
            ),
            has(
                owner,
                'if _fact_signature(observed) != _fact_signature(opened):\n    raise WriterLockRequired("status identity changed during open")',
            ),
            has(owner, "raw = os.pread(descriptor, 64_001, 0)"),
            has(
                owner,
                'if len(raw) != opened.st_size:\n    raise WriterLockRequired("status changed during read")',
            ),
            has(owner, "row = _validate_status(json.loads(raw), expected)"),
            has(owner, "owned = OwnedEntry(custody._identity(opened), descriptor)"),
            has(owner, "os.fsync(descriptor)"),
            has(owner, "os.fsync(parent)"),
            has(
                owner,
                'if (_fact_signature(opened) != _fact_signature(os.fstat(descriptor)) or _fact_signature(opened) != _fact_signature(current) or os.pread(descriptor, 64_001, 0) != raw):\n    raise WriterLockRequired("status changed during inspection")',
            ),
            any(
                isinstance(n, ast.Try)
                and len(n.finalbody) == 1
                and ast.unparse(n.finalbody[0]) == "os.close(descriptor)"
                for n in nodes(owner)
            ),
        )
        owner = "_publish_status"
        require(
            owner,
            has(owner, "reject_captured_paths(path.parent, path)"),
            has(owner, "_StatusCustody(path.parent, (path,))"),
            has(owner, "path, parent = custody._parent(path)"),
            count(owner, "custody.check()") == 4,
            count(owner, "_existing_status(custody, path, parent, expected)") == 2,
            has(
                owner, 'os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)'
            ),
            has(owner, 'os.fdopen(descriptor, "wb", closefd=False)'),
            has(owner, "owned = custody._retain(descriptor)"),
            has(owner, "_publish_fact(custody, path, parent, owned, content, 0o600)"),
            has(owner, "custody._verify_entry(parent, path.name, owned)"),
            has(owner, "_check_fact_stage(custody, owned, content, 0o600, 1)"),
            has(owner, "os.fsync(descriptor)"),
            has(owner, "os.fsync(parent)"),
            any(
                isinstance(n, ast.Try)
                and len(n.finalbody) == 1
                and ast.unparse(n.finalbody[0]) == "os.close(descriptor)"
                and any(
                    isinstance(c, ast.Call) and ast.unparse(c) == "custody._retain(descriptor)"
                    for s in n.body
                    for c in ast.walk(s)
                )
                for n in nodes(owner)
            ),
        )
        # Require guard order around the anonymous stage, publication and barrier.
        calls = sorted((n for n in nodes(owner) if isinstance(n, ast.Call)), key=lambda n: n.lineno)
        labels = [
            ast.unparse(n.func)
            for n in calls
            if ast.unparse(n.func)
            in {
                "custody.check",
                "os.open",
                "_publish_fact",
                "os.fsync",
                "custody._verify_entry",
                "_check_fact_stage",
            }
        ]
        require(
            owner,
            labels
            == [
                "custody.check",
                "os.open",
                "custody.check",
                "os.fsync",
                "custody.check",
                "_publish_fact",
                "os.fsync",
                "custody.check",
                "custody._verify_entry",
                "_check_fact_stage",
            ],
        )
        owner = "RemediationIntake.cycle"
        branches = [
            n
            for n in nodes(owner)
            if isinstance(n, ast.If) and ast.unparse(n.test) == "inspect_only"
        ]
        require(
            owner,
            len(branches) == 1
            and len(branches[0].orelse) == 1
            and ast.unparse(branches[0].orelse[0]) == "row = _publish_status(target, expected)"
            and not any(
                isinstance(c, ast.Call)
                and ast.unparse(c.func) in {"_publish_status", "_StatusCustody"}
                for s in branches[0].body
                for c in ast.walk(s)
            ),
            any(
                isinstance(n, ast.ExceptHandler)
                and isinstance(n.type, ast.Tuple)
                and {
                    "OSError",
                    "ValueError",
                    "TypeError",
                    "KeyError",
                    "WriterLockRequired",
                    "ControllerRefusal",
                }
                <= {ast.unparse(v) for v in n.type.elts}
                for n in nodes(owner)
            ),
        )
    return sorted(missing)


def unlocked_controller_fact_boundaries(root: Path) -> list[str]:
    """Audit direct immutable facts and their canonical wrapper, not just sinks."""
    path = root / "src/gov_webui/remediation_controllers.py"
    if not path.exists():
        return []
    functions = {
        n.name: n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)
    }
    missing = set()

    def nodes(owner):
        return list(ast.walk(functions[owner])) if owner in functions else []

    def has(owner, statement):
        expected = ast.unparse(ast.parse(statement).body[0])
        return any(ast.unparse(n) == expected for n in nodes(owner))

    def count(owner, expression):
        expected = ast.unparse(ast.parse(expression, mode="eval").body)
        return sum(isinstance(n, ast.Call) and ast.unparse(n) == expected for n in nodes(owner))

    def require(owner, *conditions):
        if not all(conditions):
            missing.add(
                f"src/gov_webui/remediation_controllers.py:{owner} (controller fact custody)"
            )

    owner = "install_bytes"
    body = (
        []
        if owner not in functions
        else [
            n
            for n in functions[owner].body
            if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
        ]
    )
    require(
        owner,
        bool(body and ast.unparse(body[0]) == "reject_captured_paths(path.parent, path)"),
        has(owner, "OutputCustody(path.parent, (path,))"),
        has(owner, "path, parent = custody._parent(path)"),
        has(owner, 'os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)'),
        has(owner, 'os.fdopen(descriptor, "wb", closefd=False)'),
        has(owner, "owned = custody._retain(descriptor)"),
        has(owner, "_publish_fact(custody, path, parent, owned, content, mode)"),
        count(owner, "custody.check()") == 4,
        count(owner, "_existing_fact(custody, path, parent, content, mode)") == 2,
        has(owner, "custody._verify_entry(parent, path.name, owned)"),
        has(owner, "_check_fact_stage(custody, owned, content, mode, 1)"),
        has(owner, "os.fsync(descriptor)"),
        has(owner, "os.fsync(parent)"),
        any(
            isinstance(n, ast.Try)
            and len(n.finalbody) == 1
            and ast.unparse(n.finalbody[0]) == "os.close(descriptor)"
            and any(
                isinstance(c, ast.Call) and ast.unparse(c) == "custody._retain(descriptor)"
                for statement in n.body
                for c in ast.walk(statement)
            )
            for n in nodes(owner)
        ),
    )
    owner = "_publish_fact"
    require(
        owner,
        count(owner, "custody.check()") == 2,
        has(owner, "_check_fact_stage(custody, owned, content, mode, 0)"),
        has(owner, "_check_fact_stage(custody, owned, content, mode, 1)"),
        has(
            owner,
            'os.link(Path("/proc/self/fd") / str(owned.descriptor), path.name, dst_dir_fd=parent, follow_symlinks=True)',
        ),
        has(owner, "custody._created_files[path] = owned"),
        has(owner, "custody._verify_entry(parent, path.name, owned)"),
    )
    # The source inode's link count is zero before publication and exactly one
    # afterward. A source pathname fallback would reintroduce substitution/aliasing.
    calls = [n for n in nodes(owner) if isinstance(n, ast.Call)]
    guard_lines = sorted(n.lineno for n in calls if ast.unparse(n.func) == "custody.check")
    stage_lines = sorted(n.lineno for n in calls if ast.unparse(n.func) == "_check_fact_stage")
    link_lines = [n.lineno for n in calls if ast.unparse(n.func) == "os.link"]
    require(
        owner,
        bool(
            len(guard_lines) == len(stage_lines) == 2
            and len(link_lines) == 1
            and guard_lines[0] < stage_lines[0] < link_lines[0] < stage_lines[1] < guard_lines[1]
        ),
    )
    owner = "_check_fact_stage"
    require(
        owner,
        has(owner, "metadata = os.fstat(owned.descriptor)"),
        has(
            owner,
            'if (custody._identity(metadata) != owned.identity or not _fact_metadata_matches(metadata, mode, links) or metadata.st_size != len(content) or os.pread(owned.descriptor, len(content) + 1, 0) != content):\n    raise WriterLockRequired("controller fact staging identity or content changed")',
        ),
    )
    require(
        "_fact_signature",
        has(
            "_fact_signature",
            "return (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_nlink, metadata.st_uid, metadata.st_size, metadata.st_atime_ns, metadata.st_mtime_ns, metadata.st_ctime_ns)",
        ),
    )
    owner = "_fact_metadata_matches"
    require(
        owner,
        has(
            owner,
            "return (stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == links and metadata.st_uid == os.getuid() and stat.S_IMODE(metadata.st_mode) == mode)",
        ),
    )
    owner = "_existing_fact"
    require(
        owner,
        has(owner, "observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)"),
        has(
            owner,
            "os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOATIME, dir_fd=parent)",
        ),
        has(
            owner,
            'if not _fact_metadata_matches(observed, mode, 1):\n    raise ControllerRefusal("conflicting immutable controller fact")',
        ),
        has(
            owner,
            'if _fact_signature(observed) != _fact_signature(opened):\n    raise WriterLockRequired("controller fact identity changed during open")',
        ),
        has(
            owner,
            'if opened.st_size != len(content) or os.pread(descriptor, len(content) + 1, 0) != content:\n    raise ControllerRefusal("conflicting immutable controller fact")',
        ),
        has(
            owner,
            'if (_fact_signature(opened) != _fact_signature(os.fstat(descriptor)) or _fact_signature(opened) != _fact_signature(current) or os.pread(descriptor, len(content) + 1, 0) != content):\n    raise WriterLockRequired("controller fact changed during inspection")',
        ),
        count(owner, "custody._verify_entry(parent, path.name, entry)") == 2,
        count(owner, "custody.check()") == 3,
        has(owner, "os.fsync(descriptor)"),
        has(owner, "os.fsync(parent)"),
        any(
            isinstance(n, ast.Try)
            and len(n.finalbody) == 1
            and ast.unparse(n.finalbody[0]) == "os.close(descriptor)"
            for n in nodes(owner)
        ),
    )
    require("install", has("install", 'return install_bytes(path, canonical(value) + b"\\n")'))
    return sorted(missing)


def unlocked_monitor_boundaries(root: Path) -> list[str]:
    path = root / "tools/monitoring/synthetic_status.py"
    if not path.exists():
        return []
    functions = {
        n.name: n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)
    }
    missing = []
    writer = functions.get("atomic_write")
    calls = [] if writer is None else [n for n in ast.walk(writer) if isinstance(n, ast.Call)]
    guards = sorted(
        (n for n in calls if ast.unparse(n.func) == "reject_captured_paths"),
        key=lambda n: n.lineno,
    )
    stages = [n for n in calls if ast.unparse(n.func) == "tempfile.NamedTemporaryFile"]
    publishes = [n for n in calls if ast.unparse(n.func) == "os.replace"]
    mkdirs = [n for n in calls if ast.unparse(n.func) == "path.parent.mkdir"]
    if not (
        writer is not None
        and len(guards) == 3
        and len(stages) == len(publishes) == len(mkdirs) == 1
        and ast.unparse(writer.body[0]) == "reject_captured_paths(path.parent, path)"
        and ast.unparse(guards[1])
        == ast.unparse(guards[2])
        == "reject_captured_paths(path.parent, path, directory)"
        and guards[0].lineno < mkdirs[0].lineno < guards[1].lineno < stages[0].lineno
        and stages[0].end_lineno < guards[2].lineno < publishes[0].lineno
    ):
        missing.append("tools/monitoring/synthetic_status.py:atomic_write (external output)")
    main = functions.get("main")
    calls = [] if main is None else [n for n in ast.walk(main) if isinstance(n, ast.Call)]
    guards = [
        n
        for n in calls
        if ast.unparse(n) == "reject_captured_paths(args.output.parent, args.output)"
    ]
    parses = [n for n in calls if ast.unparse(n.func) == "parser.parse_args"]
    projects = [n for n in calls if ast.unparse(n.func) == "project_records"]
    handoffs = [n for n in calls if ast.unparse(n) == "atomic_write(args.output, text)"]
    if not (
        len(guards) == len(parses) == len(projects) == len(handoffs) == 1
        and parses[0].lineno < guards[0].lineno < projects[0].lineno < handoffs[0].lineno
    ):
        missing.append("tools/monitoring/synthetic_status.py:main (external output)")
    return missing


OWNER_PATTERN = re.compile(r"`((?:src/gov_webui|tools)/[^`:]+\.py):([^`:]+)`")
REQUIRED_COLUMNS = (
    "operation",
    "entry point",
    "state",
    "validation/publication",
    "lock",
    "recovery",
    "compatibility",
    "evidence",
    "census owners",
)


@dataclass(frozen=True)
class Sink:
    path: str
    line: int
    owner: str
    name: str

    @property
    def owner_key(self) -> str:
        return f"{self.path}:{self.owner}"

    def render(self) -> str:
        return f"{self.path}:{self.line}:{self.owner}:{self.name}"


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _mutating_open(node: ast.Call, name: str) -> bool:
    if name == "fdopen" or isinstance(node.func, ast.Name):
        candidates = node.args[1:2]
    else:
        candidates = node.args[:2]
    keyword_modes = [keyword.value for keyword in node.keywords if keyword.arg == "mode"]
    if keyword_modes:
        candidates = keyword_modes
    for mode in candidates:
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            if any(flag in mode.value for flag in "wax+"):
                return True
        else:
            return True
    return False


def _owner_name(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    current = node
    owner = None
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef):
            owner = current
            break
    if owner is None:
        return "<module>"
    parts = [owner.name]
    current = owner
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            parts.append(current.name)
    return ".".join(reversed(parts))


def mutation_owners(path: Path) -> Iterator[tuple[int, str, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name not in MUTATION_NAMES and name not in {"open", "fdopen"}:
            continue
        if name in {"open", "fdopen"} and not _mutating_open(node, name):
            continue
        yield node.lineno, _owner_name(node, parents), name


def discover_sinks(root: Path) -> list[Sink]:
    source_root = root / "src" / "gov_webui"
    if not source_root.is_dir():
        raise ValueError(f"production source directory does not exist: {source_root}")
    paths = list(source_root.rglob("*.py"))
    tools_root = root / "tools"
    if tools_root.is_dir():
        paths.extend(
            path
            for path in tools_root.rglob("*.py")
            if path.name != "audit_writers.py"
            and not path.name.startswith("test_")
            and "playwright" not in path.relative_to(tools_root).parts
        )
    sinks = []
    for path in sorted(paths):
        relative = path.relative_to(root).as_posix()
        for line, owner, name in mutation_owners(path):
            sinks.append(Sink(relative, line, owner, name))
    return sinks


def matrix_classifications(path: Path) -> tuple[int, set[str], list[str]]:
    if not path.is_file():
        raise ValueError(f"writer matrix does not exist: {path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    header_index = None
    columns: list[str] = []
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            continue
        candidate = [cell.strip().lower() for cell in line.strip().strip("|").split("|")]
        if all(column in candidate for column in REQUIRED_COLUMNS):
            header_index = index
            columns = candidate
            break
    if header_index is None:
        raise ValueError("writer matrix has no table with all required columns")
    operation_column = columns.index("operation")
    owner_column = columns.index("census owners")
    rows = 0
    owners = set()
    unsupported = []
    for line in lines[header_index + 1 :]:
        if not line.lstrip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != len(columns):
            raise ValueError(f"writer matrix row has the wrong number of cells: {line}")
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        rows += 1
        owners.update(OWNER_PATTERN.findall(cells[owner_column]))
        if any(
            "**blocked**" in cell.lower() or "unsupported -> refuse verification" in cell.lower()
            for cell in cells
        ):
            unsupported.append(cells[operation_column])
    return rows, {f"{path}:{owner}" for path, owner in owners}, unsupported


def audit(root: Path, matrix: Path) -> int:
    try:
        unlocked = (
            unlocked_creative_boundaries(root)
            + unlocked_adapter_boundaries(root)
            + unlocked_monitor_boundaries(root)
            + unlocked_provisioning_boundaries(root)
        )
        sinks = discover_sinks(root)
        rows, classifications, unsupported = matrix_classifications(matrix)
    except (OSError, SyntaxError, ValueError) as error:
        print(f"AUDIT ERROR: {error}", file=sys.stderr)
        return 2
    known_owners = {sink.owner_key for sink in sinks}
    unclassified = [sink for sink in sinks if sink.owner_key not in classifications]
    stale = sorted(classifications - known_owners)
    for boundary in unlocked:
        print(f"UNLOCKED {boundary}")
    for sink in unclassified:
        print(f"UNCLASSIFIED {sink.render()}")
    for owner in stale:
        print(f"STALE {owner}")
    for operation in unsupported:
        print(f"UNSUPPORTED {operation}")
    print(
        f"Census: {len(sinks)} low-level calls, {len(known_owners)} owners, "
        f"{rows} matrix rows, {len(classifications)} classified owners"
    )
    if unclassified or stale or unlocked:
        print(
            f"FAIL: {len(unclassified)} unclassified calls, {len(stale)} stale owners, "
            f"{len(unlocked)} unlocked public boundaries"
        )
        return 1
    print("PASS: every discovered low-level mutation call is classified")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--matrix", type=Path, required=True)
    args = parser.parse_args()
    matrix = args.matrix if args.matrix.is_absolute() else args.root / args.matrix
    return audit(args.root.resolve(), matrix)


if __name__ == "__main__":
    raise SystemExit(main())
