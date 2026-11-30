#!/usr/bin/env python3
"""Compare Fabric cryptographic microbenchmarks and block-space overhead across 4 architectures.

Architectures modeled:
  (a) baseline-classical: Classical ECDSA-P256 or Ed25519 signatures and X.509 MSP identities.
  (b) pq-unaggregated: Post-quantum client + N endorser signatures + hybrid X.509 MSP identities
      carrying subjectAltPublicKeyInfo (OID 2.5.29.72).
  (c) pq-aggregated: Client PQ signature + hybrid client cert + N endorser hybrid certs +
      Labrador/SNARK aggregated proof (configurable proof size, default 36,864 B = 36 KiB).
  (d) pq-aggregated-peer-registry: Aggregated proof + client PQ signature/cert + compact peer
      registry indices (default 4 B/endorser) instead of N endorser certificates.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from typing import Any


ARCHITECTURES = (
    "baseline-classical",
    "pq-unaggregated",
    "pq-aggregated",
    "pq-aggregated-peer-registry",
)

ARCHITECTURE_LABELS = {
    "baseline-classical": "(a) Baseline Classical Fabric",
    "pq-unaggregated": "(b) Unaggregated PQ Fabric",
    "pq-aggregated": "(c) Aggregated PQ Fabric (Labrador/SNARK)",
    "pq-aggregated-peer-registry": "(d) Aggregated PQ + Peer Registry",
}


@dataclass(frozen=True)
class ModelConfig:
    """Configurable architectural and analytical model parameters."""

    classical_baseline: str = "ECDSA-P256"
    proof_bytes: int = 36864  # ~36 KiB Labrador/SNARK aggregated proof (30-50 KB range)
    peer_index_bytes: int = 4  # Compact uint32 peer registry index per endorser
    base_tx_payload_bytes: int = 1024  # Non-crypto Fabric proposal/RWSet/envelope overhead
    block_header_bytes: int = 256  # BlockHeader + BlockMetadata overhead excluding tx payloads
    agg_prove_base_ms: float = 15.0  # Analytical SNARK/Labrador base prover latency (ms)
    agg_prove_per_sig_ms: float = 2.5  # Analytical incremental prover latency per aggregated sig (ms)
    agg_verify_ms: float = 4.0  # Analytical aggregated proof verification latency (ms)
    registry_lookup_ns: float = 50.0  # In-memory peer registry lookup per endorser index (ns)
    agg_scope: str = "per-tx"  # "per-tx" (1 proof/tx) or "per-block" (1 proof/block)
    client_uses_registry: bool = False


def load_microbench(path: Path) -> dict[str, Any]:
    """Load and validate a Go microbenchmark JSON report."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "algorithms" not in data or not isinstance(data["algorithms"], list) or not data["algorithms"]:
        raise ValueError(f"Invalid microbenchmark JSON in {path}: missing non-empty 'algorithms' list")
    required = ("name", "keygen_ns", "sign_ns", "verify_ns", "pk_bytes", "sk_bytes", "sig_bytes")
    for entry in data["algorithms"]:
        for field in required:
            if field not in entry:
                raise ValueError(f"Algorithm entry {entry.get('name', '<unknown>')} missing field {field!r}")
    return data


def _identity_bytes(alg: dict[str, Any]) -> int:
    """Return MSP SerializedIdentity wire bytes, falling back cleanly if omitted in fixtures."""
    if "serialized_identity_bytes" in alg and alg["serialized_identity_bytes"]:
        return int(alg["serialized_identity_bytes"])
    if "cert_pem_bytes" in alg and alg["cert_pem_bytes"]:
        return int(alg["cert_pem_bytes"]) + 12
    if "cert_der_bytes" in alg and alg["cert_der_bytes"]:
        return int(alg["cert_der_bytes"]) + 240
    # Conservative fallback: classical cert ~720B, PQ cert adds alt public key + ~760B envelope
    return 720 if not alg.get("post_quantum", False) else 760 + int(alg["pk_bytes"])


def _check_positive(name: str, value: float | int) -> None:
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")


