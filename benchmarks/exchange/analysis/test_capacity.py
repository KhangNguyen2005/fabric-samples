import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from run_capacity import TrialLimit, assess, run, search, trial_size, validate, write_report
import test_reconcile


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((Path(__file__).resolve().parent.parent / "experiments/capacity.json").read_text())

    def result(self, rate, status="SUSTAINABLE", reasons=None):
        return {"run_id": f"test-{rate}", "target_tps": rate, "status": status,
                "valid_tps": rate * .99, "missed_reasons": reasons or {}}

    def test_plan_has_no_default_rate_or_asset_ceiling_and_balances_identities(self):
        validate(self.config)
        self.assertIsNone(self.config["max_tps"])
        self.assertIsNone(self.config["max_trial_assets"])
        self.assertIsNone(self.config["max_in_flight"])
        self.assertIsNone(self.config["maximum_p95_seconds"])
        for rate in (5, 10, 27, 2560, 10000, 80000):
            total = trial_size(self.config, rate) * self.config["users"]
            self.assertEqual(total % self.config["users"], 0)
            self.assertGreaterEqual(total / rate, 150)
            self.assertLess(total / rate, 150 + self.config["users"] / rate)
        with self.assertRaisesRegex(TrialLimit, "resource budget"):
            trial_size(dict(self.config, max_trial_assets=1000000), 10000)
        for key, value in (("measurement_seconds", 30), ("max_tps", float("nan")),
                           ("confirmation_repeats", 1), ("maximum_latency_growth", .5)):
            with self.assertRaises(ValueError):
                validate(dict(self.config, **{key: value}))

    def test_open_search_passes_previous_ceilings_and_stops_on_evidence(self):
        calls = []
        def trial(rate, concurrency, phase):
            calls.append(rate)
            return self.result(rate, "SUSTAINABLE" if rate <= 18000 else "NOT_SUSTAINABLE")
        result = search(self.config, trial)
        self.assertIn(5120, calls)
        self.assertIn(10240, calls)
        self.assertIn(20480, calls)
        self.assertGreater(result["confirmed_offered_tps"], 10000)
        self.assertEqual(result["search_stop"], "NOT_SUSTAINABLE")
        self.assertEqual(len(result["confirmation_runs"]), 3)

    def test_resource_and_concurrency_limits_are_separate_from_capacity(self):
        def trial(rate, concurrency, phase):
            if rate > 20:
                raise TrialLimit("fixture resource boundary")
            return self.result(rate)
        result = search(dict(self.config, refinement_steps=0), trial)
        self.assertEqual(result["search_stop"], "RESOURCE_LIMIT")
        self.assertEqual(result["confirmed_offered_tps"], 20)
        result = search(dict(self.config, max_in_flight=128), lambda rate, concurrency, phase:
                        self.result(rate, "NOT_SUSTAINABLE", {"in_flight_limit": 10}))
        self.assertEqual(result["search_stop"], "CONCURRENCY_LIMIT")
        self.assertEqual(result["status"], "NO_CONFIRMED_RATE")

    def test_concurrency_can_grow_past_previous_limits(self):
        calls = []
        def trial(rate, concurrency, phase):
            calls.append(concurrency)
            if concurrency < 16384:
                return self.result(rate, "NOT_SUSTAINABLE", {"in_flight_limit": 10})
            return self.result(rate)
        result = search(dict(self.config, start_tps=1000, max_tps=1000), trial)
        self.assertIn(16384, calls)
        self.assertEqual(result["confirmed_offered_tps"], 1000)

    def test_search_brackets_capacity_and_confirms_with_fresh_runs(self):
        calls = []
        def trial(rate, concurrency, phase):
            calls.append((rate, concurrency, phase))
            return self.result(rate, "SUSTAINABLE" if rate <= 73 else "NOT_SUSTAINABLE")
        result = search(self.config, trial)
        self.assertEqual(result["confirmed_offered_tps"], 70)
        self.assertEqual(result["first_failing_or_limited_tps"], 75)
        self.assertEqual(sum(phase == "confirm" for _, _, phase in calls), 3)
        self.assertEqual(result["search_stop"], "NOT_SUSTAINABLE")

    def test_queue_limit_retries_at_larger_concurrency(self):
        calls = []
        def trial(rate, concurrency, phase):
            calls.append(concurrency)
            if concurrency < 512:
                return self.result(rate, "NOT_SUSTAINABLE", {"in_flight_limit": 10})
            return self.result(rate)
        result = search(dict(self.config, start_tps=5, max_tps=5), trial)
        self.assertEqual(calls[:3], [128, 256, 512])
        self.assertEqual(result["confirmed_offered_tps"], 5)
        self.assertEqual(result["search_stop"], "MAX_RATE_REACHED")

    def test_generator_limit_is_never_reported_as_fabric_capacity(self):
        config = dict(self.config, refinement_steps=0)
        result = search(config, lambda rate, concurrency, phase:
                        self.result(rate, "SUSTAINABLE" if rate <= 20 else "GENERATOR_LIMIT"))
        self.assertEqual(result["search_stop"], "GENERATOR_LIMIT")
        self.assertEqual(result["confirmed_offered_tps"], 20)
        result = search(config, lambda *args: self.result(5, "GENERATOR_LIMIT"))
        self.assertEqual(result["status"], "NO_CONFIRMED_RATE")
        self.assertIsNone(result["median_valid_tps"])

    def test_failed_confirmation_falls_back_to_lower_candidate(self):
        def trial(rate, concurrency, phase):
            status = "NOT_SUSTAINABLE" if rate > 20 or (phase == "confirm" and rate == 20) else "SUSTAINABLE"
            return self.result(rate, status)
        result = search(dict(self.config, refinement_steps=0), trial)
        self.assertEqual(result["confirmed_offered_tps"], 10)
        self.assertEqual(len(result["confirmation_runs"]), 3)

    def test_metrics_exclude_warmup_and_drain_and_reject_growing_backlog(self):
        config = dict(self.config, warmup_seconds=30, measurement_seconds=120)
        attempts = [{"attempt_id": str(i), "started_seconds": i} for i in range(150)]
        commits = [{"attempt_id": str(i), "category": "valid", "observation": "initial",
                    "observed_seconds": i + 1, "elapsed_seconds": 1} for i in range(150)]
        summary = {"integrity_errors": [], "setup_verified": True, "state_query_errors": 0,
                   "matching_states": 150, "scheduled_slots": 150, "run_passed": True,
                   "outcomes": {"valid": 150, "invalid": 0, "not_submitted": 0, "unresolved": 0},
                   "bandwidth": {"measurement_total_mbps": 1}}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            def records(_, name):
                return {"attempts.jsonl": attempts, "commits.jsonl": commits, "missed.jsonl": []}[name]
            with patch("run_capacity.summarize_run", return_value=summary), patch("run_capacity.rows", side_effect=records):
                result = assess(directory, config, 1, 0)
                self.assertEqual(result["valid_tps"], 1)
                self.assertEqual(result["status"], "SUSTAINABLE")
                self.assertEqual(sum(b["valid"] for b in result["bins"]), 120)
                self.assertEqual(result["backlog_growth"], 0)
                # Slow the latter half: latency and pending work must disqualify the run.
                for c in commits[75:]:
                    c["observed_seconds"] += 20
                    c["elapsed_seconds"] += 20
                result = assess(directory, config, 1, 0)
                self.assertEqual(result["status"], "NOT_SUSTAINABLE")
                self.assertGreater(result["backlog_growth"], 5)
                # Ledger state alone must never make an unresolved commit acceptable.
                summary["outcomes"]["unresolved"] = 1
                with self.assertRaisesRegex(RuntimeError, "Unresolved commit"):
                    assess(directory, config, 1, 0)

    def test_report_preserves_bounds_and_confirmation_spread(self):
        config = dict(self.config, start_tps=5, max_tps=5)
        result = search(config, lambda rate, concurrency, phase: self.result(rate))
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            write_report(directory, {"LB-HL": result})
            self.assertIn("lower bound", (directory / "capacity-report.md").read_text())
            self.assertIn("min_valid_tps", (directory / "capacity-report.csv").read_text())
            self.assertEqual(json.loads((directory / "capacity-report.json").read_text())["LB-HL"]["confirmation_runs"], result["confirmation_runs"])

    def test_capacity_assessment_reconciles_raw_evidence(self):
        helper = test_reconcile.ReconcileTests()
        self.addCleanup(helper.doCleanups)
        directory, _, commits, _ = helper.fixture(["valid"] * 30)
        for commit in commits:
            commit["rpc_bytes"] = {"grpc_request_bytes": 100, "grpc_response_bytes": 200}
        helper.save_rows(directory, "commits.jsonl", commits)
        helper.save(directory, "traffic.json", {
            "measurement_seconds": 150, "measurement_sent_bytes": 15000,
            "measurement_received_bytes": 30000, "cohort_seconds": 150,
            "cohort_sent_bytes": 15000, "cohort_received_bytes": 30000})
        result = assess(directory, self.config, .2, 0)
        self.assertEqual(result["status"], "SUSTAINABLE")
        self.assertEqual(result["valid_tps"], .2)
        self.assertEqual(result["p95_seconds"], 2)
        self.assertEqual(sum(b["valid"] for b in result["bins"]), 24)
        self.assertTrue((directory / "transactions.csv").exists())

    def test_runner_cleans_shaping_after_uncertain_transaction(self):
        with tempfile.TemporaryDirectory() as temp:
            benchmark = Path(temp) / "bench"
            benchmark.mkdir()
            for name in ("analysis", "cmd", "scripts", "experiments"):
                (benchmark / name).mkdir()
            for name in ("go.mod", "go.sum"):
                (benchmark / name).write_text("fixture")
            (benchmark / "experiments/demo.json").write_text(json.dumps({"profiles": {"LB-HL": {"mbit": 10, "delay_ms": 50}}}))
            calls = []
            def fake_command(cmd, output, check=True):
                calls.append(cmd)
                output.write_text("fixture")
                if "build" in cmd:
                    (benchmark / cmd[cmd.index("-o") + 1]).write_bytes(b"fixture-binary")
                return SimpleNamespace(returncode=0)
            config = dict(self.config, profiles=["LB-HL"])
            with patch("run_capacity.BENCHMARK", benchmark), patch("run_capacity.WORKSPACE", Path(temp)), \
                 patch("run_capacity.command", side_effect=fake_command), patch("run_capacity.capture_stats"), \
                 patch("run_capacity.assess", side_effect=RuntimeError("Unresolved commit")):
                with self.assertRaisesRegex(RuntimeError, "Unresolved commit"):
                    run(SimpleNamespace(client="client", image="fixture-image"), config)
            batch = next((benchmark / "results").iterdir())
            self.assertTrue(json.loads((batch / "cleanup.json").read_text())["shaping_removed"])
            self.assertEqual(calls[-1][2], "clear")
            self.assertTrue((batch / "source-sha256.json").exists())
            self.assertTrue((batch / "capacity-report.json").exists())


if __name__ == "__main__":
    unittest.main()
