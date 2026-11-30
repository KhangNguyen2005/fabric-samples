#!/usr/bin/env python3
"""Render saved live benchmark evidence into a standalone HTML/CSV report."""
import argparse
import csv
import hashlib
import json
import shutil
from pathlib import Path

from compare import summarize_run
from report_page import render_page


def _load_optional_json(candidates):
    for path in candidates:
        if path and path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
    return None


def report(batch, microbench_path=None, crypto_comparison_path=None):
    plan = json.loads((batch / "live-plan.json").read_text())
    rows = []
    for case in plan["runs"]:
        directory = batch / case["run_id"]
        row = {
            "case": case["run_id"],
            "app": case.get("application") or case.get("app") or "asset-transfer",
            "crypto_mode": case.get("crypto_mode") or "baseline-classical",
            "signature_scheme": case.get("signature_scheme") or "ecdsa-p256",
            "profile": case["profile"],
            "users": case["users"],
            "status": "PENDING",
        }
        if (directory / "timing.json").exists() and (directory / "state.jsonl").exists():
            try:
                summary = summarize_run(directory)
                latency = summary["latency_seconds"]
                traffic = summary["bandwidth"] or {}
                bm = summary.get("block_metrics") or {}
                valid_tps = summary["client_observed_valid_completions_tps"]
                mbps = traffic.get("measurement_total_mbps")
                kbps_per_valid = (mbps * 1000.0 / valid_tps) if mbps is not None and valid_tps and valid_tps > 0 else None
                row.update(
                    app=summary.get("app", row["app"]),
                    crypto_mode=summary.get("crypto_mode", row["crypto_mode"]),
                    signature_scheme=summary.get("signature_scheme", row["signature_scheme"]),
                    status="PASS" if summary["run_passed"] else "INCOMPLETE",
                    attempts=summary["attempts"],
                    valid=summary["outcomes"]["valid"], invalid=summary["outcomes"]["invalid"],
                    unresolved=summary["outcomes"]["unresolved"], not_submitted=summary["outcomes"]["not_submitted"],
                    missed=summary["missed_slots"], matching_states=summary["matching_states"],
                    latency_samples=latency["sample_count"], p50_ms=latency["p50"] * 1000 if latency["p50"] is not None else None,
                    p95_ms=latency["p95"] * 1000 if latency["p95"] is not None else None,
                    target_tps=summary["target_offered_tps"], actual_tps=summary["actual_attempted_tps"],
                    window_valid_tps=valid_tps,
                    drain_valid=summary["client_observed_valid_completions_in_drain"],
                    cohort_valid_tps=summary["eventual_cohort_valid_per_second"],
                    client_gateway_mbps=mbps,
                    kbps_per_valid_tps=kbps_per_valid,
                    bytes_per_valid=traffic.get("cohort_transport_bytes_per_valid"),
                    block_count=bm.get("block_count"),
                    avg_block_creation_latency_s=bm.get("avg_block_creation_latency_s"),
                    avg_block_bytes=bm.get("avg_block_bytes"),
                    avg_tx_bytes=bm.get("avg_tx_bytes"),
                    integrity_errors="; ".join(summary["integrity_errors"]),
                )
                exit_path = directory / "driver-exit.json"
                if exit_path.exists():
                    row["driver_exit_code"] = json.loads(exit_path.read_text())["exit_code"]
                    if row["driver_exit_code"] != 0 and summary["run_passed"]:
                        row["status"] = "DRIVER_ERROR"
            except (OSError, KeyError, ValueError, TypeError) as error:
                row.update(status="ERROR", integrity_errors=str(error))
        rows.append(row)
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with (batch / "report.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    (batch / "report.json").write_text(json.dumps(rows, indent=2) + "\n")
    bench_root = Path(__file__).resolve().parent.parent
    microbench = _load_optional_json([
        Path(microbench_path) if microbench_path else None,
        batch / "microbench.json",
        bench_root / "microbench/out/microbench.json",
    ])
    crypto_comp = _load_optional_json([
        Path(crypto_comparison_path) if crypto_comparison_path else None,
        batch / "crypto-comparison.json",
        bench_root / "microbench/out/comparison.json",
    ])
    page = render_page(batch, plan, rows, microbench=microbench, crypto_comparison=crypto_comp)
    (batch / "report.html").write_text(page, encoding="utf-8")
    renderer = batch / "report-generator-source"
    renderer.mkdir(exist_ok=True)
    hashes = {}
    for name in ("live_report.py", "report_page.py", "report_template.html", "compare.py", "reconcile.py"):
        source = Path(__file__).resolve().parent / name
        if source.resolve() != (renderer / name).resolve():
            shutil.copy2(source, renderer / name)
        hashes[name] = hashlib.sha256(source.read_bytes()).hexdigest()
    (batch / "report-generator-sha256.json").write_text(json.dumps(hashes, indent=2) + "\n")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    args = parser.parse_args()
    report(args.batch)
    print(args.batch / "report.html")