def compute_tx_estimate(
    alg: dict[str, Any],
    architecture: str,
    endorsers: int,
    cfg: ModelConfig,
) -> dict[str, Any]:
    """Compute per-transaction byte and CPU cost estimates for one algorithm & architecture."""
    if architecture not in ARCHITECTURES:
        raise ValueError(f"Unsupported architecture {architecture!r}")
    _check_positive("endorsers", endorsers)
    if cfg.proof_bytes < 0 or cfg.peer_index_bytes <= 0 or cfg.base_tx_payload_bytes < 0:
        raise ValueError("Invalid byte configuration in ModelConfig")
    if cfg.agg_scope not in ("per-tx", "per-block"):
        raise ValueError(f"agg_scope must be 'per-tx' or 'per-block', got {cfg.agg_scope!r}")

    sig_bytes = int(alg["sig_bytes"])
    id_bytes = _identity_bytes(alg)
    sign_ns = float(alg["sign_ns"])
    verify_ns = float(alg["verify_ns"])

    client_sig_bytes = sig_bytes
    client_cert_bytes = cfg.peer_index_bytes if (architecture == "pq-aggregated-peer-registry" and cfg.client_uses_registry) else id_bytes

    if architecture in ("baseline-classical", "pq-unaggregated"):
        endorsement_sigs_bytes = endorsers * sig_bytes
        endorser_certs_bytes = endorsers * id_bytes
        agg_proof_bytes = 0
        peer_registry_bytes = 0
        agg_prove_ns = 0.0
        committer_verify_ns = (1 + endorsers) * verify_ns
        registry_lookup_ns = 0.0
    elif architecture == "pq-aggregated":
        endorsement_sigs_bytes = 0
        endorser_certs_bytes = endorsers * id_bytes
        agg_proof_bytes = cfg.proof_bytes if cfg.agg_scope == "per-tx" else 0
        peer_registry_bytes = 0
        agg_prove_ns = (cfg.agg_prove_base_ms + cfg.agg_prove_per_sig_ms * endorsers) * 1e6 if cfg.agg_scope == "per-tx" else 0.0
        agg_verify_ns = cfg.agg_verify_ms * 1e6 if cfg.agg_scope == "per-tx" else 0.0
        committer_verify_ns = verify_ns + agg_verify_ns
        registry_lookup_ns = 0.0
    else:  # pq-aggregated-peer-registry
        endorsement_sigs_bytes = 0
        endorser_certs_bytes = 0
        agg_proof_bytes = cfg.proof_bytes if cfg.agg_scope == "per-tx" else 0
        peer_registry_bytes = endorsers * cfg.peer_index_bytes
        agg_prove_ns = (cfg.agg_prove_base_ms + cfg.agg_prove_per_sig_ms * endorsers) * 1e6 if cfg.agg_scope == "per-tx" else 0.0
        agg_verify_ns = cfg.agg_verify_ms * 1e6 if cfg.agg_scope == "per-tx" else 0.0
        registry_lookup_ns = endorsers * cfg.registry_lookup_ns
        committer_verify_ns = verify_ns + agg_verify_ns + registry_lookup_ns

    tx_crypto_bytes = (
        client_sig_bytes
        + client_cert_bytes
        + endorsement_sigs_bytes
        + endorser_certs_bytes
        + agg_proof_bytes
        + peer_registry_bytes
    )
    tx_total_bytes = cfg.base_tx_payload_bytes + tx_crypto_bytes
    endorser_sign_total_ns = endorsers * sign_ns
    endorser_sign_critical_path_ns = sign_ns  # Peers endorse in parallel

    return {
        "architecture": architecture,
        "architecture_label": ARCHITECTURE_LABELS[architecture],
        "algorithm": alg["name"],
        "endorsers": endorsers,
        "client_sig_bytes": client_sig_bytes,
        "client_cert_bytes": client_cert_bytes,
        "endorsement_sigs_bytes": endorsement_sigs_bytes,
        "endorser_certs_bytes": endorser_certs_bytes,
        "agg_proof_bytes": agg_proof_bytes,
        "peer_registry_bytes": peer_registry_bytes,
        "tx_crypto_bytes": tx_crypto_bytes,
        "tx_total_bytes": tx_total_bytes,
        "client_sign_ns": sign_ns,
        "endorser_sign_total_ns": endorser_sign_total_ns,
        "endorser_sign_critical_path_ns": endorser_sign_critical_path_ns,
        "agg_prove_ns": agg_prove_ns,
        "registry_lookup_ns": registry_lookup_ns,
        "committer_verify_ns": committer_verify_ns,
        "total_cpu_ns": sign_ns + endorser_sign_total_ns + agg_prove_ns + committer_verify_ns,
    }


