#!/usr/bin/env python3
"""Integrated planner, runner, and unified micro+macro report generator for the full PQ exchange suite."""
import argparse
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import uuid

from compare import summarize_run, write_csv
from report_page import render_page

BENCHMARK = Path(__file__).resolve().parent.parent
WORKSPACE = BENCHMARK.parents[3]
CONTAINER_DIR = "/workspace/repos/fabric-samples/benchmarks/exchange"

REQUIRED_ARCHITECTURES = (
    "baseline-classical",
    "pq-unaggregated",
    "pq-aggregated",
    "pq-aggregated-peer-registry",
)
REQUIRED_APPLICATIONS = ("asset-transfer", "auction", "payment", "fair-exchange")
REQUIRED_PROFILES = ("HB-LL", "LB-LL", "HB-HL", "LB-HL")


def _scheme_to_microbench_name(scheme):
    norm = (scheme or "").strip().lower()
    mapping = {
        "ecdsa": "ECDSA-P256",
        "ecdsa-p256": "ECDSA-P256",
        "ed25519": "Ed25519",
        "mldsa44": "MLDSA44",
        "mldsa65": "MLDSA65",
        "mldsa87": "MLDSA87",
        "slh-dsa-sha2-128s": "SLH-DSA-SHA2-128s",
        "slh-dsa-sha2-128f": "SLH-DSA-SHA2-128f",
        "slh-dsa-shake-128f": "SLH-DSA-SHAKE-128f",
    }
    if norm in mapping:
        return mapping[norm]
    if norm.startswith("slh-dsa-"):
        return norm.upper().replace("SLH-DSA-", "SLH-DSA-")
    return scheme


def validate(config):
    archs = config.get("architectures") or []
    arch_ids = [a["id"] for a in archs]
    if len(arch_ids) != len(set(arch_ids)) or not set(REQUIRED_ARCHITECTURES) <= set(arch_ids):
        raise ValueError(f"architectures must uniquely cover {REQUIRED_ARCHITECTURES}")

    apps = config.get("applications") or []
    app_ids = [a["id"] for a in apps]
    if len(app_ids) != len(set(app_ids)) or not set(REQUIRED_APPLICATIONS) <= set(app_ids):
        raise ValueError(f"applications must uniquely cover {REQUIRED_APPLICATIONS}")

    profiles = config.get("profiles") or {}
    if not set(REQUIRED_PROFILES) <= set(profiles.keys()):
        raise ValueError(f"profiles must cover {REQUIRED_PROFILES}")
    for name, prof in profiles.items():
        for k in ("mbit", "delay_ms"):
            val = prof[k]
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"profile {name}.{k} must be finite and positive")

    users = config.get("users") or []
    if not users or len(set(users)) != len(users) or any(type(n) is not int or not 3 <= n <= 1000 for n in users):
        raise ValueError("users must contain unique integers in 3..1000 (auction requires >= 3)")

    for key in ("repeats", "transactions_per_case", "max_in_flight", "endorsers_per_tx", "transactions_per_block"):
        val = config.get(key)
        if type(val) is not int or val < 1:
            raise ValueError(f"{key} must be a positive integer")

    tps = config.get("fixed_throughput_tps")
    if type(tps) not in (int, float) or not math.isfinite(tps) or tps <= 0 or tps > 10000:
        raise ValueError("fixed_throughput_tps must be finite in (0, 10000]")


def driver_command(config, run):
    return [
        "docker", "exec", "-w", CONTAINER_DIR, "crypto-dev", "./pilot",
        "-mode", "scale",
        "-app", run["pilot_app"],
        "-crypto-mode", run["crypto_mode"],
        "-signature-scheme", run["signature_scheme"],
        "-network-profile", run["profile"],
        "-endpoint", config["endpoint"],
        "-channel", config["channel"],
        "-chaincode", run["chaincode"],
        "-run-id", run["run_id"],
        "-user-count", str(run["users"]),
        "-transfers-per-user", str(run["transfers_per_user"]),
        "-tps", str(run["tps"]),
        "-max-in-flight", str(config["max_in_flight"]),
        "-output", run["evidence_directory"],
    ]


