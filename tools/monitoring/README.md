# Synthetic operator notifications

`synthetic_status.py` reads the existing synthetic worker's JSONL. It has no
provider credentials, does not submit probes, and exports only route identifiers,
outcomes, counts and timestamps. Python's standard library is sufficient; the
script loads the shared placement helper from the same exact release checkout.

Output must be external to `MARGINALIA_DATA_ROOT` (default `/data`) and the
`.marginalia` namespace. The helper and CLI reject captured publication parents,
destinations and overlapping aliases before writing, then revalidate before atomic
replacement. No application root lock is needed. Output files are owner-only
(0600); the textfile consumer must retain access through the existing operator custody.

The systemd user timer refreshes a node_exporter textfile every minute. Existing
VictoriaMetrics and vmalert evaluate `marginalia-synthetic.rules.yml`; the existing
Alertmanager `notify=slack` route sends failure and resolved notifications to the
operator channel. The probe's cadence and isolation stay owned by its worker.

Two distinct consecutive `FAIL` records for one configured model open an alert.
One `PASS` with a retained receipt closes it. `PAUSED` and `MISCONFIGURED` break
a pending failure streak but cannot clear an open alert. Misconfiguration has a
separate operator alert. Duplicate records do not count twice. A partial final
append waits for the next timer occurrence.

Unreadable, malformed, out-of-order, future-dated, incomplete or oversized input
preserves previous model metrics and reports `input_ok=0`. A stopped exporter is
detected after three minutes without an update plus a two-minute alert hold. A
late source observation is detected after its configured interval, probe deadline
and two-minute scheduling allowance, followed by a two-minute hold. These signals
cover the observer and its source; a healthy application endpoint does not
establish useful synthetic progress.

The complete source history is read with a 64 MiB bound. Do not rotate away an
open failure's history without transferring its disposition. An oversized file
raises a monitoring fault instead of silently changing the result. The source
log remains under its existing custody and retention policy.

On the household host, the verified source is the existing NFS mount at
`/mnt/nfs1/marginalia/marginalia-synthetics.jsonl`. The consumer is
the host's node-exporter service, followed by the existing Constellation observation
stack. Do not substitute another mount if this one is unavailable.

Install the two unit files in the operator's systemd user configuration and
create `~/.config/marginalia/synthetic-status.env` containing the exact release
checkout and the synthetic worker's current non-secret configuration:

```text
MARGINALIA_MONITOR_SOURCE=/path/to/exact/release-checkout
MARGINALIA_SYNTHETIC_RECORD_PATH=/mnt/nfs1/marginalia/marginalia-synthetics.jsonl
MARGINALIA_SYNTHETIC_MODELS=openrouter-glm-5.3@3600,openrouter-glm-5.3-flash@3600
MARGINALIA_SYNTHETIC_TIMEOUT_SECONDS=1020
```

Copy the rule file into the existing vmalert rule mount, validate it with the
installed vmalert version, reload vmalert, and enable the timer. Verify actual
textfile acquisition and rules. Exercise a separately labelled local failure and
recovery fixture through the operator destination before declaring delivery.
When the worker's routes, interval, deadline or record path change, update this
observer configuration in the same deployment.

```bash
python3 -m unittest discover -s tools/monitoring -p 'test_*.py' -v
systemctl --user daemon-reload
systemctl --user enable --now marginalia-synthetic-status.timer
systemctl --user start marginalia-synthetic-status.service
systemctl --user status marginalia-synthetic-status.timer
journalctl --user -u marginalia-synthetic-status.service -n 20
```

Rollback disables only `marginalia-synthetic-status.timer` and removes its exact
rule and textfile after recording the resulting supervision gap. Reload vmalert;
do not change other rules or the shared notification destination. Keep the
release checkout while the timer names it, then retire it after source custody
and rollback dependencies end. Unit files, environment configuration and the
current small textfile are runtime configuration, not indefinite test artifacts.
