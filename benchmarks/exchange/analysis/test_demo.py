import json
from pathlib import Path
import unittest
import tempfile

from caliper_network import network
from demo_plan import cases
from generate_workload import generate
from network_profile import commands


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((Path(__file__).resolve().parent.parent / "experiments/demo.json").read_text())

    def test_matrix_controls_and_repeatability(self):
        runs = cases(self.config, "fixture")
        self.assertEqual(len(runs), 120)
        self.assertEqual(runs, cases(self.config, "fixture"))
        self.assertEqual(len({r["case"] for r in runs}), 120)
        for run in runs:
            measurement = run["benchmark"]["test"]["rounds"][1]
            self.assertEqual(measurement["txNumber"] / run["target_tps"], 120)
            self.assertEqual(measurement["txNumber"] % run["workers"], 0)
        other = cases(self.config, "another-suite")
        self.assertNotEqual(runs[0]["benchmark"], other[0]["benchmark"])

    def test_rejects_unequal_identity_load(self):
        self.config["workers"] = 4
        with self.assertRaises(ValueError):
            cases(self.config, "fixture")

    def test_recipe_roles_and_repeatability(self):
        for app, parties in (("asset-transfer", 5), ("auction", 6), ("payment", 10), ("payment-channel", 10), ("fair-exchange", 10)):
            rows = list(generate(app, parties, 20, 7, "fixture"))
            self.assertEqual(rows, list(generate(app, parties, 20, 7, "fixture")))
            self.assertEqual(len({row["id"] for row in rows}), 20)
            if app == "auction":
                for row in rows:
                    self.assertNotIn(row["seller"], [b["user"] for b in row["bids"]])
                    self.assertEqual(row["write_transactions"], 18)
                    self.assertEqual(max(row["bids"], key=lambda b: b["price"])["user"], row["expected"]["winner"])
            else:
                self.assertTrue(all(r["sender"] != r["receiver"] for r in rows))
            if app == "payment":
                self.assertTrue(all(r["contract_status"] == "implemented-payment-exchange" and r["calls"][0]["function"] == "Pay" for r in rows))
            elif app == "payment-channel":
                self.assertTrue(all([c["function"] for c in r["calls"]] == ["OpenChannel", "ClaimChannel", "CooperativeClose"] for r in rows))
            elif app == "fair-exchange":
                protocols = {r["protocol"] for r in rows}
                self.assertEqual(protocols, {"offer-accept", "offer-cancel", "htlc-claim", "htlc-refund"})
                self.assertEqual(rows[0]["calls"][0]["function"], "OpenOffer")
                self.assertEqual(rows[0]["calls"][1]["function"], "AcceptOffer")
                self.assertEqual(rows[1]["calls"][1]["function"], "CancelOffer")
                self.assertEqual(rows[2]["calls"][0]["function"], "LockSwap")
                self.assertEqual(rows[2]["calls"][1]["function"], "ClaimSwap")
                self.assertEqual(rows[3]["calls"][1]["function"], "RefundSwap")

    def test_shaping_is_namespaced_filtered_and_symmetric(self):
        cmds = commands("client", "peer", "eth0", "image", {"delay_ms": 50, "mbit": 10})
        self.assertEqual(len(cmds), 8)
        self.assertTrue(all("--network" in cmd and "--cap-add=NET_ADMIN" in cmd for cmd in cmds))
        self.assertEqual(sum("dport" in c for c in cmds), 2)
        self.assertEqual(sum("sport" in c for c in cmds), 2)
        self.assertEqual(sum("50ms" in c and "10mbit" in c for c in cmds), 2)

    def test_network_config_references_keys_and_rejects_duplicate_certificates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for n in (1, 2):
                msp = root / f"User{n}@org1.example.com" / "msp"
                for name in ("signcerts", "keystore"):
                    (msp / name).mkdir(parents=True)
                (msp / "signcerts/cert.pem").write_text(f"public-certificate-{n}")
                (msp / "keystore/key.pem").write_text("SECRET-KEY-CONTENTS")
            data = network(root, 2, root / "tls.pem", "peer:7051")
            self.assertNotIn("SECRET-KEY-CONTENTS", json.dumps(data))
            cert2 = root / "User2@org1.example.com/msp/signcerts/cert.pem"
            cert2.write_text("public-certificate-1")
            with self.assertRaisesRegex(ValueError, "Duplicate public certificate"):
                network(root, 2, root / "tls.pem", "peer:7051")


if __name__ == "__main__":
    unittest.main()