def plan(config, batch_id, architectures=None, applications=None, profiles=None, users=None, signature_scheme=None):
    validate(config)
    selected_archs = [a for a in config["architectures"] if not architectures or a["id"] in architectures]
    selected_apps = [a for a in config["applications"] if not applications or a["id"] in applications]
    selected_profiles = [p for p in config["profiles"] if not profiles or p in profiles]
    selected_users = [u for u in config["users"] if not users or u in users]
    if not (selected_archs and selected_apps and selected_profiles and selected_users):
        raise ValueError("filter selection produced zero cases")

    tps = config["fixed_throughput_tps"]
    total_tx = config["transactions_per_case"]
    runs = []
    for repeat in range(1, config["repeats"] + 1):
        for arch in selected_archs:
            scheme = signature_scheme or arch["default_signature_scheme"]
            for app in selected_apps:
                for profile in selected_profiles:
                    for user_count in selected_users:
                        if total_tx % user_count != 0:
                            raise ValueError(f"transactions_per_case ({total_tx}) must divide evenly across {user_count} users")
                        per_user = total_tx // user_count
                        run_id = f"{batch_id}-{arch['id']}-{app['id']}-{profile}-u{user_count:04d}-r{repeat:02d}"
                        item = {
                            "run_id": run_id,
                            "architecture": arch["id"],
                            "crypto_mode": arch["id"],
                            "signature_scheme": scheme,
                            "cryptogen_algorithm": arch["cryptogen_algorithm"],
                            "application": app["id"],
                            "app": app["id"],
                            "pilot_app": app.get("pilot_app", app["id"]),
                            "chaincode": app["chaincode"],
                            "caliper_module": app.get("caliper_module", ""),
                            "profile": profile,
                            "network": config["profiles"][profile],
                            "users": user_count,
                            "repeat": repeat,
                            "load_model": "fixed-total",
                            "tps": tps,
                            "transactions": total_tx,
                            "transfers_per_user": per_user,
                            "measurement_seconds": total_tx / tps,
                            "evidence_directory": f"results/{batch_id}/{run_id}",
                        }
                        item["driver_command"] = driver_command(config, item)
                        item["provision_command"] = [
                            "bash", "scripts/extend-users.sh",
                            "--count", str(user_count),
                            "--algorithm", arch["cryptogen_algorithm"],
                        ]
                        runs.append(item)
    random.Random(config["seed"]).shuffle(runs)
    return {
        "batch_id": batch_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": config,
        "profiles": config["profiles"],
        "total_cases": len(runs),
        "runs": runs,
    }


def _load_json_if_exists(path):
    if path and Path(path).is_file():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return None


def _lookup_microbench(microbench, crypto_comparison, arch, scheme, endorsers, block_tx):
    target_alg = _scheme_to_microbench_name(scheme)
    out = {}
    if microbench:
        for alg in microbench.get("algorithms", []):
            if alg.get("name", "").lower() == target_alg.lower():
                out.update({
                    "model_keygen_us": alg["keygen_ns"] / 1000.0,
                    "model_sign_us": alg["sign_ns"] / 1000.0,
                    "model_verify_us": alg["verify_ns"] / 1000.0,
                    "model_sig_bytes": alg["sig_bytes"],
                    "model_pk_bytes": alg["pk_bytes"],
                    "model_cert_der_bytes": alg.get("cert_der_bytes"),
                    "model_msp_identity_bytes": alg.get("serialized_identity_bytes"),
                })
                break
    if crypto_comparison:
        for row in crypto_comparison.get("per_tx", []):
            if (row.get("architecture") == arch and row.get("algorithm", "").lower() == target_alg.lower()
                    and row.get("endorsers") == endorsers):
                out.update({
                    "model_tx_crypto_bytes": row["tx_crypto_bytes"],
                    "model_tx_total_bytes": row["tx_total_bytes"],
                    "model_crypto_overhead_vs_baseline": row.get("crypto_overhead_vs_baseline"),
                })
                break
        for row in crypto_comparison.get("per_block", []):
            if (row.get("architecture") == arch and row.get("algorithm", "").lower() == target_alg.lower()
                    and row.get("endorsers") == endorsers and row.get("block_tx_count") == block_tx):
                out.update({
                    "model_block_crypto_bytes": row["block_crypto_bytes"],
                    "model_block_total_bytes": row["block_total_bytes"],
                    "model_block_committer_verify_ms": row["block_committer_verify_ms"],
                    "model_block_total_cpu_ms": row["block_total_cpu_ms"],
                })
                break
    return out


