# Marginalia ag-ng appliance distribution

The supported distribution is one immutable OCI image used by a versioned
multi-service Docker Compose deployment. The classic single-container launcher
and installer fail closed.

## Source installation

Source build is the primary installation path. Clone or copy the Marginalia
release plus ag-ng and Docket, then verify exact current objects for a fresh
installation:

```bash
git -C /path/to/ag-ng rev-parse HEAD
git -C /path/to/docket rev-parse HEAD
test "$(git -C /path/to/ag-ng rev-parse HEAD)" = "$(cat AG_NG_CONTRACT_COMMIT)"
test "$(git -C /path/to/docket rev-parse HEAD)" = "$(cat DOCKET_CONTRACT_COMMIT)"
export MARGINALIA_AG_NG_SOURCE_DIR=/path/to/ag-ng
export MARGINALIA_DOCKET_SOURCE_DIR=/path/to/docket
./sync-deps.sh
./start.sh
```

`start.sh` uses the build overlay and defaults every service and its build
metadata to `marginalia:local`. Existing development worktrees may name another
branch when the exact objects are present; synchronization archives the pinned
objects instead of copying working-tree changes. A separately qualified
provider successor is deployment evidence, not a replacement for these build
pins. There is no active GHCR installation claim or image-publishing workflow.
A future publication requires separate owner approval and a new qualified,
commit-pinned workflow.

## Image contents

- Marginalia `0.1.0`;
- ag-ng `a73c6a1653a8f056a6798ad36fd1c4dc23430968`;
- Docket `181589f910b76030b312d6478bd0ac813a630855`;
- vendored read-only `receipt-v1` `0.1.0`;
- Codex CLI `0.146.1`;
- `ag-providerd`, `ag-providerctl`, `ag-loopctl`, and `docket`.

The image must not contain the `agent-governor` or `receipt-kernel` Python
distributions. The Dockerfile and CI assert this.

## Release order

1. Freeze and commit the candidate.
2. Build from that exact commit and record its OCI digest and labels.
3. Validate that digest in an isolated deployment, including provider RPC,
   Docket recovery, browser reliability cases, backup/key restore, and
   previous-image read/write compatibility.
4. Repair only by creating a new committed candidate and rerunning affected
   validation.
5. With separate production approval, deploy the already-qualified digest.
6. Record acceptance in a later documentation-only commit.

No production image is built from uncommitted work.

## Deployment inputs

The operator provides an ignored `.env` plus two owner-only directories:

```text
config/providers.json
config/providerd.toml
config/providerctl.toml
secrets/marginalia-ag-issuer.pk8
secrets/marginalia-evidence-keys.json
secrets/provider-identities.json
secrets/providerctl/rpc.pk8
secrets/providerd/rpc.pk8
secrets/providerd/<provider-credential>
```

All files are `0600`; directories are `0700`. Provider credentials never enter
`.env`, Git, the web container, project exports, or data-volume backups. See
[MODEL_PROVIDERS.md](MODEL_PROVIDERS.md) and
[EVIDENCE-SECURITY.md](gate3/EVIDENCE-SECURITY.md).

## Previous-image compatibility and rollback

The compatibility participant is exact source commit
`b46e9d3cf295af82fd6453c885cf6b03be52d3c3`, not a mutable branch or an
assumption based on additive fields. CI checks it out into `_previous_image`
and runs `tests/test_previous_image_compatibility.py` with
`MARGINALIA_PREVIOUS_IMAGE_DIR` set to that directory. An archived local
participant must contain `PREVIOUS_IMAGE_COMMIT` with the same identity.

The fixtures exercise v2 exports and checkpoints, working copies and revision
provenance, completed canon promotion and session deletion, public prompt
drafts, generation schema 6, and attempt schema 1. Separate old-source
subprocesses read v2 and write artifacts, canon, project/library, sessions,
drafts, generation settings, and attempt rows. Fresh current-source stores
then reopen the results. The quiescence wrapper reconciles current canon and
session recovery, validates preflight, and refuses unresolved promotion
intents, tombstones, native custody, or library migration receipts before an
old writer starts. Mixed old/new writers remain unsupported.

These are isolated source-compatibility tests, not production rollback or
acceptance evidence. Hosted CI remains a separate external witness.

## Acceptance boundary

A clean qualification deployment must prove:

- every service uses the candidate digest;
- both pinned source identities are embedded and correct;
- config parsers accept root-owned in-container copies and reject unsafe input;
- providerd/providerctl completes a real cross-process request;
- Docket preserves one attempt across worker restart and lost acknowledgement;
- reload, double-submit, two-tab acceptance, canon/guidance races, kill-switch,
  context maintenance, synthetic probe, and evidence expiry behave as specified;
- the previous image can read and write the upgraded state, and the candidate
  can read the result;
- a separately restored key decrypts a restored evidence sample;
- backup retention is documented as retaining old ciphertext even after live
  evidence-body expiry.

Production deployment is a separate decision. For the current migration it is
also blocked until the previously exposed OpenRouter credential is revoked and
replaced by a file mounted only into ag-providerd.
