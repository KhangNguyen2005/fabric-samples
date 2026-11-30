#!/usr/bin/env python3
"""Regenerate per-transaction CSVs and the user/bandwidth/latency comparison."""
import argparse
import csv
import json
from pathlib import Path

from reconcile import read, rows, reconcile


def write_csv(path, records, fields):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def summarize_run(directory):
    summary = reconcile(directory)
    (directory / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    commits = rows(directory, "commits.jsonl")
    final = {c["attempt_id"]: c for c in commits}
    initial = {c["attempt_id"]: c for c in commits if c["observation"] == "initial"}
    records = []
    for attempt in rows(directory, "attempts.jsonl"):
        key = attempt["attempt_id"]
        outcome = final.get(key, {"category": "unresolved"})
        original = initial.get(key, {})
        records.append({"slot": attempt["slot"], "user": attempt["user"], "attempt_id": key,
                        "transaction_id": attempt.get("transaction_id"), "category": outcome["category"],
                        "scheduled_at": attempt["scheduled_at"], "started_at": attempt.get("started_at"),
                        "valid_latency_seconds": original.get("elapsed_seconds") if original.get("category") == "valid" else None,
                        "grpc_request_bytes": outcome.get("rpc_bytes", {}).get("grpc_request_bytes"),
                        "grpc_response_bytes": outcome.get("rpc_bytes", {}).get("grpc_response_bytes")})
    fields = ["slot", "user", "attempt_id", "transaction_id", "category", "scheduled_at", "started_at",
              "valid_latency_seconds", "grpc_request_bytes", "grpc_response_bytes"]
    write_csv(directory / "transactions.csv", records, fields)
    return summary


def compare(batch):
    plan = read(batch, "plan.json")
    records = []
    for item in plan["runs"]:
        directory = batch / item["run_id"]
        record = {
            "run_id": item["run_id"],
            "app": item.get("application") or item.get("app") or "asset-transfer",
            "crypto_mode": item.get("crypto_mode") or "baseline-classical",
            "signature_scheme": item.get("signature_scheme") or "ecdsa-p256",
            "profile": item.get("profile") or "unshaped",
            "load_model": item.get("load_model", "fixed-total"),
            "repeat": item.get("repeat", 1),
            "users": item["users"],
            "target_total_tps": item["tps"],
        }
        if not directory.exists():
            record.update(status="PENDING", integrity_errors="")
            records.append(record)
            continue
        try:
            summary = summarize_run(directory)
            b, latency, counts = summary["bandwidth"], summary["latency_seconds"], summary["outcomes"]
            bm = summary.get("block_metrics") or {}
            wf = summary.get("workflow_metrics") or {}
            if b is None:
                raise ValueError("traffic.json missing: bandwidth was not captured")
            valid_tps = summary["client_observed_valid_completions_tps"]
            total_mbps = b["measurement_total_mbps"]
            kbps_per_valid_tps = (total_mbps * 1000.0 / valid_tps) if valid_tps and valid_tps > 0 else None
            wf_lat = wf.get("workflow_latency_seconds") or {}
            record.update(
                app=summary.get("app", record["app"]),
                crypto_mode=summary.get("crypto_mode", record["crypto_mode"]),
                signature_scheme=summary.get("signature_scheme", record["signature_scheme"]),
                status="PASS" if summary["run_passed"] else "INCOMPLETE",
                attempts=summary["attempts"],
                valid=counts["valid"], invalid=counts["invalid"], unresolved=counts["unresolved"],
                not_submitted=counts["not_submitted"], missed=summary["missed_slots"],
                matching_states=summary["matching_states"], latency_samples=latency["sample_count"],
                latency_p50_s=latency["p50"], latency_p95_s=latency["p95"],
                actual_attempted_tps=summary["actual_attempted_tps"],
                observed_valid_tps=valid_tps,
                workflows_per_second=wf.get("workflows_per_second"),
                workflow_latency_p50_s=wf_lat.get("p50") if not wf_lat.get("missing") else None,
                workflow_latency_p95_s=wf_lat.get("p95") if not wf_lat.get("missing") else None,
                client_gateway_sent_mbps=b["measurement_sent_mbps"],
                client_gateway_received_mbps=b["measurement_received_mbps"],
                client_gateway_total_mbps=total_mbps,
                kbps_per_valid_tps=kbps_per_valid_tps,
                cohort_transport_bytes_per_valid=b["cohort_transport_bytes_per_valid"],
                grpc_bytes_per_attempt=(b["grpc_request_bytes"] + b["grpc_response_bytes"]) / summary["attempts"] if summary["attempts"] else None,
                block_count=bm.get("block_count"),
                avg_block_creation_latency_s=bm.get("avg_block_creation_latency_s"),
                block_creation_p95_s=bm.get("block_creation_p95_s"),
                avg_block_bytes=bm.get("avg_block_bytes"),
                avg_tx_bytes=bm.get("avg_tx_bytes"),
                avg_proposal_bytes=bm.get("avg_proposal_bytes"),
                avg_endorsement_bytes=bm.get("avg_endorsement_bytes"),
                integrity_errors="; ".join(summary["integrity_errors"]),
            )
            exit_file = directory / "driver-exit.json"
            if exit_file.exists() and read(directory, "driver-exit.json")["exit_code"] != 0:
                record["status"] = "DRIVER_ERROR"
        except (OSError, ValueError, KeyError, TypeError) as error:
            record.update(status="ERROR", integrity_errors=str(error))
        records.append(record)
    fields = [
        "run_id", "app", "crypto_mode", "signature_scheme", "profile", "load_model", "repeat",
        "users", "target_total_tps", "status", "attempts", "valid", "invalid", "not_submitted",
        "unresolved", "missed", "matching_states", "latency_samples", "latency_p50_s", "latency_p95_s",
        "actual_attempted_tps", "observed_valid_tps", "workflows_per_second",
        "workflow_latency_p50_s", "workflow_latency_p95_s",
        "client_gateway_sent_mbps", "client_gateway_received_mbps", "client_gateway_total_mbps",
        "kbps_per_valid_tps", "cohort_transport_bytes_per_valid", "grpc_bytes_per_attempt",
        "block_count", "avg_block_creation_latency_s", "block_creation_p95_s",
        "avg_block_bytes", "avg_tx_bytes", "avg_proposal_bytes", "avg_endorsement_bytes",
        "integrity_errors",
    ]
    write_csv(batch / "comparison.csv", records, fields)
    columns = [
        "app", "crypto_mode", "profile", "load_model", "repeat", "users", "target_total_tps",
        "status", "valid", "missed", "latency_p50_s", "latency_p95_s",
        "client_gateway_total_mbps", "kbps_per_valid_tps", "avg_block_creation_latency_s", "avg_block_bytes",
    ]
    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    for record in sorted(records, key=lambda r: (r["app"], r["crypto_mode"], r["profile"], r["load_model"], r["repeat"], r["users"])):
        def value(column):
            result = record.get(column)
            return f"{result:.6f}" if isinstance(result, float) else str(result) if result is not None else ""
        lines.append("| " + " | ".join(value(c) for c in columns) + " |")
    lines.extend(["", "Traffic covers the client-to-Gateway connection. Transport Mb/s includes TLS/HTTP/2, excluding TCP/IP headers, ACKs and retransmissions.",
                  "Per-transaction gRPC bytes exclude HTTP/2/TLS. Setup and final reads are excluded. Latency samples are original valid commit-status observations.",
                  "Bandwidth at fixed throughput reports client_gateway_total_mbps at target_total_tps and kbps_per_valid_tps. Block creation latency and block space come from block events/commits.",
                  "Rows are separate runs; p95 values are not pooled across repetitions. Inspect misses, failures and sample counts alongside latency.",
                  "Higher traffic consumption does not establish higher available link capacity. Existing ledger history is retained; run order is saved in plan.json."])
    (batch / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    args = parser.parse_args()
    records = compare(args.batch)
    print((args.batch / "comparison.md").read_text(encoding="utf-8"))
    return 0 if all(r["status"] == "PASS" for r in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
