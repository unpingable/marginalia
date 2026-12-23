"""Fixed admitted helper entrypoint; no user/model path or command selection."""

from pathlib import Path
from dataclasses import asdict
import hashlib
import json
import os
import re
import tempfile
from .household_cut import (
    capture_current_cut,
    initialize_derivative,
    canonical,
    CutRefusal,
    input_inventory,
    sqlite_snapshot,
    root_fd,
    digest,
)


def main():
    from gov_webui.remediation_boundaries import strict_json

    request = strict_json(Path("/runner/request.json").read_bytes())
    receipt_owner = Path("/receipt").lstat()
    if os.geteuid() != 0 or receipt_owner.st_uid != 0 or receipt_owner.st_mode & 0o777 != 0o700:
        raise CutRefusal("fixed helper/controller receipt custody owner differs")
    fields = {
        "schema",
        "phase",
        "action_id",
        "target_profile_digest",
        "authority_sha256",
        "maximum_bytes",
        "context_id",
        "native_descriptor",
        "producers",
    }
    if (
        not isinstance(request, dict)
        or set(request) != fields
        or request["schema"] != "marginalia.household-helper-request/v1"
    ):
        raise CutRefusal("fixed helper request invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", request["action_id"]) or any(
        not re.fullmatch(r"sha256:[0-9a-f]{64}", request[k])
        for k in ["target_profile_digest", "authority_sha256"]
    ):
        raise CutRefusal("fixed helper identity binding invalid")
    if type(request["maximum_bytes"]) is not int or not 0 < request["maximum_bytes"] <= 2147483648:
        raise CutRefusal("fixed helper allocation bound invalid")
    if request["phase"] in {"input-before", "input-after"}:
        if request["producers"] is not None or request["native_descriptor"] is not None:
            raise CutRefusal("input inventory has unrelated native authority")
        result = input_inventory(Path("/live-data"), maximum_bytes=request["maximum_bytes"])
    elif request["phase"] == "native-inventory":
        from gov_webui.remediation_fence import (
            NativeDispatchInventory,
            StoppedProducers,
        )
        from gov_webui.remediation_retirement import NamespaceStoppedContainer

        p = request["producers"]
        if not isinstance(p, dict) or set(p) != {
            "web",
            "synthetic",
            "generation",
            "original_provider_container_id",
            "admitted_identity_sha256",
            "queued_custody_before",
            "queued_custody_after",
        }:
            raise CutRefusal("fixed original producers missing")
        producers = StoppedProducers(
            **{
                **p,
                **{
                    k: NamespaceStoppedContainer(**p[k]) for k in ("web", "synthetic", "generation")
                },
            }
        )
        descriptor = request["native_descriptor"]
        if not isinstance(descriptor, dict) or set(descriptor) != {
            "identity",
            "sqlite_schema_sha256",
        }:
            raise CutRefusal("fixed native inventory descriptor invalid")
        source = root_fd(Path("/live-native"))
        try:
            with tempfile.TemporaryDirectory(prefix="native-census-") as temporary:
                database, snapshot = sqlite_snapshot(
                    source, "providerd.db", Path(temporary), maximum_bytes=25165824
                )
                proof = NativeDispatchInventory.inspect(
                    database,
                    expected_identity=descriptor["identity"],
                    expected_sqlite_schema_sha256=descriptor["sqlite_schema_sha256"],
                    producers=producers,
                )
                # Query inode/dev belong to the private temporary snapshot.
                # Original source identities remain distinct; never relabel them.
                result = {
                    "schema": "marginalia.household-native-snapshot-proof/v1",
                    "source_fileset": snapshot,
                    "snapshot_inventory": asdict(proof),
                    "source_descriptor_sha256": digest(descriptor),
                    "producer_fence_sha256": producers.digest,
                    "source_bytes_unchanged": True,
                }
        finally:
            os.close(source)
    elif request["phase"] == "capture-cut":
        if request["producers"] is not None or request["native_descriptor"] is not None:
            raise CutRefusal("capture request has unrelated native authority")
        result = capture_current_cut(
            Path("/live-data"),
            Path("/live-native"),
            Path("/custody"),
            maximum_bytes=request["maximum_bytes"],
        )
    elif request["phase"] in {"candidate-init", "predecessor-init"}:
        if request["producers"] is not None or request["native_descriptor"] is not None:
            raise CutRefusal("initializer request has unrelated native authority")
        result = initialize_derivative(
            Path("/data"),
            maximum_bytes=request["maximum_bytes"],
            context_id=request["context_id"],
        )
    else:
        raise CutRefusal("fixed helper phase invalid")
    receipt = {
        "schema": "marginalia.household-helper-result/v1",
        "request_sha256": "sha256:" + hashlib.sha256(canonical(request)).hexdigest(),
        "action_id": request["action_id"],
        "phase": request["phase"],
        "target_profile_digest": request["target_profile_digest"],
        "authority_sha256": request["authority_sha256"],
        "result": result,
    }
    path = Path("/receipt/result.json")
    raw = canonical(receipt) + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    # Deliberately content-free; private exact result is already in custody.
    print(
        json.dumps(
            {
                "schema": "marginalia.household-helper-terminal/v1",
                "action_id": request["action_id"],
                "phase": request["phase"],
                "receipt_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
            },
            separators=(",", ":"),
        )
    )


if __name__ == "__main__":
    main()