def compute_block_estimate(
    tx_est: dict[str, Any],
    block_tx_count: int,
    cfg: ModelConfig,
) -> dict[str, Any]:
    """Scale per-tx estimate to a block of `block_tx_count` transactions."""
    _check_positive("block_tx_count", block_tx_count)
    arch = tx_est["architecture"]
    endorsers = tx_est["endorsers"]

    # When agg_scope == "per-block", one aggregated proof covers all block_tx_count * endorsers signatures.
    block_shared_proof_bytes = 0
    block_shared_prove_ns = 0.0
    block_shared_verify_ns = 0.0
    if arch in ("pq-aggregated", "pq-aggregated-peer-registry") and cfg.agg_scope == "per-block":
        block_shared_proof_bytes = cfg.proof_bytes
        total_sigs = block_tx_count * endorsers
        block_shared_prove_ns = (cfg.agg_prove_base_ms + cfg.agg_prove_per_sig_ms * total_sigs) * 1e6
        block_shared_verify_ns = cfg.agg_verify_ms * 1e6

    block_crypto_bytes = block_tx_count * tx_est["tx_crypto_bytes"] + block_shared_proof_bytes
    block_total_bytes = cfg.block_header_bytes + block_tx_count * tx_est["tx_total_bytes"] + block_shared_proof_bytes
    block_committer_verify_ns = block_tx_count * tx_est["committer_verify_ns"] + block_shared_verify_ns
    block_agg_prove_ns = block_tx_count * tx_est["agg_prove_ns"] + block_shared_prove_ns
    block_total_cpu_ns = block_tx_count * tx_est["total_cpu_ns"] + block_shared_prove_ns + block_shared_verify_ns

    # Also compute block-batch-aggregated comparison regardless of cfg.agg_scope so reports show both.
    batch_proof_bytes = cfg.proof_bytes if arch in ("pq-aggregated", "pq-aggregated-peer-registry") else 0
    if arch in ("pq-aggregated", "pq-aggregated-peer-registry") and cfg.agg_scope == "per-tx":
        tx_no_proof = tx_est["tx_crypto_bytes"] - tx_est["agg_proof_bytes"]
        block_batch_agg_crypto_bytes = block_tx_count * tx_no_proof + batch_proof_bytes
    else:
        block_batch_agg_crypto_bytes = block_crypto_bytes

    return {
        "architecture": arch,
        "architecture_label": tx_est["architecture_label"],
        "algorithm": tx_est["algorithm"],
        "endorsers": endorsers,
        "block_tx_count": block_tx_count,
        "effective_tx_crypto_bytes": block_crypto_bytes / block_tx_count,
        "effective_tx_total_bytes": block_total_bytes / block_tx_count,
        "block_crypto_bytes": block_crypto_bytes,
        "block_total_bytes": block_total_bytes,
        "block_batch_agg_crypto_bytes": block_batch_agg_crypto_bytes,
        "block_agg_prove_ms": block_agg_prove_ns / 1e6,
        "block_committer_verify_ms": block_committer_verify_ns / 1e6,
        "block_total_cpu_ms": block_total_cpu_ns / 1e6,
    }


