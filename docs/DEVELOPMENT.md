# Developing Marginalia

Marginalia is an ag-ng-only fiction application. The runtime path is:

```text
browser -> Marginalia -> GenerationStore -> Docket executor
        -> ag-providerctl -> ag-providerd -> model provider
        -> encrypted candidate -> Marginalia acceptance CAS
```

See [AG_CONTRACT.md](../AG_CONTRACT.md) and
[ARCHITECTURE.md](../ARCHITECTURE.md) for ownership and correctness contracts.

## Exact companion sources

Use checkouts containing the qualified objects:

```text
ag-ng       a73c6a1653a8f056a6798ad36fd1c4dc23430968
Docket      181589f910b76030b312d6478bd0ac813a630855
```

For a fresh source installation, clone or copy both repositories and verify
that their current objects equal the contract files before building:

```bash
git -C /path/to/ag-ng rev-parse HEAD
git -C /path/to/docket rev-parse HEAD
test "$(git -C /path/to/ag-ng rev-parse HEAD)" = "$(cat AG_NG_CONTRACT_COMMIT)"
test "$(git -C /path/to/docket rev-parse HEAD)" = "$(cat DOCKET_CONTRACT_COMMIT)"
export MARGINALIA_AG_NG_SOURCE_DIR=/path/to/ag-ng
export MARGINALIA_DOCKET_SOURCE_DIR=/path/to/docket
./sync-deps.sh
```

Existing development worktrees may be on other branches if they contain the
required objects. `sync-deps.sh` exports the exact pinned objects and writes
identity markers; it never copies the current working tree. Agent Governor
classic is not a source, build, test, or runtime dependency. A separately
qualified deployed provider successor must be recorded independently and does
not alter these build pins.

## Test material

Invent all test and example fiction. Never copy, paraphrase or adapt writing from a
running installation into fixtures, documents, issues or commit messages, even in a
private branch. When a live fault needs a regression test, keep its mechanical shape
and write new material for it.

## Python verification

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.lock -r requirements-build.lock \
  -r requirements-dev.lock
.venv/bin/pip install --no-build-isolation --no-deps ./receipt-v1
.venv/bin/pip install --no-build-isolation --no-deps -e .

PYTHONPATH="$PWD/src:$PWD/tests" \
MARGINALIA_AG_NG_SOURCE_DIR=/path/to/ag-ng \
MARGINALIA_DOCKET_SOURCE_DIR=/path/to/docket \
  .venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
node tools/check-browser-startup.js
npm ci
npx playwright install --with-deps chromium firefox
npm run test:browser
```

The active release suite excludes the audited classic and donor-product modules
listed in `tests/conftest.py`; they remain in Git for archaeology. The exact
collection arithmetic, disposition of every retired module, and replacement
coverage for writer workflows and migration invariants are maintained in
[`ag-ng-migration/TEST-COVERAGE-CROSSWALK.md`](ag-ng-migration/TEST-COVERAGE-CROSSWALK.md).
New product behavior must be covered by the ag-ng-only suite, not by installing
classic to satisfy old fixtures.

The explicit `src:tests` import path is required by process-recovery fixtures
whose child interpreters import shared test helpers. Companion source paths must
contain the exact objects named in the contract files; a similarly named older
checkout is insufficient. Installed provider source may include a separately
qualified successor and must be recorded independently of these contract pins.

## Container development

Copy `.env.example` to the ignored `.env`, create the provider
catalog/secrets/config described in [MODEL_PROVIDERS.md](MODEL_PROVIDERS.md),
then run:

```bash
MARGINALIA_AG_NG_SOURCE_DIR=/path/to/ag-ng \
MARGINALIA_DOCKET_SOURCE_DIR=/path/to/docket \
  ./start.sh
```

For a Codex command provider, `./start-codex.sh` builds every service from the
same image and performs device login in ag-providerd's isolated auth volume.
Use the Claude or Ollama Compose overlay only when the matching catalog route is
configured.

The host cannot substitute a direct `uvicorn` or old single-container launcher
for qualification: those omit ag-ng provider authorization and Docket custody.

## Candidate discipline

Freeze and commit a candidate before building it. Build from that exact commit,
record the image digest, qualify that digest, and deploy only that digest after
separate production approval. Any repair creates a new candidate and invalidates
affected validation.

## Research browser qualification

After building the exact candidate with the repository Dockerfile, run the
Research Mode browser journey on a host admitted for Docker qualification:

```bash
npm ci
npx playwright install chromium
tools/playwright/service/research-compose.sh marginalia:local
```

The runner uses the regular Compose services, a disposable project and volumes,
and an isolated deterministic inference endpoint. The Wikimedia adapter makes
the actual public lookups. The runner exercises the browser, Docket, providerd,
and the backup and restore paths in the packaged image. It is evidence of
appliance behavior with synthetic inference. Hosted-model qualification uses
the nominated provider routes separately. The runner removes only its own
Compose project and scratch credentials.

A private-main build explicitly marked `[compose-candidate]` retains the
qualified appliance image as a private CI artifact for seven days. Check the
archive with `sha256sum -c SHA256SUMS` before loading it with
`docker load --input appliance.tar.gz`. Verify that the loaded image matches
`image-id.txt` and that its source label matches `source-commit.txt`.

## Browser persistence coverage

`npm run test:browser` exercises controlled response delays and UI state races
in headless Chromium and Firefox. Both engines run the same assertions,
including the ordinary HTTP origin and browser-crypto fallbacks. To run only
Firefox locally, use `npm run test:browser -- --project=firefox`.
After installing the locked Python dependencies above,
`npm run test:browser:service` starts the real HTTP application on loopback port
18767 with fresh synthetic storage. It checks offline saving, a committed write
whose acknowledgement is lost, conversation navigation, clearing, and a service
restart using the same storage. Real two-page cases verify revision-only cross-tab
invalidation for durable-session completion and resume, canon proposal review, manuscript
creation, and artifact edits, including exact metadata and reads limited to the named
resource. They also verify clean refreshes, exact dirty-draft preservation, no false
source-artifact conflict after a canon proposal, no notification for an empty scan, and
working-copy conflict recovery. Controlled pending-to-authored responses require no provider
call. A page with `BroadcastChannel` disabled verifies normal save/reload/CAS behavior.
The fixture removes its temporary data at teardown.
`MARGINALIA_BROWSER_DATA` may name an explicitly owned directory for diagnosis;
the caller then owns its retirement. No live data or credential mount belongs
in this fixture.

Only the browser's model catalog and provider-readiness responses are
substituted. Persistence endpoints and revision checks use the real service.
The fixture refuses generation, keeps the production ag-ng-only boundary, and
is not a substitute for the native generation qualification. The browser CI
job installs both browsers and runs both suites in each engine. Service cases
run serially so the engines do not contend for the fixture's loopback port.
These checks cover Playwright's pinned browser builds, not every Firefox
version, extension or user-profile setting.
