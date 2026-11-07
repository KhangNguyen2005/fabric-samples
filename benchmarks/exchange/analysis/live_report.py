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


def report(batch):
    plan = json.loads((batch / "live-plan.json").read_text())
    rows = []
    for case in plan["runs"]:
        directory = batch / case["run_id"]
        row = {"case": case["run_id"], "profile": case["profile"], "users": case["users"], "status": "PENDING"}
        if (directory / "timing.json").exists() and (directory / "state.jsonl").exists():
            try:
                summary = summarize_run(directory)
                latency = summary["latency_seconds"]
                traffic = summary["bandwidth"] or {}
                row.update(status="PASS" if summary["run_passed"] else "INCOMPLETE", attempts=summary["attempts"],
                           valid=summary["outcomes"]["valid"], invalid=summary["outcomes"]["invalid"],
                           unresolved=summary["outcomes"]["unresolved"], not_submitted=summary["outcomes"]["not_submitted"],
                           missed=summary["missed_slots"], matching_states=summary["matching_states"],
                           latency_samples=latency["sample_count"], p50_ms=latency["p50"] * 1000 if latency["p50"] is not None else None,
                           p95_ms=latency["p95"] * 1000 if latency["p95"] is not None else None,
                           target_tps=summary["target_offered_tps"], actual_tps=summary["actual_attempted_tps"],
                           window_valid_tps=summary["client_observed_valid_completions_tps"],
                           drain_valid=summary["client_observed_valid_completions_in_drain"],
                           cohort_valid_tps=summary["eventual_cohort_valid_per_second"],
                           client_gateway_mbps=traffic.get("measurement_total_mbps"),
                           bytes_per_valid=traffic.get("cohort_transport_bytes_per_valid"),
                           integrity_errors="; ".join(summary["integrity_errors"]))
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
    page = render_page(batch, plan, rows)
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