def unified_report(batch, microbench_path=None, crypto_comparison_path=None):
    plan_file = batch / "plan.json"
    if not plan_file.exists():
        plan_file = batch / "live-plan.json"
    plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
    cfg = plan_data["config"]
    endorsers = cfg.get("endorsers_per_tx", 2)
    block_tx = cfg.get("transactions_per_block", 10)

    microbench = _load_json_if_exists(microbench_path) or _load_json_if_exists(batch / "microbench.json") or _load_json_if_exists(BENCHMARK / "microbench/out/microbench.json")
    crypto_comp = _load_json_if_exists(crypto_comparison_path) or _load_json_if_exists(batch / "crypto-comparison.json") or _load_json_if_exists(BENCHMARK / "microbench/out/comparison.json")

    rows = []
    html_rows = []
    for item in plan_data["runs"]:
        run_id = item["run_id"]
        directory = batch / run_id
        arch = item.get("crypto_mode") or item.get("architecture") or "baseline-classical"
        app = item.get("application") or item.get("app") or "asset-transfer"
        scheme = item.get("signature_scheme") or "ecdsa-p256"
        model_info = _lookup_microbench(microbench, crypto_comp, arch, scheme, endorsers, block_tx)
        row = {
            "run_id": run_id,
            "architecture": arch,
            "signature_scheme": scheme,
            "application": app,
            "profile": item["profile"],
            "users": item["users"],
            "repeat": item.get("repeat", 1),
            "target_total_tps": item.get("tps", cfg.get("fixed_throughput_tps", 5)),
            "status": "PENDING",
            **model_info,
        }
        html_row = {
            "case": run_id,
            "app": app,
            "crypto_mode": arch,
            "signature_scheme": scheme,
            "profile": item["profile"],
            "users": item["users"],
            "status": "PENDING",
        }
        if (directory / "manifest.json").exists() and (directory / "timing.json").exists():
            try:
                summary = summarize_run(directory)
                b = summary["bandwidth"] or {}
                lat = summary["latency_seconds"]
                bm = summary.get("block_metrics") or {}
                wf = summary.get("workflow_metrics") or {}
                wf_lat = wf.get("workflow_latency_seconds") or {}
                valid_tps = summary["client_observed_valid_completions_tps"]
                mbps = b.get("measurement_total_mbps")
                kbps_per_valid_tps = (mbps * 1000.0 / valid_tps) if mbps is not None and valid_tps and valid_tps > 0 else None
                status = "PASS" if summary["run_passed"] else "INCOMPLETE"
                row.update({
                    "status": status,
                    "attempts": summary["attempts"],
                    "valid": summary["outcomes"]["valid"],
                    "invalid": summary["outcomes"]["invalid"],
                    "unresolved": summary["outcomes"]["unresolved"],
                    "missed": summary["missed_slots"],
                    "matching_states": summary["matching_states"],
                    "observed_valid_tps": valid_tps,
                    "latency_p50_s": lat["p50"],
                    "latency_p95_s": lat["p95"],
                    "workflows_per_second": wf.get("workflows_per_second"),
                    "workflow_latency_p50_s": wf_lat.get("p50") if not wf_lat.get("missing") else None,
                    "workflow_latency_p95_s": wf_lat.get("p95") if not wf_lat.get("missing") else None,
                    "client_gateway_total_mbps": mbps,
                    "kbps_per_valid_tps": kbps_per_valid_tps,
                    "cohort_transport_bytes_per_valid": b.get("cohort_transport_bytes_per_valid"),
                    "grpc_bytes_per_attempt": ((b.get("grpc_request_bytes", 0) + b.get("grpc_response_bytes", 0)) / summary["attempts"]) if b and summary["attempts"] else None,
                    "block_count": bm.get("block_count"),
                    "avg_block_creation_latency_s": bm.get("avg_block_creation_latency_s"),
                    "block_creation_p95_s": bm.get("block_creation_p95_s"),
                    "avg_block_bytes": bm.get("avg_block_bytes"),
                    "avg_tx_bytes": bm.get("avg_tx_bytes"),
                    "avg_proposal_bytes": bm.get("avg_proposal_bytes"),
                    "avg_endorsement_bytes": bm.get("avg_endorsement_bytes"),
                    "integrity_errors": "; ".join(summary["integrity_errors"]),
                })
                html_row.update({
                    "status": status,
                    "attempts": summary["attempts"],
                    "valid": summary["outcomes"]["valid"],
                    "invalid": summary["outcomes"]["invalid"],
                    "unresolved": summary["outcomes"]["unresolved"],
                    "missed": summary["missed_slots"],
                    "matching_states": summary["matching_states"],
                    "p50_ms": lat["p50"] * 1000 if lat["p50"] is not None else None,
                    "p95_ms": lat["p95"] * 1000 if lat["p95"] is not None else None,
                    "window_valid_tps": valid_tps,
                    "drain_valid": summary["client_observed_valid_completions_in_drain"],
                    "client_gateway_mbps": mbps,
                    "avg_block_creation_latency_s": bm.get("avg_block_creation_latency_s"),
                    "avg_block_bytes": bm.get("avg_block_bytes"),
                    "avg_tx_bytes": bm.get("avg_tx_bytes"),
                })
            except (OSError, ValueError, KeyError, TypeError) as error:
                row.update(status="ERROR", integrity_errors=str(error))
                html_row.update(status="ERROR")
        rows.append(row)
        html_rows.append(html_row)

    fields = list(dict.fromkeys(k for r in rows for k in r))
    write_csv(batch / "unified-report.csv", rows, fields)
    unified_payload = {
        "batch_id": plan_data["batch_id"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_cases": len(rows),
        "macro_runs": rows,
        "microbench": microbench,
        "crypto_comparison_summary": {
            "config": crypto_comp.get("config"),
            "breakevens": crypto_comp.get("breakevens"),
        } if crypto_comp else None,
    }
    (batch / "unified-report.json").write_text(json.dumps(unified_payload, indent=2) + "\n", encoding="utf-8")

    md_cols = [
        "architecture", "application", "profile", "users", "status",
        "observed_valid_tps", "latency_p95_s", "client_gateway_total_mbps",
        "kbps_per_valid_tps", "avg_block_creation_latency_s", "avg_block_bytes", "model_block_total_bytes",
    ]
    md_lines = [
        f"# Unified Benchmark Report: {plan_data['batch_id']}",
        "",
        "| " + " | ".join(md_cols) + " |",
        "| " + " | ".join("---" for _ in md_cols) + " |",
    ]
    for r in rows:
        def fmt(col):
            val = r.get(col)
            return f"{val:.4f}" if isinstance(val, float) else str(val) if val is not None else ""
        md_lines.append("| " + " | ".join(fmt(c) for c in md_cols) + " |")
    (batch / "unified-report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    if "transactions_per_case" in cfg and "max_in_flight" in cfg:
        page = render_page(batch, plan_data, html_rows, microbench=microbench, crypto_comparison=crypto_comp)
        (batch / "report.html").write_text(page, encoding="utf-8")
    return unified_payload


def execute(plan_data, image, client_container="fabric-benchmark-client", microbench_path=None, crypto_comparison_path=None):
    batch = BENCHMARK / "results" / plan_data["batch_id"]
    batch.mkdir(parents=True, exist_ok=False)
    (batch / "plan.json").write_text(json.dumps(plan_data, indent=2) + "\n", encoding="utf-8")
    net_profile = str(BENCHMARK / "analysis/network_profile.py")
    active_profile = None
    try:
        subprocess.run([
            sys.executable, net_profile, "clear", "--image", image,
            "--client", client_container, "--interface", "auto", "--apply",
        ], cwd=WORKSPACE, check=True)
        for item in plan_data["runs"]:
            run_dir = batch / item["run_id"]
            run_dir.mkdir()
            if active_profile != item["profile"]:
                if active_profile is not None:
                    subprocess.run([
                        sys.executable, net_profile, "clear", "--image", image,
                        "--client", client_container, "--interface", "auto", "--apply",
                    ], cwd=WORKSPACE, check=True)
                subprocess.run([
                    sys.executable, net_profile, item["profile"], "--image", image,
                    "--client", client_container, "--interface", "auto", "--apply",
                ], cwd=WORKSPACE, check=True)
                active_profile = item["profile"]
            res = subprocess.run(item["driver_command"], cwd=WORKSPACE, check=False)
            (run_dir / "driver-exit.json").write_text(json.dumps({"exit_code": res.returncode}) + "\n", encoding="utf-8")
            unified_report(batch, microbench_path, crypto_comparison_path)
    finally:
        subprocess.run([
            sys.executable, net_profile,
            "clear", "--image", image, "--client", client_container, "--interface", "auto", "--apply",
        ], cwd=WORKSPACE, check=False)
    return unified_report(batch, microbench_path, crypto_comparison_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BENCHMARK / "experiments/full-suite.json")
    parser.add_argument("--batch-id", default="full-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6])
    parser.add_argument("--arch", nargs="*", help="Filter architecture modes")
    parser.add_argument("--app", nargs="*", help="Filter applications")
    parser.add_argument("--profile", nargs="*", help="Filter network profiles")
    parser.add_argument("--users", nargs="*", type=int, help="Filter user counts")
    parser.add_argument("--signature-scheme", help="Override signature scheme for all selected cases")
    parser.add_argument("--plan", action="store_true", help="Print plan JSON offline without executing")
    parser.add_argument("--write", type=Path, help="Write plan.json to new output directory without executing")
    parser.add_argument("--report", type=Path, help="Regenerate unified micro+macro report for an existing batch directory")
    parser.add_argument("--microbench", type=Path, help="Path to microbench.json")
    parser.add_argument("--crypto-comparison", type=Path, help="Path to microbench comparison.json")
    parser.add_argument("--run", action="store_true", help="Execute suite against prepared Docker Fabric network")
    parser.add_argument("--image", help="Digest-pinned network tools image for --run")
    parser.add_argument("--client", default="fabric-benchmark-client")
    args = parser.parse_args()

    if args.report:
        payload = unified_report(args.report, args.microbench, args.crypto_comparison)
        print(json.dumps({"batch_id": payload["batch_id"], "total_cases": payload["total_cases"],
                          "csv": str(args.report / "unified-report.csv"),
                          "html": str(args.report / "report.html")}, indent=2))
        return 0

    config = json.loads(args.config.read_text(encoding="utf-8"))
    plan_data = plan(config, args.batch_id, args.arch, args.app, args.profile, args.users, args.signature_scheme)
    if args.write:
        args.write.mkdir(parents=True, exist_ok=False)
        (args.write / "plan.json").write_text(json.dumps(plan_data, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"batch_id": plan_data["batch_id"], "total_cases": plan_data["total_cases"],
                          "plan": str(args.write / "plan.json")}, indent=2))
        return 0
    if args.plan or not args.run:
        print(json.dumps({
            "batch_id": plan_data["batch_id"],
            "total_cases": plan_data["total_cases"],
            "architectures": [a["id"] for a in config["architectures"]],
            "applications": [a["id"] for a in config["applications"]],
            "profiles": list(config["profiles"].keys()),
            "users": config["users"],
            "first_run": plan_data["runs"][0],
        }, indent=2))
        return 0
    if not args.image:
        parser.error("--image is required with --run")
    execute(plan_data, args.image, args.client, args.microbench, args.crypto_comparison)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