def compute_architecture_matrix(
    microbench_report: dict[str, Any],
    pq_algorithms: list[str] | tuple[str, ...] | None = None,
    endorser_counts: list[int] | tuple[int, ...] = (1, 2, 3, 5, 10),
    block_tx_counts: list[int] | tuple[int, ...] = (10, 50, 100, 500),
    cfg: ModelConfig | None = None,
) -> dict[str, Any]:
    """Generate the full 4-architecture comparison across algorithms, endorser counts, and block sizes."""
    cfg = cfg or ModelConfig()
    by_name = {entry["name"]: entry for entry in microbench_report["algorithms"]}
    if cfg.classical_baseline not in by_name:
        raise ValueError(f"Classical baseline {cfg.classical_baseline!r} not found in microbenchmark JSON")
    baseline_alg = by_name[cfg.classical_baseline]

    if pq_algorithms is None:
        selected_pq = [entry["name"] for entry in microbench_report["algorithms"] if entry.get("post_quantum", False)]
    else:
        selected_pq = list(pq_algorithms)
    if not selected_pq:
        raise ValueError("No post-quantum algorithms available for comparison")
    for name in selected_pq:
        if name not in by_name:
            raise ValueError(f"PQ algorithm {name!r} not found in microbenchmark JSON")

    tx_rows: list[dict[str, Any]] = []
    block_rows: list[dict[str, Any]] = []
    breakevens: list[dict[str, Any]] = []

    for endorsers in endorser_counts:
        base_tx = compute_tx_estimate(baseline_alg, "baseline-classical", endorsers, cfg)
        base_tx_annotated = {**base_tx, "pq_scheme": cfg.classical_baseline, "crypto_overhead_vs_baseline": 1.0}
        tx_rows.append(base_tx_annotated)
        for bsize in block_tx_counts:
            blk = compute_block_estimate(base_tx, bsize, cfg)
            block_rows.append({**blk, "pq_scheme": cfg.classical_baseline, "crypto_overhead_vs_baseline": 1.0})

    for pq_name in selected_pq:
        pq_alg = by_name[pq_name]
        sig_bytes = int(pq_alg["sig_bytes"])
        id_bytes = _identity_bytes(pq_alg)
        # Per-tx breakeven endorsers: when agg_proof_bytes <= N * sig_bytes (for arch c)
        per_tx_breakeven_c = math.ceil(cfg.proof_bytes / sig_bytes)
        # For arch d: agg_proof_bytes + N * peer_index_bytes <= N * (sig_bytes + id_bytes)
        per_endorser_savings_d = sig_bytes + id_bytes - cfg.peer_index_bytes
        per_tx_breakeven_d = (
            math.ceil(cfg.proof_bytes / per_endorser_savings_d) if per_endorser_savings_d > 0 else None
        )
        # Per-block breakeven total endorsements (B * N):
        block_breakeven_sigs_c = math.ceil(cfg.proof_bytes / sig_bytes)
        block_breakeven_sigs_d = (
            math.ceil(cfg.proof_bytes / per_endorser_savings_d) if per_endorser_savings_d > 0 else None
        )
        breakevens.append({
            "pq_scheme": pq_name,
            "sig_bytes": sig_bytes,
            "serialized_identity_bytes": id_bytes,
            "per_tx_breakeven_endorsers_c": per_tx_breakeven_c,
            "per_tx_breakeven_endorsers_d": per_tx_breakeven_d,
            "block_breakeven_endorsements_c": block_breakeven_sigs_c,
            "block_breakeven_endorsements_d": block_breakeven_sigs_d,
            "cert_savings_per_endorser_bytes": max(0, id_bytes - cfg.peer_index_bytes),
        })

        for endorsers in endorser_counts:
            base_tx = compute_tx_estimate(baseline_alg, "baseline-classical", endorsers, cfg)
            for arch in ("pq-unaggregated", "pq-aggregated", "pq-aggregated-peer-registry"):
                est = compute_tx_estimate(pq_alg, arch, endorsers, cfg)
                ratio = est["tx_crypto_bytes"] / base_tx["tx_crypto_bytes"]
                tx_rows.append({**est, "pq_scheme": pq_name, "crypto_overhead_vs_baseline": ratio})
                for bsize in block_tx_counts:
                    base_blk = compute_block_estimate(base_tx, bsize, cfg)
                    blk = compute_block_estimate(est, bsize, cfg)
                    blk_ratio = blk["block_crypto_bytes"] / base_blk["block_crypto_bytes"]
                    block_rows.append({**blk, "pq_scheme": pq_name, "crypto_overhead_vs_baseline": blk_ratio})

    return {
        "schema_version": "1.0",
        "source_microbench": {
            "schema_version": microbench_report.get("schema_version"),
            "generated_at": microbench_report.get("generated_at"),
            "go_version": microbench_report.get("go_version"),
            "goos": microbench_report.get("goos"),
            "goarch": microbench_report.get("goarch"),
            "liboqs_enabled": microbench_report.get("liboqs_enabled", False),
        },
        "config": asdict(cfg),
        "endorser_counts": list(endorser_counts),
        "block_tx_counts": list(block_tx_counts),
        "algorithms": microbench_report["algorithms"],
        "breakevens": breakevens,
        "per_tx": tx_rows,
        "per_block": block_rows,
    }


