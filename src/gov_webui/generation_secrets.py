# SPDX-License-Identifier: Apache-2.0
"""Create separately recoverable secrets for durable generation."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gov_webui.evidence_store import create_keyring
from gov_webui.provisioning_custody import OutputCustody


_RING_PKCS8_PREFIX = bytes.fromhex("3051020101300506032b657004220420")
_RING_PUBLIC_PREFIX = bytes.fromhex("812100")


def _create_ring_identity(path: Path, *, custody: OutputCustody) -> bytes:
    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    custody.check()
    custody.create(path, _RING_PKCS8_PREFIX + seed + _RING_PUBLIC_PREFIX + public)
    return public


def _principal(role: str, public: bytes) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            b"marginalia.ag-ng.provider-rpc-principal/v1\0" + role.encode("ascii") + b"\0" + public
        ).hexdigest()
    )


def create_generation_secrets(directory: Path, *, key_id: str, _custody=None) -> tuple[Path, Path]:
    """Create both files once, outside the data/backup root."""
    issuer = directory / "marginalia-ag-issuer.pk8"
    evidence = directory / "marginalia-evidence-keys.json"
    with OutputCustody(directory, (issuer, evidence), parent=_custody) as custody:
        custody.mkdir(directory, chmod=True)
        if any(path.exists() or path.is_symlink() for path in (issuer, evidence)):
            raise FileExistsError(
                "generation secret files already exist; refusing partial replacement"
            )
        custody.check()
        _create_ring_identity(issuer, custody=custody)
        try:
            custody.check()
            create_keyring(evidence, key_id=key_id, _custody=custody)
        except Exception as error:
            custody.cleanup_created((issuer,), error)
            raise
    return issuer, evidence


def create_provider_rpc_identities(directory: Path, *, _custody=None) -> tuple[Path, Path, Path]:
    """Create isolated providerd/providerctl keys plus non-secret public metadata."""
    providerd_dir = directory / "providerd"
    providerctl_dir = directory / "providerctl"
    metadata = directory / "provider-identities.json"
    targets = (providerd_dir / "rpc.pk8", providerctl_dir / "rpc.pk8", metadata)
    with OutputCustody(directory, targets, parent=_custody) as custody:
        custody.mkdir(directory, chmod=True)
        if any(path.exists() or path.is_symlink() for path in targets):
            raise FileExistsError(
                "provider RPC identity files already exist; refusing partial replacement"
            )
        for child in (providerd_dir, providerctl_dir):
            custody.mkdir(child, exclusive=True)
        created: list[Path] = []
        try:
            providerd_public = _create_ring_identity(targets[0], custody=custody)
            created.append(targets[0])
            providerctl_public = _create_ring_identity(targets[1], custody=custody)
            created.append(targets[1])
            document = {
                "schema": "marginalia.ag-ng-provider-identities/v1",
                "providerctl": {
                    "key_id": "marginalia-providerctl.v1",
                    "principal": _principal("providerctl", providerctl_public),
                    "public_key": base64.urlsafe_b64encode(providerctl_public)
                    .rstrip(b"=")
                    .decode(),
                },
                "providerd": {
                    "key_id": "marginalia-providerd.v1",
                    "principal": _principal("providerd", providerd_public),
                    "public_key": base64.urlsafe_b64encode(providerd_public).rstrip(b"=").decode(),
                },
            }
            custody.check()
            custody.create(
                metadata,
                json.dumps(document, sort_keys=True, separators=(",", ":")).encode() + b"\n",
            )
            created.append(metadata)
        except Exception as error:
            custody.cleanup_created(created, error)
            raise
    return targets


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--key-id", default="marginalia-evidence-v1")
    parser.add_argument("--provider-identities-only", action="store_true")
    arguments = parser.parse_args()
    directory = arguments.directory
    rpc_targets = (
        directory / "providerd/rpc.pk8",
        directory / "providerctl/rpc.pk8",
        directory / "provider-identities.json",
    )
    all_targets = (
        directory / "marginalia-ag-issuer.pk8",
        directory / "marginalia-evidence-keys.json",
        *rpc_targets,
    )
    targets = rpc_targets if arguments.provider_identities_only else all_targets
    try:
        with OutputCustody(directory, targets) as custody:
            if arguments.provider_identities_only:
                custody.mkdir(directory, chmod=True)
                custody.check()
                providerd, providerctl, metadata = create_provider_rpc_identities(
                    arguments.directory, _custody=custody
                )
                created = (providerd, providerctl, metadata)
            else:
                expected = (
                    arguments.directory / "marginalia-ag-issuer.pk8",
                    arguments.directory / "marginalia-evidence-keys.json",
                    arguments.directory / "providerd" / "rpc.pk8",
                    arguments.directory / "providerctl" / "rpc.pk8",
                    arguments.directory / "provider-identities.json",
                )
                if any(path.exists() for path in expected):
                    raise FileExistsError(
                        "deployment secret files already exist; refusing partial replacement"
                    )
                custody.mkdir(directory, chmod=True)
                custody.check()
                issuer, evidence = create_generation_secrets(
                    arguments.directory, key_id=arguments.key_id, _custody=custody
                )
                try:
                    custody.check()
                    providerd, providerctl, metadata = create_provider_rpc_identities(
                        arguments.directory, _custody=custody
                    )
                except Exception as error:
                    custody.cleanup_created((issuer, evidence), error)
                    raise
                created = (issuer, evidence, providerd, providerctl, metadata)
    except Exception as exc:
        sys.stderr.write(f"generation secret creation refused: {exc}\n")
        return 1
    for path in created:
        print(f"created {path}")
    print("Keep a separate recoverable copy; data-volume backups intentionally omit these files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
