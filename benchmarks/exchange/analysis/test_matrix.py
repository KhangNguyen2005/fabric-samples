import copy
import json
from pathlib import Path
import unittest

from run_matrix import driver_command, plan


class MatrixTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((Path(__file__).resolve().parent.parent / "experiments/users.json").read_text())

    def test_plan_has_distinct_identities_and_correct_load_models(self):
        result = plan(self.config, "dry-run")
        self.assertEqual(len(result["runs"]), 6)
        self.assertEqual(len({r["run_id"] for r in result["runs"]}), 6)
        for item in result["runs"]:
            expected = 5 if item["load_model"] == "fixed-total" else .2 * item["users"]
            self.assertEqual(item["tps"], expected)
            self.assertEqual(item["transactions"], item["users"] * 5)
            args = driver_command(self.config, item)
            self.assertEqual(args[args.index("-user-count") + 1], str(item["users"]))
            self.assertIn("results/dry-run/", args[args.index("-output") + 1])
        self.assertEqual(result, plan(self.config, "dry-run"))

    def test_invalid_plan_rejected_before_execution(self):
        for update in ({"users": [5, 5]}, {"users": [1]}, {"max_in_flight": 0}, {"total_tps": float("nan")}, {"load_models": ["bad"]}):
            config = copy.deepcopy(self.config)
            config.update(update)
            with self.assertRaises(ValueError):
                plan(config, "dry-run")


if __name__ == "__main__":
    unittest.main()
