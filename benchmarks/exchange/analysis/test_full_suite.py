import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from compare import compare
from full_suite import BENCHMARK, plan, unified_report, validate
from reconcile import reconcile


class FullSuiteTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((BENCHMARK / "experiments/full-suite.json").read_text(encoding="utf-8"))

    def test_full_suite_plan_covers_4x4x4x3_matrix(self):
        validate(self.config)
        data = plan(self.config, "fixture-full")
        self.assertEqual(data["total_cases"], 4 * 4 * 4 * 3)
        self.assertEqual(len({r["run_id"] for r in data["runs"]}), 192)
        self.assertEqual(data["runs"], plan(self.config, "fixture-full")["runs"])

        combos = {(r["architecture"], r["application"], r["profile"], r["users"]) for r in data["runs"]}
        self.assertEqual(len(combos), 192)

        sample_pq = next(r for r in data["runs"] if r["architecture"] == "pq-aggregated-peer-registry" and r["application"] == "fair-exchange")
        cmd = sample_pq["driver_command"]
        self.assertEqual(cmd[cmd.index("-app") + 1], "fair-exchange")
        self.assertEqual(cmd[cmd.index("-crypto-mode") + 1], "pq-aggregated-peer-registry")
        self.assertEqual(cmd[cmd.index("-signature-scheme") + 1], "mldsa44")
        self.assertEqual(cmd[cmd.index("-chaincode") + 1], "paymentexchange")
        self.assertIn("--algorithm", sample_pq["provision_command"])
        self.assertIn("mldsa44", sample_pq["provision_command"])

    def test_full_suite_rejects_invalid_config(self):
        bad_arch = copy.deepcopy(self.config)
        bad_arch["architectures"] = bad_arch["architectures"][:3]
        with self.assertRaises(ValueError):
            validate(bad_arch)

        bad_users = copy.deepcopy(self.config)
        bad_users["users"] = [2, 5]
        with self.assertRaises(ValueError):
            validate(bad_users)

        bad_tps = copy.deepcopy(self.config)
        bad_tps["fixed_throughput_tps"] = float("nan")
        with self.assertRaises(ValueError):
            validate(bad_tps)

    def test_reconcile_compare_and_unified_report_with_block_and_microbench(self):
        subset_cfg = copy.deepcopy(self.config)
        subset_cfg["transactions_per_case"] = 20
        subset = plan(
            subset_cfg,
            "unified-fix",
            architectures=["baseline-classical", "pq-unaggregated"],
            applications=["payment", "fair-exchange"],
            profiles=["HB-LL"],
            users=[5],
        )
        self.assertEqual(subset["total_cases"], 4)

        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp)
            (batch / "plan.json").write_text(json.dumps(subset, indent=2), encoding="utf-8")
            origin = datetime(2026, 11, 30, tzinfo=timezone.utc)

            # Populate the first two runs (baseline payment & pq-unaggregated fair-exchange)
            for item in subset["runs"][:2]:
                rdir = batch / item["run_id"]
                rdir.mkdir()
                identities = [{"name": f"User{i}", "msp_id": "Org1MSP", "certificate_sha256": f"{i:064x}"} for i in range(1, 6)]
                manifest = {
                    "config": {"run_id": item["run_id"], "user_count": 5},
                    "app": item["application"],
                    "crypto_mode": item["crypto_mode"],
                    "signature_scheme": item["signature_scheme"],
                    "identities": identities,
                    "scheduled_slots": 20,
                    "measurement_seconds": 4.0,
                    "slot_seconds": 0.2,
                    "drain_seconds": 60.0,
                }
                (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

                is_pq = item["crypto_mode"] != "baseline-classical"
                block_metrics = {
                    "block_count": 4,
                    "block_events_observed": 4,
                    "block_creation_latency_seconds": {"count": 3, "min": 0.8, "mean": 1.15 if is_pq else 0.95, "p50": 1.1, "p95": 1.3, "max": 1.3},
                    "block_size_bytes": {"count": 4, "total": 120000 if is_pq else 40000, "mean": 30000.0 if is_pq else 10000.0, "p50": 30000, "p95": 32000, "max": 32000},
                    "tx_size_bytes": {
                        "proposal_bytes": {"count": 20, "total": 60000 if is_pq else 16000, "mean": 3000.0 if is_pq else 800.0},
                        "endorsement_bytes": {"count": 20, "total": 120000 if is_pq else 24000, "mean": 6000.0 if is_pq else 1200.0},
                        "tx_bytes": {"count": 20, "total": 180000 if is_pq else 40000, "mean": 9000.0 if is_pq else 2000.0},
                    },
                }
                wf_metrics = {
                    "app": item["application"],
                    "workflows_scheduled": 20,
                    "workflows_completed": 20,
                    "workflows_verified": 20,
                    "workflows_per_second": 5.0,
                    "workflow_latency_seconds": {"count": 20, "p50": 0.45, "p95": 0.85},
                }
                (rdir / "timing.json").write_text(json.dumps({
                    "measurement_start": origin.isoformat(),
                    "app": item["application"],
                    "crypto_mode": item["crypto_mode"],
                    "signature_scheme": item["signature_scheme"],
                    "block_metrics": block_metrics,
                    "workflow_metrics": wf_metrics,
                }), encoding="utf-8")

                attempts, commits, states = [], [], []
                for slot in range(20):
                    u = identities[slot % 5]
                    aid = f"{item['run_id']}-{slot:06d}-s00"
                    txid = f"tx-{item['run_id']}-{slot}"
                    attempts.append({
                        "run_id": item["run_id"], "attempt_id": aid, "slot": slot,
                        "user": u["name"], "certificate_sha256": u["certificate_sha256"],
                        "function": "Pay" if item["application"] == "payment" else "LockSwap",
                        "arguments": ["a", "b"], "transaction_id": txid,
                        "started_seconds": slot * 0.2 + 0.01,
                        "scheduled_at": (origin + timedelta(seconds=slot * 0.2)).isoformat(),
                    })
                    commits.append({
                        "attempt_id": aid, "transaction_id": txid, "category": "valid",
                        "observation": "initial", "stage": "commit_status", "validation_code": "VALID",
                        "block_number": (slot // 5) + 1, "observed_seconds": slot * 0.2 + 0.3,
                        "elapsed_seconds": 0.29,
                        "rpc_bytes": {"grpc_request_bytes": 4000 if is_pq else 1000, "grpc_response_bytes": 500},
                    })
                    states.append({"slot": slot, "workflow_id": f"wf-{slot}", "match": True})

                (rdir / "attempts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in attempts), encoding="utf-8")
                (rdir / "commits.jsonl").write_text("".join(json.dumps(r) + "\n" for r in commits), encoding="utf-8")
                (rdir / "state.jsonl").write_text("".join(json.dumps(r) + "\n" for r in states), encoding="utf-8")
                (rdir / "missed.jsonl").write_text("", encoding="utf-8")
                (rdir / "setup.jsonl").write_text(json.dumps({"app": item["application"], "users": 5, "registered": True}) + "\n", encoding="utf-8")
                (rdir / "traffic.json").write_text(json.dumps({
                    "measurement_seconds": 4.0,
                    "measurement_sent_bytes": 100000 if is_pq else 25000,
                    "measurement_received_bytes": 20000,
                    "cohort_seconds": 4.5,
                    "cohort_sent_bytes": 100000 if is_pq else 25000,
                    "cohort_received_bytes": 20000,
                    "block_metrics": block_metrics,
                    "workflow_metrics": wf_metrics,
                }), encoding="utf-8")

                summary = reconcile(rdir)
                self.assertTrue(summary["run_passed"])
                self.assertEqual(summary["block_metrics"]["block_count"], 4)
                self.assertAlmostEqual(summary["block_metrics"]["avg_block_bytes"], 30000.0 if is_pq else 10000.0)

            comp_rows = compare(batch)
            self.assertEqual(len(comp_rows), 4)
            csv_text = (batch / "comparison.csv").read_text(encoding="utf-8")
            self.assertIn("kbps_per_valid_tps", csv_text)
            self.assertIn("avg_block_creation_latency_s", csv_text)
            self.assertIn("avg_block_bytes", csv_text)

            unified = unified_report(batch)
            self.assertEqual(unified["total_cases"], 4)
            self.assertIsNotNone(unified["microbench"])
            self.assertTrue((batch / "unified-report.csv").is_file())
            self.assertTrue((batch / "unified-report.md").is_file())
            self.assertTrue((batch / "report.html").is_file())
            html_text = (batch / "report.html").read_text(encoding="utf-8")
            self.assertIn("Cryptographic microbenchmarks", html_text)
            self.assertIn("4-architecture block-space", html_text)
            self.assertIn("Avg block", html_text)
            self.assertIn("MLDSA44", html_text)
            u_csv = (batch / "unified-report.csv").read_text(encoding="utf-8")
            self.assertIn("model_block_total_bytes", u_csv)
            self.assertIn("kbps_per_valid_tps", u_csv)

    def test_extend_users_pq_dry_run_and_validation(self):
        script = BENCHMARK / "scripts/extend-users.sh"
        res_classical = subprocess.run(["bash", str(script), "20", "--dry-run"], capture_output=True, text=True, check=True)
        self.assertIn("Count: 20", res_classical.stdout)
        self.assertNotIn("PublicKeyAlgorithm", res_classical.stdout)

        res_pq = subprocess.run(["bash", str(script), "--count", "100", "--algorithm", "mldsa65", "--dry-run"], capture_output=True, text=True, check=True)
        self.assertIn("Count: 100", res_pq.stdout)
        self.assertIn("PublicKeyAlgorithm: mldsa65", res_pq.stdout)

        res_bad = subprocess.run(["bash", str(script), "20", "invalid-alg", "--dry-run"], capture_output=True, text=True)
        self.assertNotEqual(res_bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
