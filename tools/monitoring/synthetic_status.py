#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Project the existing synthetic log into node_exporter textfile metrics.

This observer never submits a probe or reads writing. Alertmanager owns delivery,
deduplication and recovery notifications through the existing operator route.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# The installed user unit invokes this file from an exact release checkout,
# without a package installation or PYTHONPATH. These helpers are stdlib-only.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from gov_webui.writer_placement import reject_captured_paths
from gov_webui.writer_lock import WriterLockRequired

PREFIX = "marginalia_synthetic_"
MAX_RECORD_BYTES = 64 * 1024 * 1024
RESULTS = {"PASS", "FAIL", "PAUSED", "MISCONFIGURED"}


def model_specs(raw: str) -> dict[str, int]:
    specs = {}
    for item in raw.split(","):
        model, interval = item.strip().rsplit("@", 1)
        interval = int(interval)
        if not model or model in specs or not 300 <= interval <= 604800:
            raise ValueError("models must be unique model@interval entries (300..604800 seconds)")
        specs[model] = interval
    return specs


def project_records(path: Path, specs: dict[str, int], now: float) -> dict[str, dict]:
    # Refuse oversized input rather than deriving a recovery from a clipped
    # history. A partial final append is retried on the next timer occurrence.
    with path.open("rb") as handle:
        raw = handle.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("synthetic history exceeds the bounded reader")
    raw = raw[: raw.rfind(b"\n") + 1]
    states: dict[str, dict] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("synthetic record must be an object")
        model = record.get("model")
        if record.get("event") != "governor_synthetic" or model not in specs:
            continue
        result = record.get("result")
        when = datetime.fromisoformat(record["timestamp"])
        if when.tzinfo is None or not math.isfinite(when.timestamp()):
            raise ValueError("synthetic timestamps must identify an absolute time")
        stamp = when.timestamp()
        if stamp > now + 60 or result not in RESULTS:
            raise ValueError("invalid synthetic result or future timestamp")
        if result == "PASS" and not record.get("receipt_id"):
            raise ValueError("PASS must retain the probe receipt")
        state = states.setdefault(
            model,
            {
                "timestamp": 0,
                "success": 0,
                "failures": 0,
                "open": False,
                "result": "",
                "last_record": None,
            },
        )
        if stamp <= state["timestamp"]:
            if stamp == state["timestamp"] and record == state["last_record"]:
                continue
            raise ValueError("synthetic observations are conflicting or out of order")
        state.update(timestamp=stamp, result=result, last_record=record)
        if result == "FAIL":
            state["failures"] += 1
            state["open"] = state["open"] or state["failures"] >= 2
        elif result == "PASS":
            state.update(success=stamp, failures=0, open=False)
        else:
            # Pausing or deleting a route is not a successful recovery. It
            # breaks a pending failure streak, but cannot clear an open alert.
            state["failures"] = 0
    if states.keys() != specs.keys():
        raise ValueError("at least one configured model has no complete observation")
    return states


def render(states: dict[str, dict], specs: dict[str, int], timeout: int, now: float) -> str:
    lines = [
        f"# TYPE {PREFIX}export_timestamp_seconds gauge",
        f"{PREFIX}export_timestamp_seconds {now:.3f}",
        f"# TYPE {PREFIX}input_ok gauge",
        f"{PREFIX}input_ok 1",
    ]
    for model, state in sorted(states.items()):
        label = "model=" + json.dumps(model, ensure_ascii=False)
        values = {
            "consecutive_failures": state["failures"],
            "failure_open": int(state["open"]),
            "observation_timestamp_seconds": state["timestamp"],
            "success_timestamp_seconds": state["success"],
            "stale_after_seconds": specs[model] + timeout + 120,
        }
        for name, value in values.items():
            lines.append(f"{PREFIX}{name}{{{label}}} {value}")
        lines.append(f'{PREFIX}last_result{{{label},result="{state["result"]}"}} 1')
    return "\n".join(lines) + "\n"


def failed_input(previous: str, now: float) -> str:
    # Retain previously observed failures during read/parse errors. The separate
    # input/freshness alert supervises this observer and its source schedule.
    samples = [line for line in previous.splitlines() if line.startswith(PREFIX) and "{" in line]
    return (
        "\n".join(
            [
                f"{PREFIX}export_timestamp_seconds {now:.3f}",
                f"{PREFIX}input_ok 0",
                *samples,
            ]
        )
        + "\n"
    )


def _same_output_directory(path: Path, descriptor: int) -> None:
    opened = os.fstat(descriptor)
    current = path.parent.stat()
    if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
        raise WriterLockRequired("monitor output directory changed before publication")


def atomic_write(path: Path, text: str) -> None:
    reject_captured_paths(path.parent, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    directory = Path("/proc/self/fd") / str(descriptor)
    temporary = None
    try:
        reject_captured_paths(path.parent, path, directory)
        _same_output_directory(path, descriptor)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, prefix=".marginalia-synthetic-", delete=False
        ) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        reject_captured_paths(path.parent, path, directory)
        _same_output_directory(path, descriptor)
        os.replace(temporary.name, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        finally:
            os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", required=True, type=Path)
    parser.add_argument("--models", required=True)
    parser.add_argument("--probe-timeout", required=True, type=int)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    reject_captured_paths(args.output.parent, args.output)
    now = time.time()
    try:
        specs = model_specs(args.models)
        if not 1 <= args.probe_timeout <= 3600:
            raise ValueError("probe timeout must be 1..3600 seconds")
        states = project_records(args.records, specs, now)
        text = render(states, specs, args.probe_timeout, now)
        status = 0
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        previous = args.output.read_text() if args.output.exists() else ""
        text = failed_input(previous, now)
        # Exception messages can contain record contents; report only the class.
        print(
            json.dumps(
                {"event": "synthetic_monitor_input_failed", "error_class": type(exc).__name__}
            ),
            flush=True,
        )
        status = 1
    atomic_write(args.output, text)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