def _fmt_ns(ns: float) -> str:
    if ns >= 1e6:
        return f"{ns / 1e6:.2f} ms"
    if ns >= 1e3:
        return f"{ns / 1e3:.2f} us"
    return f"{ns:.0f} ns"


def render_markdown(report: dict[str, Any]) -> str:
    """Render a concise Markdown report summarizing microbenchmarks and 4-architecture overhead."""
    cfg = report["config"]
    lines = [
        "# Post-Quantum Fabric Microbenchmark & Block-Space Comparison",
        "",
        f"- **Baseline classical scheme:** `{cfg['classical_baseline']}`",
        f"- **Aggregated proof size (Labrador/SNARK model):** `{cfg['proof_bytes']:,}` bytes (`{cfg['proof_bytes'] / 1024:.2f}` KiB)",
        f"- **Aggregation scope:** `{cfg['agg_scope']}` | **Peer registry index:** `{cfg['peer_index_bytes']}` bytes/endorser",
        f"- **Base non-crypto tx payload:** `{cfg['base_tx_payload_bytes']:,}` bytes | **Block header:** `{cfg['block_header_bytes']}` bytes",
        "",
        "## 1. Primitive Microbenchmarks (BCCSP `sw`, 1 KiB payload)",
        "",
        "| Algorithm | Family | NIST Lvl | KeyGen | Sign | Verify | PK (B) | SK (B) | Sig (B) | Cert DER (B) | MSP ID (B) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for alg in report["algorithms"]:
        cert_der = alg.get("cert_der_bytes", "—")
        msp_id = alg.get("serialized_identity_bytes", _identity_bytes(alg))
        lines.append(
            f"| {alg['name']} | {alg.get('family', 'pq')} | {alg.get('nist_level', 1)} | "
            f"{_fmt_ns(alg['keygen_ns'])} | {_fmt_ns(alg['sign_ns'])} | {_fmt_ns(alg['verify_ns'])} | "
            f"{alg['pk_bytes']:,} | {alg['sk_bytes']:,} | {alg['sig_bytes']:,} | "
            f"{cert_der if isinstance(cert_der, str) else f'{cert_der:,}'} | {msp_id:,} |"
        )

    lines.extend([
        "",
        "## 2. Per-Transaction Overhead Across the 4 Architectures",
        "",
        "| Scheme | Endorsers (N) | Architecture | Crypto Bytes/Tx | Total Bytes/Tx | Ratio vs Classical | Committer Verify |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: |",
    ])
    for row in report["per_tx"]:
        lines.append(
            f"| {row['pq_scheme']} | {row['endorsers']} | {row['architecture']} | "
            f"{row['tx_crypto_bytes']:,} | {row['tx_total_bytes']:,} | "
            f"{row['crypto_overhead_vs_baseline']:.2f}x | {_fmt_ns(row['committer_verify_ns'])} |"
        )

    lines.extend([
        "",
        "## 3. Aggregation Break-Even & Peer Registry Savings",
        "",
        "| PQ Scheme | Sig (B) | MSP Cert (B) | Per-Tx Break-Even N (c) | Per-Tx Break-Even N (d) | Block Break-Even B*N (c) | Block Break-Even B*N (d) | Cert Savings/Endorser (B) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for b in report["breakevens"]:
        be_d = str(b["per_tx_breakeven_endorsers_d"]) if b["per_tx_breakeven_endorsers_d"] is not None else "—"
        bbe_d = str(b["block_breakeven_endorsements_d"]) if b["block_breakeven_endorsements_d"] is not None else "—"
        lines.append(
            f"| {b['pq_scheme']} | {b['sig_bytes']:,} | {b['serialized_identity_bytes']:,} | "
            f"{b['per_tx_breakeven_endorsers_c']} | {be_d} | "
            f"{b['block_breakeven_endorsements_c']} | {bbe_d} | {b['cert_savings_per_endorser_bytes']:,} |"
        )

    rep_block = max(report["block_tx_counts"])
    rep_endorsers = report["endorser_counts"][min(len(report["endorser_counts"]) - 1, 2)]
    lines.extend([
        "",
        f"## 4. Block-Space Snapshot ({rep_block} txs/block, N={rep_endorsers} endorsers)",
        "",
        "| Scheme | Architecture | Block Crypto (KiB) | Block Total (KiB) | Batch-Agg Crypto (KiB) | Committer Verify (ms) |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for row in report["per_block"]:
        if row["block_tx_count"] == rep_block and row["endorsers"] == rep_endorsers:
            lines.append(
                f"| {row['pq_scheme']} | {row['architecture']} | "
                f"{row['block_crypto_bytes'] / 1024:,.1f} | {row['block_total_bytes'] / 1024:,.1f} | "
                f"{row['block_batch_agg_crypto_bytes'] / 1024:,.1f} | {row['block_committer_verify_ms']:.2f} |"
            )

    lines.append("")
    return "\n".join(lines)


def write_outputs(report: dict[str, Any], out_json: Path | None, out_md: Path | None) -> None:
    """Persist JSON and Markdown reports to disk."""
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(render_markdown(report), encoding="utf-8")


def _parse_int_list(raw: str) -> list[int]:
    values = [int(item.strip()) for item in raw.split(",") if item.strip()]
    if not values or any(v <= 0 for v in values):
        raise argparse.ArgumentTypeError("Expected comma-separated positive integers")
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Input Go microbench JSON path")
    parser.add_argument("--out-json", type=Path, help="Output architecture comparison JSON path")
    parser.add_argument("--out-md", type=Path, help="Output architecture comparison Markdown path")
    parser.add_argument("--baseline", default="ECDSA-P256", help="Classical baseline algorithm name")
    parser.add_argument("--algorithms", help="Comma-separated PQ algorithm names (default: all PQ in input)")
    parser.add_argument("--endorsers", type=_parse_int_list, default=[1, 2, 3, 5, 10], help="Comma-separated N endorsers")
    parser.add_argument("--block-txs", type=_parse_int_list, default=[10, 50, 100, 500], help="Comma-separated block sizes")
    parser.add_argument("--proof-bytes", type=int, default=36864, help="Aggregated Labrador/SNARK proof size in bytes")
    parser.add_argument("--peer-index-bytes", type=int, default=4, help="Distributed peer registry index size in bytes")
    parser.add_argument("--base-tx-bytes", type=int, default=1024, help="Non-crypto Fabric tx payload bytes")
    parser.add_argument("--agg-scope", choices=["per-tx", "per-block"], default="per-tx", help="Aggregation scope")
    parser.add_argument("--agg-prove-base-ms", type=float, default=15.0, help="Analytical prover base latency (ms)")
    parser.add_argument("--agg-prove-per-sig-ms", type=float, default=2.5, help="Analytical prover per-sig latency (ms)")
    parser.add_argument("--agg-verify-ms", type=float, default=4.0, help="Analytical proof verify latency (ms)")
    args = parser.parse_args(argv)

    micro = load_microbench(args.input)
    pq_list = [s.strip() for s in args.algorithms.split(",") if s.strip()] if args.algorithms else None
    cfg = ModelConfig(
        classical_baseline=args.baseline,
        proof_bytes=args.proof_bytes,
        peer_index_bytes=args.peer_index_bytes,
        base_tx_payload_bytes=args.base_tx_bytes,
        agg_prove_base_ms=args.agg_prove_base_ms,
        agg_prove_per_sig_ms=args.agg_prove_per_sig_ms,
        agg_verify_ms=args.agg_verify_ms,
        agg_scope=args.agg_scope,
    )
    report = compute_architecture_matrix(
        micro,
        pq_algorithms=pq_list,
        endorser_counts=args.endorsers,
        block_tx_counts=args.block_tx_counts if hasattr(args, "block_tx_counts") else args.block_txs,
        cfg=cfg,
    )
    write_outputs(report, args.out_json, args.out_md)
    if args.out_md is None:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
