#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Qualify an installed image through the repository's ordinary Compose stack.
set -euo pipefail

image="${1:?usage: research-compose.sh IMAGE}"
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/marginalia-research-compose.XXXXXXXX")"
project="marginalia-research-${scratch##*.}"
project="${project,,}"
override="$scratch/fixture.yaml"
output="${MARGINALIA_COMPOSE_TEST_OUTPUT:-$repo/test-results/research-compose}"
mkdir -m 700 "$scratch/config" "$scratch/backups" "$scratch/provider-work"
mkdir -p "$output"
touch "$scratch/compose.env"

export MARGINALIA_IMAGE="$image"
export MARGINALIA_BIND_HOST=127.0.0.1 MARGINALIA_PORT=18768
export MARGINALIA_RESEARCH_RETRIEVAL=wikipedia
export MARGINALIA_BACKUP_REQUIRE_REMOTE=false
export MARGINALIA_DEPLOYMENT_ID="$project" GOVERNOR_CONTEXT_ID=research-compose-fixture
export MARGINALIA_CONTEXT_MAINTENANCE_MODEL=fixture-writer GOVERNOR_AUTH_TOKEN=
export MARGINALIA_AG_NG_CONFIG_HOST_PATH="$scratch/config"
export MARGINALIA_GENERATION_SECRETS_HOST_PATH="$scratch/secrets"
export MARGINALIA_BACKUP_HOST_PATH="$scratch/backups"
export MARGINALIA_PROVIDER_WORK_HOST_PATH="$scratch/provider-work"
export MARGINALIA_GENERATION_POLL_SECONDS=0.3

compose=(docker compose --project-name "$project" --project-directory "$repo"
    --env-file "$scratch/compose.env" -f "$repo/docker-compose.yml" -f "$override")

cleanup() {
    result=$?
    trap - EXIT
    if [[ -f "$override" ]]; then
        if (( result != 0 )); then
            "${compose[@]}" logs --no-color > "$output/compose.log" 2>&1 || true
            tail -n 100 "$output/compose.log" >&2
        fi
        "${compose[@]}" down --volumes --remove-orphans || result=1
    fi
    # Only this invocation's freshly created scratch directory is eligible.
    rm -rf -- "$scratch"
    exit "$result"
}
trap cleanup EXIT

# The generators enforce owner-only permissions. The fixture has its own
# identities and mounts neither a writer volume nor a provider account.
cat > "$scratch/config/providers.json" <<'JSON'
{
  "version": 1,
  "default_model": "fixture-writer",
  "providers": [{
    "id": "fixture-route",
    "protocol": "openai-compatible",
    "inference": "local",
    "base_url": "http://research-inference:18770/v1",
    "models": [{"id": "fixture-writer", "model": "fixture-physical", "label": "Synthetic writer"}]
  }]
}
JSON
chmod 600 "$scratch/config/providers.json"
identity=(docker run --rm --network none --user "$(id -u):$(id -g)"
    --mount "type=bind,src=$scratch,dst=/custody")
"${identity[@]}" --entrypoint marginalia-generation-secrets "$image" /custody/secrets
"${identity[@]}" --entrypoint marginalia-ag-provider-config "$image" \
    /custody/config/providers.json /custody/secrets/provider-identities.json /custody/config

cat > "$override" <<YAML
services:
  marginalia:
    container_name: $project-web
    volumes:
      - research_backups:/backups
  marginalia-generation:
    container_name: $project-generation
  marginalia-providerd:
    container_name: $project-providerd
  marginalia-backup:
    container_name: $project-backup
    volumes:
      - research_backups:/backups
  marginalia-synthetic:
    container_name: $project-synthetic
    volumes:
      - research_backups:/backups
  research-inference:
    image: ${image}
    entrypoint: ["python3", "-c"]
    command:
      - "import sys; sys.path.insert(0, '/fixture'); from research_appliance import InferenceHandler, ThreadingHTTPServer; ThreadingHTTPServer(('0.0.0.0', 18770), InferenceHandler).serve_forever()"
    volumes:
      - "$repo/tools/playwright:/fixture:ro"
    healthcheck:
      disable: true

volumes:
  research_backups:
YAML

"${compose[@]}" up -d
for attempt in $(seq 1 40); do
    if curl --silent --fail --max-time 2 http://127.0.0.1:18768/health/ready > "$output/readiness.json"; then
        break
    fi
    sleep 2
done
curl -fsS --max-time 3 http://127.0.0.1:18768/health/ready > "$output/readiness.json"
"${compose[@]}" ps --format json > "$output/services.json"
cd "$repo"
PLAYWRIGHT_JSON_OUTPUT_FILE="$output/browser.json" \
    npx --no-install playwright test --config tools/playwright/service/research.config.ts \
    --reporter line,json --output "$output/browser-files"
