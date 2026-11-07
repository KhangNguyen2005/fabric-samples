import json
from pathlib import Path
import tempfile
import unittest
import shutil
from datetime import datetime, timedelta, timezone

from reconcile import expected_asset, reconcile
from compare import compare


class ReconcileTests(unittest.TestCase):
    def fixture(self, categories, user_count=5):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        run, origin = "fixture", datetime(2026, 11, 3, tzinfo=timezone.utc)
        identities = [{"name": f"User{i}", "msp_id": "Org1MSP", "certificate_sha256": f"{i:064x}"}
                      for i in range(1, user_count + 1)]
        manifest = {"config": {"run_id": run, "user_count": user_count}, "identities": identities, "scheduled_slots": len(categories),
                    "measurement_seconds": len(categories) * 5, "slot_seconds": 5, "drain_seconds": 60}
        self.save(directory, "manifest.json", manifest)
        self.save(directory, "timing.json", {"measurement_start": origin.isoformat()})
        attempts, commits, states, setup = [], [], [], []
        for slot, category in enumerate(categories):
            initial, final = expected_asset(run, slot, users=user_count), expected_asset(run, slot, True, user_count)
            identity = identities[slot % user_count]
            tx = f"tx-{slot}" if category != "not_submitted" else ""
            attempts.append({"run_id": run, "attempt_id": f"attempt-{slot}", "slot": slot,
                             "user": identity["name"], "certificate_sha256": identity["certificate_sha256"],
                             "asset_id": initial["ID"], "function": "TransferAsset", "arguments": [initial["ID"], final["Owner"]],
                             "transaction_id": tx, "started_seconds": slot * 5 + .001,
                             "scheduled_at": (origin + timedelta(seconds=slot * 5)).isoformat()})
            commits.append({"attempt_id": f"attempt-{slot}", "transaction_id": tx, "category": category,
                            "observation": "initial", "stage": "proposal" if category == "not_submitted" else "commit_status",
                            "validation_code": "VALID" if category == "valid" else "MVCC_READ_CONFLICT" if category == "invalid" else "",
                            "block_number": slot + 1, "observed_seconds": slot * 5 + 2, "elapsed_seconds": 2})
            expected = final if category == "valid" else initial
            states.append({"slot": slot, "asset_id": initial["ID"], "expected": None if category == "unresolved" else expected,
                           "actual": expected, "match": category != "unresolved",
                           "error": "unresolved transaction" if category == "unresolved" else ""})
            setup.extend([{"slot": slot, "user": identity["name"], "certificate_sha256": identity["certificate_sha256"],
                           "commit": {"function": "CreateAsset", "successful": True, "validation_code": "VALID",
                                      "transaction_id": f"setup-{slot}", "block_number": slot + 1}},
                          {"slot": slot, "state": {"expected": initial, "actual": initial, "match": True}}])
        for name, records in (("attempts", attempts), ("commits", commits), ("state", states), ("setup", setup), ("missed", [])):
            self.save_rows(directory, name + ".jsonl", records)
        return directory, attempts, commits, states

    @staticmethod
    def save(directory, name, value):
        (directory / name).write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def save_rows(directory, name, records):
        (directory / name).write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")

    def test_ten_attempts_have_disjoint_categories(self):
        directory, _, _, _ = self.fixture(["valid"] * 7 + ["invalid", "not_submitted", "unresolved"])
        summary = reconcile(directory)
        self.assertEqual(summary["outcomes"], {"valid": 7, "invalid": 1, "not_submitted": 1, "unresolved": 1})
        self.assertEqual(summary["attempts"], 10)
        self.assertEqual(summary["matching_states"], 9)
        self.assertEqual(summary["integrity_errors"], [])

    def test_reconciled_success_does_not_double_count_or_add_latency(self):
        directory, _, commits, states = self.fixture(["valid"] * 7 + ["invalid", "not_submitted", "unresolved"])
        reconciled = dict(commits[-1], category="valid", validation_code="VALID", observation="reconciled", observed_seconds=80)
        self.save_rows(directory, "commits.jsonl", commits + [reconciled])
        expected = expected_asset("fixture", 9, True)
        states[-1].update(expected=expected, actual=expected, match=True, error="")
        self.save_rows(directory, "state.jsonl", states)
        summary = reconcile(directory)
        self.assertEqual(summary["outcomes"]["valid"], 8)
        self.assertEqual(summary["outcomes"]["unresolved"], 0)
        self.assertEqual(summary["latency_seconds"]["sample_count"], 7)
        self.assertEqual(summary["reconciled_valid_without_original_latency"], 1)
        self.assertEqual(summary["client_observed_valid_completions_in_drain"], 1)

    def test_query_failure_does_not_change_commit_category(self):
        directory, _, _, states = self.fixture(["valid"] * 25)
        states[0].update(actual=None, match=False, error="query timeout")
        self.save_rows(directory, "state.jsonl", states)
        summary = reconcile(directory)
        self.assertEqual(summary["outcomes"]["valid"], 25)
        self.assertEqual(summary["state_query_errors"], 1)
        self.assertFalse(summary["milestone_b_accepted"])

    def test_duplicate_identity_fails_acceptance(self):
        directory, attempts, _, _ = self.fixture(["valid"] * 25)
        attempts[1]["certificate_sha256"] = attempts[0]["certificate_sha256"]
        self.save_rows(directory, "attempts.jsonl", attempts)
        self.assertFalse(reconcile(directory)["milestone_b_accepted"])

    def test_healthy_pilot_passes(self):
        directory, _, _, _ = self.fixture(["valid"] * 25)
        summary = reconcile(directory)
        self.assertEqual(summary["integrity_errors"], [])
        self.assertTrue(summary["milestone_b_accepted"])
        self.assertEqual(summary["client_observed_valid_completions_tps"], .2)

    def test_twenty_users_and_bandwidth_denominators(self):
        directory, _, commits, _ = self.fixture(["valid"] * 20, user_count=20)
        for c in commits:
            c["rpc_bytes"] = {"grpc_request_bytes": 100, "grpc_response_bytes": 200}
        self.save_rows(directory, "commits.jsonl", commits)
        self.save(directory, "traffic.json", {"measurement_seconds": 100, "measurement_sent_bytes": 10000,
                                             "measurement_received_bytes": 20000, "cohort_seconds": 100,
                                             "cohort_sent_bytes": 10000, "cohort_received_bytes": 20000})
        summary = reconcile(directory)
        self.assertEqual(summary["integrity_errors"], [])
        self.assertTrue(summary["run_passed"])
        self.assertFalse(summary["milestone_b_accepted"])
        self.assertAlmostEqual(summary["bandwidth"]["measurement_total_mbps"], .0024)
        self.assertEqual(summary["bandwidth"]["cohort_transport_bytes_per_valid"], 1500)
        self.assertEqual(summary["bandwidth"]["grpc_request_bytes"], 2000)

        batch = directory / "batch"
        run = batch / "fixture"
        run.mkdir(parents=True)
        for path in directory.iterdir():
            if path.is_file():
                shutil.copy2(path, run / path.name)
        self.save(batch, "plan.json", {"runs": [
            {"run_id": "fixture", "load_model": "fixed-total", "repeat": 1, "users": 20, "tps": .2},
            {"run_id": "pending", "load_model": "fixed-total", "repeat": 1, "users": 100, "tps": .2}]})
        report = compare(batch)
        self.assertEqual([r["status"] for r in report], ["PASS", "PENDING"])
        self.assertEqual(report[0]["grpc_bytes_per_attempt"], 300)
        self.assertEqual(len((run / "transactions.csv").read_text().splitlines()), 21)
        self.assertIn("client_gateway_total_mbps", (batch / "comparison.csv").read_text())


if __name__ == "__main__":
    unittest.main()
