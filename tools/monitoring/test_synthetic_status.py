# SPDX-License-Identifier: Apache-2.0
"""Operational transition fixtures; no model execution or writing data."""

import contextlib
import importlib.util
import io
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("synthetic_status", Path(__file__).with_name("synthetic_status.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class SyntheticStatusTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.records = self.root / "records.jsonl"
        self.output = self.root / "synthetic.prom"
        self.now = time.time()
        self.sequence = 0

    def append(self, result, model="fixture", **fields):
        self.sequence += 1
        record = {
            "event": "governor_synthetic", "model": model, "result": result,
            "timestamp": datetime.fromtimestamp(self.now - 100 + self.sequence, timezone.utc).isoformat(),
            **({"receipt_id": "fixture-receipt"} if result == "PASS" else {}), **fields,
        }
        with self.records.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
        return record

    def state(self, specs=None):
        return monitor.project_records(self.records, specs or {"fixture": 3600}, self.now)

    def run_export(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return monitor.main([
                "--records", str(self.records), "--models", "fixture@3600",
                "--probe-timeout", "1020", "--output", str(self.output),
            ])

    def test_two_failures_then_one_recovery_survive_observer_restart(self):
        self.append("FAIL")
        self.assertEqual(self.run_export(), 0)
        self.assertIn('failure_open{model="fixture"} 0', self.output.read_text())
        self.append("FAIL")
        self.assertEqual(self.run_export(), 0)
        self.assertIn('failure_open{model="fixture"} 1', self.output.read_text())
        self.append("PASS")
        self.assertEqual(self.run_export(), 0)
        self.assertIn('failure_open{model="fixture"} 0', self.output.read_text())

    def test_success_between_failures_prevents_alert(self):
        for result in ["FAIL", "PASS", "FAIL"]:
            self.append(result)
        self.assertFalse(self.state()["fixture"]["open"])

    def test_failures_are_counted_per_model(self):
        self.append("FAIL")
        self.append("FAIL", "other")
        states = self.state({"fixture": 3600, "other": 86400})
        self.assertFalse(any(state["open"] for state in states.values()))

    def test_pause_or_configuration_fault_cannot_claim_recovery(self):
        for result in ["FAIL", "FAIL", "PAUSED", "MISCONFIGURED"]:
            self.append(result)
        self.assertTrue(self.state()["fixture"]["open"])
        self.assertEqual(self.state()["fixture"]["failures"], 0)

    def test_pause_breaks_pending_failure_streak(self):
        for result in ["FAIL", "PAUSED", "FAIL"]:
            self.append(result)
        self.assertFalse(self.state()["fixture"]["open"])

    def test_duplicate_record_does_not_create_second_failure(self):
        record = self.append("FAIL")
        with self.records.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
        self.assertEqual(self.state()["fixture"]["failures"], 1)

    def test_partial_append_does_not_remove_open_failure(self):
        self.append("FAIL")
        self.append("FAIL")
        with self.records.open("a") as handle:
            handle.write('{"result":"PASS"')
        self.assertTrue(self.state()["fixture"]["open"])

    def test_unreadable_or_malformed_source_preserves_failure_and_reports_input_fault(self):
        self.append("FAIL")
        self.append("FAIL")
        self.assertEqual(self.run_export(), 0)
        with self.records.open("a") as handle:
            handle.write("broken-complete-record\n")
        self.assertEqual(self.run_export(), 1)
        self.assertIn("input_ok 0", self.output.read_text())
        self.assertIn('failure_open{model="fixture"} 1', self.output.read_text())
        self.records.unlink()
        self.assertEqual(self.run_export(), 1)
        self.assertIn('failure_open{model="fixture"} 1', self.output.read_text())

    def test_oversized_history_refuses_a_clipped_verdict(self):
        self.append("PASS")
        with patch.object(monitor, "MAX_RECORD_BYTES", 10):
            self.assertEqual(self.run_export(), 1)
        self.assertIn("input_ok 0", self.output.read_text())

    def test_missing_model_or_future_observation_is_not_healthy(self):
        self.append("PASS")
        with self.assertRaises(ValueError):
            self.state({"fixture": 3600, "missing": 3600})
        self.append("PASS", timestamp=datetime.fromtimestamp(self.now + 120, timezone.utc).isoformat())
        self.assertEqual(self.run_export(), 1)

    def test_success_requires_retained_receipt(self):
        self.append("PASS", receipt_id=None)
        self.assertEqual(self.run_export(), 1)

    def test_metrics_exclude_error_text_and_account_for_probe_deadline(self):
        self.append("FAIL", error="must not leave local probe records")
        self.assertEqual(self.run_export(), 0)
        text = self.output.read_text()
        self.assertNotIn("must not leave", text)
        self.assertIn('stale_after_seconds{model="fixture"} 4740', text)
        self.assertFalse(list(self.root.glob(".marginalia-synthetic-*")))


if __name__ == "__main__":
    unittest.main()
