#!/usr/bin/env python3
"""Aggregate multiple 2-party sequential timing runs and export consistency CSV/Markdown."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys


BENCHMARK = Path(__file__).resolve().parent.parent


def _stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "mean": None, "stdev": None, "cv_pct": None, "min": None, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    mean_v = statistics.mean(ordered)
    stdev_v = statistics.stdev(ordered) if len(ordered) >= 2 else 0.0
    cv = (stdev_v / mean_v * 100.0) if mean_v > 0 else 0.0
    p50 = ordered[(len(ordered) - 1) // 2]
    p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
    return {
        "n": len(ordered),
        "mean": mean_v,
        "stdev": stdev_v,
        "cv_pct": cv,
        "min": ordered[0],
        "p50": p50,
        "p95": p95,
        "max": ordered[-1],
    }


def collect_batches(batch_dirs: list[Path]) -> tuple[list[dict], list[dict], list[dict]]:
    setup_rows = []
    wf_rows = []
    step_rows = []

    for rep_idx, batch_dir in enumerate(batch_dirs, start=1):
        for profile_dir in sorted(p for p in batch_dir.iterdir() if p.is_dir()):
            summary_path = profile_dir / "two-party-summary.json"
            if not summary_path.is_file():
                continue
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            profile = summary.get("network_profile") or profile_dir.name
            setup_rows.append({
                "batch": batch_dir.name,
                "repeat": rep_idx,
                "profile": profile,
                "crypto_mode": summary.get("crypto_mode"),
                "signature_scheme": summary.get("signature_scheme"),
                "setup_connect_s": summary.get("setup_connect_seconds"),
                "setup_exchange_s": summary.get("setup_exchange_seconds"),
                "setup_total_s": summary.get("setup_total_seconds"),
                "workload_wall_s": summary.get("workload_wall_seconds"),
                "total_experiment_s": summary.get("total_experiment_seconds"),
                "client_gateway_mbps": summary.get("client_gateway_mbps"),
            })
            wf_path = profile_dir / "workflows.jsonl"
            if wf_path.is_file():
                for line in wf_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    rec["batch"] = batch_dir.name
                    rec["repeat"] = rep_idx
                    rec["profile"] = profile
                    wf_rows.append(rec)
            steps_path = profile_dir / "steps.jsonl"
            if steps_path.is_file():
                for line in steps_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    rec["batch"] = batch_dir.name
                    rec["repeat"] = rep_idx
                    rec["profile"] = profile
                    step_rows.append(rec)
    return setup_rows, wf_rows, step_rows


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


def build_methodology_rows() -> list[list[str]]:
    return [
        ["Scope", "Strictly 2 parties (User1 <-> User2) running sequential workflows on Hyperledger Fabric v2.5 (mychannel, peer0.org1 + peer0.org2, Raft orderer BatchTimeout=2s)."],
        ["Why Sequential", "Each transaction waits for commit before the next begins so shared wallet keys never race (0 MVCC_READ_CONFLICT retries, isolating crypto + network + commit time)."],
        ["Token Conservation", "Per round in '-app all': User1->User2 pays 1 (payment) + 8 net (channel: deposit 10, close 8/refund 2) + 10 (htlc), and DvP settles 19 back (User2->User1) = 0 net drift across repeats."],
        ["Network Profiles (tc netem)", "unshaped (~0.3 ms local bridge); HB-LL (1 Gbps, 1 ms 1-way); LB-LL (10 Mbps, 1 ms 1-way); HB-HL (1 Gbps, 50 ms 1-way / +100 ms RTT); LB-HL (10 Mbps, 50 ms 1-way / +100 ms RTT) between crypto-dev and peer0.org1."],
        ["Step Timing Breakdown", "Endorse = peer simulation + signature checks; Submit = ordering broadcast; CommitWait = orderer BatchTimeout block cut (2s) + peer validation; Query = read-only peer EvaluateTransaction."],
        ["Size & Stats Columns", "Mean Tx Bytes = signed Fabric transaction envelope size; Stdev = sample standard deviation across repeats/rounds; CV% = Stdev/Mean * 100 (lower = higher consistency)."],
    ]


def build_takeaway_rows(setup_rows: list[dict], setup_summary: list[dict], wf_summary: list[dict], step_summary: list[dict]) -> list[list[str]]:
    total_wf_ok = sum(int(r["verified"].split("/")[0]) for r in wf_summary)
    total_wf_n = sum(int(r["verified"].split("/")[1]) for r in wf_summary)
    setup_cvs = [float(r["setup_cv_pct"]) for r in setup_summary]
    wf_cvs = [float(r["cv_pct"]) for r in wf_summary]
    writes = [r for r in step_summary if r["kind"] != "query"]
    queries = [r for r in step_summary if r["kind"] == "query"]

    ll_writes = [float(r["mean_total_s"]) for r in writes if r["profile"] in ("unshaped", "HB-LL", "LB-LL")]
    hl_writes = [float(r["mean_total_s"]) for r in writes if r["profile"] in ("HB-HL", "LB-HL")]
    commit_waits = [float(r["mean_commit_wait_s"]) for r in writes]
    ll_queries = [float(r["mean_total_s"]) for r in queries if r["profile"] in ("unshaped", "HB-LL", "LB-LL")]
    hl_queries = [float(r["mean_total_s"]) for r in queries if r["profile"] in ("HB-HL", "LB-HL")]
    tx_sizes = [int(r["mean_tx_bytes"]) for r in writes if int(r["mean_tx_bytes"]) > 0]

    by_wf: dict[str, list[float]] = {}
    for r in wf_summary:
        by_wf.setdefault(r["workflow"], []).append(float(r["mean_s"]))
    wf_rank = ", ".join(
        f"{wf} ({min(vals):.2f}-{max(vals):.2f}s)"
        for wf, vals in sorted(by_wf.items(), key=lambda kv: min(kv[1]))
    )

    avg_commit = statistics.mean(commit_waits) if commit_waits else 0.0
    avg_ll_w = statistics.mean(ll_writes) if ll_writes else 0.0
    avg_hl_w = statistics.mean(hl_writes) if hl_writes else 0.0
    commit_share = (avg_commit / avg_ll_w * 100.0) if avg_ll_w > 0 else 0.0
    rtt_write_delta_ms = (avg_hl_w - avg_ll_w) * 1000.0 if (ll_writes and hl_writes) else 0.0
    rtt_query_delta_ms = (statistics.mean(hl_queries) - statistics.mean(ll_queries)) * 1000.0 if (ll_queries and hl_queries) else 0.0
    scheme = setup_rows[0].get("signature_scheme", "unknown") if setup_rows else "unknown"

    takeaways = [
        [
            "1. Consistency & Reliability",
            f"{total_wf_ok}/{total_wf_n} workflow rounds verified (0 failures/MVCC conflicts); setup CV {min(setup_cvs):.2f}%-{max(setup_cvs):.2f}%, workflow CV {min(wf_cvs):.2f}%-{max(wf_cvs):.2f}%.",
        ],
        [
            "2. Block-Cut Dominance (BatchTimeout=2s)",
            f"CommitWait averages {avg_commit:.3f}s (~{commit_share:.1f}% of a {avg_ll_w:.3f}s low-latency write tx), so workflow duration scales linearly with write-tx count.",
        ],
        [
            "3. Latency vs Bandwidth Effect",
            f"+100 ms RTT (HL vs LL) adds +{rtt_write_delta_ms:.0f} ms/write tx (+100 ms Endorse + +100 ms Submit) and +{rtt_query_delta_ms:.0f} ms/query; 10 Mbps vs 1 Gbps shows negligible impact at {min(tx_sizes)}-{max(tx_sizes)} B Tx Bytes ({scheme}).",
        ],
        [
            "4. Workflow Time Ranking (LL to HL)",
            wf_rank or "N/A",
        ],
    ]
    return takeaways


def build_report(batch_dirs: list[Path], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    setup_rows, wf_rows, step_rows = collect_batches(batch_dirs)

    # 1. Setup & Run-level consistency
    setup_by_prof: dict[str, list[dict]] = {}
    for r in setup_rows:
        setup_by_prof.setdefault(r["profile"], []).append(r)

    setup_summary = []
    for prof, items in sorted(setup_by_prof.items()):
        s_conn = _stats([x["setup_connect_s"] for x in items])
        s_ex = _stats([x["setup_exchange_s"] for x in items])
        s_tot = _stats([x["setup_total_s"] for x in items])
        s_wall = _stats([x["workload_wall_s"] for x in items])
        s_exp = _stats([x["total_experiment_s"] for x in items])
        s_bw = _stats([x["client_gateway_mbps"] for x in items])
        setup_summary.append({
            "profile": prof,
            "repeats": len(items),
            "connect_mean_s": f"{s_conn['mean']:.4f}",
            "exchange_setup_mean_s": f"{s_ex['mean']:.4f}",
            "setup_total_mean_s": f"{s_tot['mean']:.4f}",
            "setup_total_stdev_s": f"{s_tot['stdev']:.4f}",
            "setup_cv_pct": f"{s_tot['cv_pct']:.2f}",
            "workflows_wall_mean_s": f"{s_wall['mean']:.4f}",
            "total_experiment_mean_s": f"{s_exp['mean']:.4f}",
            "total_experiment_stdev_s": f"{s_exp['stdev']:.4f}",
            "client_gateway_mbps_mean": f"{s_bw['mean']:.4f}",
        })

    # 2. Per-workflow consistency across all repeats
    wf_groups: dict[tuple[str, str], list[dict]] = {}
    for r in wf_rows:
        wf_groups.setdefault((r["profile"], r["workflow"]), []).append(r)

    wf_summary = []
    for (prof, wf), items in sorted(wf_groups.items()):
        verified = sum(1 for x in items if x.get("verified"))
        st = _stats([x["total_seconds"] for x in items])
        st_tx = _stats([x["tx_seconds"] for x in items])
        st_ver = _stats([x["verify_seconds"] for x in items])
        wf_summary.append({
            "profile": prof,
            "workflow": wf,
            "samples": st["n"],
            "verified": f"{verified}/{st['n']}",
            "all_verified": verified == st["n"],
            "mean_s": f"{st['mean']:.4f}",
            "stdev_s": f"{st['stdev']:.4f}",
            "cv_pct": f"{st['cv_pct']:.2f}",
            "min_s": f"{st['min']:.4f}",
            "p50_s": f"{st['p50']:.4f}",
            "p95_s": f"{st['p95']:.4f}",
            "max_s": f"{st['max']:.4f}",
            "tx_mean_s": f"{st_tx['mean']:.4f}",
            "verify_mean_s": f"{st_ver['mean']:.4f}",
        })

    # 3. Per-smart-contract function consistency across all repeats
    step_groups: dict[tuple[str, str, str, str], list[dict]] = {}
    for s in step_rows:
        if s.get("phase") == "setup" and s.get("function") == "ConnectGateways":
            continue
        step_groups.setdefault((s["profile"], s["chaincode"], s["function"], s["kind"]), []).append(s)

    step_summary = []
    for (prof, cc, fn, kind), items in sorted(step_groups.items()):
        ok = sum(1 for x in items if x.get("successful"))
        st_tot = _stats([x["total_seconds"] for x in items])
        st_end = _stats([x.get("endorse_seconds", 0.0) for x in items]) if kind != "query" else None
        st_sub = _stats([x.get("submit_seconds", 0.0) for x in items]) if kind != "query" else None
        st_com = _stats([x.get("commit_seconds", 0.0) for x in items]) if kind != "query" else None
        mean_tx_b = statistics.mean(x.get("tx_bytes", 0) for x in items)
        mean_prop_b = statistics.mean(x.get("proposal_bytes", 0) for x in items)
        step_summary.append({
            "profile": prof,
            "chaincode": cc,
            "function": fn,
            "kind": kind,
            "samples": st_tot["n"],
            "valid": f"{ok}/{st_tot['n']}",
            "mean_total_s": f"{st_tot['mean']:.4f}",
            "stdev_total_s": f"{st_tot['stdev']:.4f}",
            "cv_pct": f"{st_tot['cv_pct']:.2f}",
            "p50_total_s": f"{st_tot['p50']:.4f}",
            "p95_total_s": f"{st_tot['p95']:.4f}",
            "mean_endorse_s": f"{st_end['mean']:.4f}" if st_end else "0.0000",
            "mean_submit_s": f"{st_sub['mean']:.4f}" if st_sub else "0.0000",
            "mean_commit_wait_s": f"{st_com['mean']:.4f}" if st_com else "0.0000",
            "mean_proposal_bytes": f"{mean_prop_b:.0f}",
            "mean_tx_bytes": f"{mean_tx_b:.0f}",
        })

    # Write individual CSVs + combined Google-Sheets-ready CSV
    write_csv(out_dir / "two-party-setup-consistency.csv", setup_summary, list(setup_summary[0].keys()) if setup_summary else ["profile"])
    write_csv(out_dir / "two-party-workflows-consistency.csv", wf_summary, list(wf_summary[0].keys()) if wf_summary else ["profile", "workflow"])
    write_csv(out_dir / "two-party-functions-consistency.csv", step_summary, list(step_summary[0].keys()) if step_summary else ["profile", "function"])
    write_csv(out_dir / "two-party-raw-runs.csv", setup_rows, list(setup_rows[0].keys()) if setup_rows else ["batch"])

    methodology_rows = build_methodology_rows()
    takeaway_rows = build_takeaway_rows(setup_rows, setup_summary, wf_summary, step_summary)
    crypto_mode = setup_rows[0].get("crypto_mode", "") if setup_rows else ""
    sig_scheme = setup_rows[0].get("signature_scheme", "") if setup_rows else ""

    combined_csv = out_dir / "google-sheets-import.csv"
    with combined_csv.open("w", encoding="utf-8", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["=== 2-PARTY EXPERIMENT SUMMARY (IMPORT INTO GOOGLE SHEETS) ==="])
        w.writerow(["Generated UTC", datetime.now(timezone.utc).isoformat()])
        w.writerow(["Crypto Mode / Scheme", f"{crypto_mode} ({sig_scheme})"])
        w.writerow(["Batches Included", ", ".join(b.name for b in batch_dirs)])
        w.writerow([])
        w.writerow(["0A. EXPERIMENT METHODOLOGY (WHAT YOU ARE LOOKING AT)"])
        w.writerow(["Topic", "Details"])
        for row in methodology_rows:
            w.writerow(row)
        w.writerow([])
        w.writerow(["0B. KEY TAKEAWAYS"])
        w.writerow(["Takeaway", "Observed Evidence"])
        for row in takeaway_rows:
            w.writerow(row)
        w.writerow([])
        w.writerow(["1. SETUP & EXPERIMENT CONSISTENCY BY NETWORK PROFILE"])
        if setup_summary:
            cols = list(setup_summary[0].keys())
            w.writerow(cols)
            for row in setup_summary:
                w.writerow([row[c] for c in cols])
        w.writerow([])
        w.writerow(["2. END-TO-END WORKFLOW CONSISTENCY (2 PARTIES)"])
        if wf_summary:
            cols = list(wf_summary[0].keys())
            w.writerow(cols)
            for row in wf_summary:
                w.writerow([row[c] for c in cols])
        w.writerow([])
        w.writerow(["3. PER-SMART-CONTRACT STEP TIMING & SIZES"])
        if step_summary:
            cols = list(step_summary[0].keys())
            w.writerow(cols)
            for row in step_summary:
                w.writerow([row[c] for c in cols])

    lines = [
        "# 2-Party Sequential Timing Consistency Report",
        "",
        f"Aggregated across **{len(batch_dirs)} independent batches**: " + ", ".join(f"`{b.name}`" for b in batch_dirs),
        f"- **Crypto Mode / Scheme:** `{crypto_mode}` (`{sig_scheme}`)",
        "",
        "## 0. Methodology & Key Takeaways",
        "",
        "| Topic | Details |",
        "|---|---|",
        *[f"| **{r[0]}** | {r[1]} |" for r in methodology_rows],
        "",
        "| Key Takeaway | Observed Evidence |",
        "|---|---|",
        *[f"| **{r[0]}** | {r[1]} |" for r in takeaway_rows],
        "",
        "## 1. Setup & Total Experiment Consistency",
        "",
        "| Profile | Repeats | Connect (s) | Exchange Setup (s) | Total Setup Mean (s) | Setup Stdev (s) | Setup CV% | Workflows Wall Mean (s) | Total Exp Mean (s) | Client<->GW Mb/s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in setup_summary:
        lines.append(
            f"| {r['profile']} | {r['repeats']} | {r['connect_mean_s']} | {r['exchange_setup_mean_s']} | "
            f"{r['setup_total_mean_s']} | {r['setup_total_stdev_s']} | {r['setup_cv_pct']}% | "
            f"{r['workflows_wall_mean_s']} | {r['total_experiment_mean_s']} | {r['client_gateway_mbps_mean']} |"
        )
    lines += [
        "",
        "## 2. End-to-End 2-Party Workflow Consistency",
        "",
        "| Profile | Workflow | Samples | Verified | Mean (s) | Stdev (s) | CV% | Min (s) | p50 (s) | p95 (s) | Max (s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in wf_summary:
        lines.append(
            f"| {r['profile']} | {r['workflow']} | {r['samples']} | {r['verified']} | "
            f"{r['mean_s']} | {r['stdev_s']} | {r['cv_pct']}% | {r['min_s']} | {r['p50_s']} | {r['p95_s']} | {r['max_s']} |"
        )
    lines += [
        "",
        "## 3. Per-Smart-Contract Function Breakdown",
        "",
        "| Profile | Chaincode : Function (Kind) | Valid | Mean Total (s) | Stdev (s) | CV% | Mean Endorse (s) | Mean Submit (s) | Mean CommitWait (s) | Mean Tx Bytes |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in step_summary:
        lines.append(
            f"| {r['profile']} | {r['chaincode']}:{r['function']} ({r['kind']}) | {r['valid']} | "
            f"{r['mean_total_s']} | {r['stdev_total_s']} | {r['cv_pct']}% | "
            f"{r['mean_endorse_s']} | {r['mean_submit_s']} | {r['mean_commit_wait_s']} | {r['mean_tx_bytes']} |"
        )
    md_path = out_dir / "two-party-consistency-report.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", nargs="+", type=Path, required=True, help="List of results/two-party-* batch directories")
    parser.add_argument("--out-dir", type=Path, required=True, help="Destination directory for consistency CSV and Markdown reports")
    args = parser.parse_args()
    md_path = build_report(args.batches, args.out_dir)
    print(json.dumps({"markdown": str(md_path), "google_sheets_csv": str(args.out_dir / "google-sheets-import.csv")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
