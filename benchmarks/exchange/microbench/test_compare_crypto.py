#!/usr/bin/env python3
"""Unit tests for compare_crypto block-space and CPU architecture model."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import compare_crypto as cc


SAMPLE_MICROBENCH = {
    "schema_version": "1.0",
    "generated_at": "2026-11-30T18:00:00Z",
    "go_version": "go1.26.8",
    "goos": "linux",
    "goarch": "amd64",
    "liboqs_enabled": False,
    "message_bytes": 1024,
    "algorithms": [
        {
            "name": "ECDSA-P256",
            "family": "classical",
            "nist_level": 1,
            "post_quantum": False,
            "keygen_ns": 20000.0,
            "sign_ns": 30000.0,
            "verify_ns": 80000.0,
            "pk_bytes": 65,
            "sk_bytes": 32,
            "sig_bytes": 71,
            "cert_der_bytes": 532,
            "cert_pem_bytes": 774,
            "serialized_identity_bytes": 786,
        },
        {
            "name": "MLDSA44",
            "family": "ml-dsa",
            "nist_level": 2,
            "post_quantum": True,
            "keygen_ns": 60000.0,
            "sign_ns": 180000.0,
            "verify_ns": 70000.0,
            "pk_bytes": 1312,
            "sk_bytes": 2560,
            "sig_bytes": 2420,
            "cert_der_bytes": 1882,
            "cert_pem_bytes": 2606,
            "serialized_identity_bytes": 2618,
        },
        {
            "name": "SLH-DSA-SHA2-128s",
            "family": "slh-dsa",
            "nist_level": 1,
            "post_quantum": True,
            "keygen_ns": 12000000.0,
            "sign_ns": 350000000.0,
            "verify_ns": 1500000.0,
            "pk_bytes": 32,
            "sk_bytes": 64,
            "sig_bytes": 7856,
            "cert_der_bytes": 590,
            "cert_pem_bytes": 855,
            "serialized_identity_bytes": 867,
        },
    ],
}


class TestCompareCrypto(unittest.TestCase):
    def test_four_architectures_per_tx_math(self):
        cfg = cc.ModelConfig(proof_bytes=36000, peer_index_bytes=4, base_tx_payload_bytes=1000)
        ecdsa = SAMPLE_MICROBENCH["algorithms"][0]
        mldsa44 = SAMPLE_MICROBENCH["algorithms"][1]
        n = 5

        base = cc.compute_tx_estimate(ecdsa, "baseline-classical", n, cfg)
        self.assertEqual(base["tx_crypto_bytes"], (1 + n) * (71 + 786))
        self.assertEqual(base["tx_total_bytes"], 1000 + (1 + n) * (71 + 786))
        self.assertAlmostEqual(base["committer_verify_ns"], (1 + n) * 80000.0)

        unagg = cc.compute_tx_estimate(mldsa44, "pq-unaggregated", n, cfg)
        self.assertEqual(unagg["tx_crypto_bytes"], (1 + n) * (2420 + 2618))
        self.assertEqual(unagg["agg_proof_bytes"], 0)
        self.assertAlmostEqual(unagg["committer_verify_ns"], (1 + n) * 70000.0)

        agg = cc.compute_tx_estimate(mldsa44, "pq-aggregated", n, cfg)
        self.assertEqual(agg["endorsement_sigs_bytes"], 0)
        self.assertEqual(agg["endorser_certs_bytes"], n * 2618)
        self.assertEqual(agg["agg_proof_bytes"], 36000)
        self.assertEqual(agg["tx_crypto_bytes"], 2420 + 2618 + n * 2618 + 36000)
        self.assertAlmostEqual(agg["agg_prove_ns"], (15.0 + 2.5 * n) * 1e6)
        self.assertAlmostEqual(agg["committer_verify_ns"], 70000.0 + 4.0 * 1e6)

        reg = cc.compute_tx_estimate(mldsa44, "pq-aggregated-peer-registry", n, cfg)
        self.assertEqual(reg["endorser_certs_bytes"], 0)
        self.assertEqual(reg["peer_registry_bytes"], n * 4)
        self.assertEqual(reg["tx_crypto_bytes"], 2420 + 2618 + n * 4 + 36000)
        # Peer registry saves N * (2618 - 4) bytes per tx compared to pq-aggregated
        self.assertEqual(agg["tx_crypto_bytes"] - reg["tx_crypto_bytes"], n * (2618 - 4))

    def test_per_block_aggregation_scope(self):
        cfg = cc.ModelConfig(proof_bytes=40960, peer_index_bytes=4, agg_scope="per-block", block_header_bytes=256)
        mldsa44 = SAMPLE_MICROBENCH["algorithms"][1]
        n = 3
        b = 100

        tx_reg = cc.compute_tx_estimate(mldsa44, "pq-aggregated-peer-registry", n, cfg)
        # In per-block mode, tx carries client sig + client cert + peer indices, while proof is shared across block
        self.assertEqual(tx_reg["agg_proof_bytes"], 0)
        self.assertEqual(tx_reg["tx_crypto_bytes"], 2420 + 2618 + n * 4)

        blk_reg = cc.compute_block_estimate(tx_reg, b, cfg)
        self.assertEqual(blk_reg["block_crypto_bytes"], b * (2420 + 2618 + n * 4) + 40960)
        self.assertEqual(blk_reg["block_total_bytes"], 256 + b * (1024 + 2420 + 2618 + n * 4) + 40960)

        # Compare against unaggregated PQ block: aggregated+registry is dramatically smaller for 100 txs
        tx_unagg = cc.compute_tx_estimate(mldsa44, "pq-unaggregated", n, cfg)
        blk_unagg = cc.compute_block_estimate(tx_unagg, b, cfg)
        self.assertLess(blk_reg["block_crypto_bytes"], blk_unagg["block_crypto_bytes"])

    def test_matrix_breakevens_and_markdown(self):
        cfg = cc.ModelConfig(proof_bytes=36864, peer_index_bytes=4)
        report = cc.compute_architecture_matrix(
            SAMPLE_MICROBENCH,
            endorser_counts=[1, 3, 5, 20],
            block_tx_counts=[10, 100],
            cfg=cfg,
        )
        self.assertEqual(len(report["breakevens"]), 2)
        mldsa_be = next(b for b in report["breakevens"] if b["pq_scheme"] == "MLDSA44")
        self.assertEqual(mldsa_be["per_tx_breakeven_endorsers_c"], math.ceil(36864 / 2420))
        self.assertEqual(mldsa_be["per_tx_breakeven_endorsers_d"], math.ceil(36864 / (2420 + 2618 - 4)))

        # At N=20, per-tx pq-aggregated-peer-registry must be smaller than pq-unaggregated for MLDSA44
        tx_unagg_20 = next(
            r for r in report["per_tx"]
            if r["pq_scheme"] == "MLDSA44" and r["endorsers"] == 20 and r["architecture"] == "pq-unaggregated"
        )
        tx_reg_20 = next(
            r for r in report["per_tx"]
            if r["pq_scheme"] == "MLDSA44" and r["endorsers"] == 20 and r["architecture"] == "pq-aggregated-peer-registry"
        )
        self.assertLess(tx_reg_20["tx_crypto_bytes"], tx_unagg_20["tx_crypto_bytes"])

        md = cc.render_markdown(report)
        self.assertIn("MLDSA44", md)
        self.assertIn("SLH-DSA-SHA2-128s", md)
        self.assertIn("pq-aggregated-peer-registry", md)

    def test_cli_and_invalid_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_json = root / "microbench.json"
            out_json = root / "comparison.json"
            out_md = root / "comparison.md"
            in_json.write_text(json.dumps(SAMPLE_MICROBENCH), encoding="utf-8")

            rc = cc.main([
                "--input", str(in_json),
                "--out-json", str(out_json),
                "--out-md", str(out_md),
                "--proof-bytes", "32768",
                "--endorsers", "1,5",
                "--block-txs", "10,50",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(out_json.exists())
            self.assertTrue(out_md.exists())
            parsed = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(parsed["config"]["proof_bytes"], 32768)

            bad_json = root / "bad.json"
            bad_json.write_text(json.dumps({"algorithms": [{"name": "broken"}]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                cc.load_microbench(bad_json)


if __name__ == "__main__":
    unittest.main()
