#!/usr/bin/env python3
"""Render saved live benchmark evidence into a standalone HTML/CSV report."""
import argparse
import csv
import hashlib
import html
import json
import shutil
from pathlib import Path

from compare import summarize_run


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
    completed = [r for r in rows if r["status"] == "PASS"]
    valid = sum(r.get("valid", 0) for r in rows)
    attempts = sum(r.get("attempts", 0) for r in rows)
    matching = sum(r.get("matching_states", 0) for r in rows)
    calibration_rows = []
    for profile in ["unshaped", *plan["config"]["profiles"]]:
        directory = batch / "calibration" / profile
        values = []
        forward_rtt = "—"
        for direction in ("forward", "reverse"):
            p = directory / (direction + ".json")
            if p.exists():
                data = json.loads(p.read_text())
                end = data.get("end", {})
                values.append(f"{end['sum_received']['bits_per_second'] / 1e6:.2f}" if "sum_received" in end else "ERROR")
                if direction == "forward":
                    rtts = [s.get("sender", {}).get("mean_rtt") for s in end.get("streams", [])]
                    rtts = [rtt for rtt in rtts if rtt is not None]
                    if rtts:
                        forward_rtt = f"{sum(rtts) / len(rtts) / 1000:.2f}"
            else:
                values.append("pending")
        settings = plan["profiles"].get(profile, {"mbit": "uncapped", "delay_ms": 0})
        calibration_rows.append(f"<tr><td>{profile}</td><td>{settings['mbit']}</td><td>{settings['delay_ms']}</td><td>{values[0]}</td><td>{values[1]}</td><td>{forward_rtt}</td></tr>")
    table = []
    for row in sorted(rows, key=lambda r: (r["profile"], r["users"])):
        def value(key, decimals=2):
            v = row.get(key)
            return f"{v:.{decimals}f}" if isinstance(v, float) else html.escape(str(v)) if v is not None else "—"
        table.append("<tr>" + f"<td><a href='{html.escape(row['case'])}/summary.json'>{row['profile']}</a></td>" +
                     "".join(f"<td>{value(k)}</td>" for k in ("users", "status", "attempts", "valid", "missed", "unresolved", "p50_ms", "p95_ms", "window_valid_tps", "drain_valid", "client_gateway_mbps")) + "</tr>")
    bars = []
    max_latency = max([r.get("p95_ms") or 0 for r in rows] + [1])
    for row in sorted(completed, key=lambda r: (r["profile"], r["users"])):
        width = 100 * row["p95_ms"] / max_latency
        bars.append(f"<div class='barrow'><span>{row['profile']} · {row['users']} users</span><div class='track'><div class='bar' style='width:{width:.2f}%'></div></div><b>{row['p95_ms']:.0f} ms</b></div>")
    findings = []
    if len(completed) == len(rows):
        findings.append(f"All {len(rows)} cases passed commit/state reconciliation: {valid:,}/{attempts:,} valid transfers and {matching:,} matching final states.")
        low = [r["p95_ms"] for r in completed if r["profile"].endswith("LL")]
        high = [r["p95_ms"] for r in completed if r["profile"].endswith("HL")]
        findings.append(f"Observed p95 range: {min(low):.0f}–{max(low):.0f} ms under low added delay; {min(high):.0f}–{max(high):.0f} ms under high added delay.")
        traffic_values = [r["client_gateway_mbps"] for r in completed if r.get("client_gateway_mbps") is not None]
        if traffic_values:
            findings.append(f"Measured client/Gateway traffic was {min(traffic_values):.2f}–{max(traffic_values):.2f} Mbit/s total, below the 10 Mbit/s low-bandwidth cap. This offered workload does not establish performance under bandwidth saturation.")
        block_path = batch / "network/block-settings.json"
        if block_path.exists():
            settings = json.loads(block_path.read_text())
            size = settings["BatchSize"]["value"]["max_message_count"]
            timeout = settings["BatchTimeout"]["value"]["timeout"]
            findings.append(f"The deployed channel cuts blocks at {size} transactions or {timeout}. Completion latency near that interval is consistent with batching; this run does not isolate the cause of each delay.")
        findings.append("This offered-load test does not establish maximum TPS or a statistically reliable ranking between profiles.")
    elif any(r["status"] == "PENDING" for r in rows):
        findings.append(f"{len(completed)}/{len(rows)} cases have passed so far. Pending and incomplete cases remain visible.")
    else:
        misses = sum(r.get("missed", 0) for r in rows)
        invalid = sum(r.get("invalid", 0) for r in rows)
        unresolved = sum(r.get("unresolved", 0) for r in rows)
        findings.append(f"All {len(rows)} planned cases finished: {len(completed)} passed, {len(rows) - len(completed)} incomplete. The original incomplete observations are retained.")
        findings.append(f"{valid:,}/{attempts:,} submitted transfers committed validly; {misses} scheduling slots were missed. Invalid commits: {invalid}; unresolved submissions: {unresolved}. Final states matched: {matching:,}.")
        findings.append("Missed slots are generator omissions, not failed ledger transactions. They prevent that case from passing the target-load/identity-coverage check.")
        observed = [r for r in rows if r.get("p95_ms") is not None]
        if observed:
            findings.append(f"Observed p95 completion latency spans {min(r['p95_ms'] for r in observed):.0f}–{max(r['p95_ms'] for r in observed):.0f} ms across the recorded cases, including the incomplete case's valid submissions.")
        traffic_values = [r["client_gateway_mbps"] for r in rows if r.get("client_gateway_mbps") is not None]
        if traffic_values:
            findings.append(f"Workload traffic was {min(traffic_values):.2f}–{max(traffic_values):.2f} Mbit/s total, below the 10 Mbit/s cap. These runs do not establish bandwidth saturation or maximum TPS.")
    page = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fabric live benchmark report</title><style>
body{font:15px/1.55 system-ui,sans-serif;color:#203047;background:#f3f6fa;margin:0}main{max-width:1250px;margin:auto;padding:40px 26px}h1{font-size:34px;line-height:1.15;margin:10px 0}h2{margin-top:0;font-size:21px}.eyebrow{color:#196c64;font-weight:700;letter-spacing:.06em;text-transform:uppercase}.sub{color:#536174}.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin:24px 0}.card,section{background:white;border:1px solid #dce3eb;border-radius:12px;padding:23px;margin-bottom:22px}.card{margin:0}.number{font-size:30px;font-weight:750;color:#14685f}table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:right;padding:11px 9px;border-bottom:1px solid #e5eaf0;white-space:nowrap}td:first-child,th:first-child{text-align:left}th{color:#526075;font-size:12px}a{color:#126d79}.scroll{overflow:auto}.barrow{display:grid;grid-template-columns:190px 1fr 85px;align-items:center;gap:12px;font-size:13px;margin:10px 0}.track{background:#eef3f5;border-radius:3px;height:16px}.bar{background:#248c83;border-radius:3px;height:16px}.note{font-size:13px;color:#526075}code{background:#eef2f6;padding:2px 5px;border-radius:4px}li{margin:7px 0}@media(max-width:700px){.cards{grid-template-columns:1fr}.barrow{grid-template-columns:140px 1fr 70px}main{padding:24px 15px}}@media print{body{background:white}main{padding:0}section{break-inside:avoid}}</style><main>
"""
    page += f"<div class='eyebrow'>Measured Fabric 2.5.16 · asset transfer</div><h1>Live benchmark report</h1><p class='sub'>November 7, 2026 · {html.escape(plan['batch_id'])} · Go Gateway driver · classical ECDSA</p>"
    page += f"<div class='cards'><div class='card'><div class='number'>{len(completed)} / {len(rows)}</div>Cases passed</div><div class='card'><div class='number'>{valid:,} / {attempts:,}</div>Valid / attempted transfers</div><div class='card'><div class='number'>{matching:,}</div>Final states matched</div></div>"
    page += "<section><h2>What this run shows</h2><ul>" + "".join(f"<li>{html.escape(f)}</li>" for f in findings) + "</ul></section>"
    page += "<section><h2>Parameters</h2><p>5, 20 and 100 distinct signing identities. Each case schedules 200 independent transfers at 5 total TPS for 40 seconds, with a bounded drain and 64 requests maximum in flight. One repetition per case. A separate 25-transfer warm-up precedes each profile.</p><p class='note'>This is the exploratory subset, not the full 120-case Caliper capacity suite. All organizations, peers, policy and crypto settings are held fixed. Two organizations, two peers, one Raft orderer. Existing ledger history is retained; case order and source hashes are saved.</p></section>"
    if (batch / "continuation.json").exists():
        page += "<section><h2>Scheduling interruption</h2><p>The original 20-user LB-HL case missed slots 71 and 165 after their 200 ms scheduling deadlines. All 198 actual submissions committed validly, and all 200 final states matched the reconciled outcomes. The generator stopped as configured. After confirming zero unresolved transactions, the unstarted 100-user case was completed with a fresh calibration and 25-transfer warm-up. The incomplete cohort was retained and was not retried.</p><p class='note'>Continuation calibration and commands are saved under calibration/LB-HL-continuation and continuation.json. The precise cause of the scheduler delays was not isolated.</p></section>"
    page += "<section><h2>Network calibration</h2><p class='note'>Client ↔ Org1 Gateway only, filtered IPv4 TCP ports 7051/5201. Values below are measured TCP receive throughput; a configured cap does not guarantee achieved throughput. TCP RTT comes from TCP_INFO during the forward throughput test, including queueing under load; it is not an unloaded delay measurement. Calibration runs separately from Fabric workload traffic.</p><div class='scroll'><table><tr><th>Profile</th><th>Cap Mbit/s</th><th>Added one-way ms</th><th>Forward Mbit/s</th><th>Reverse Mbit/s</th><th>Loaded TCP RTT ms</th></tr>" + "".join(calibration_rows) + "</table></div></section>"
    page += "<section><h2>Case results</h2><div class='scroll'><table><tr><th>Profile / raw summary</th><th>Users</th><th>Status</th><th>Attempted</th><th>Valid</th><th>Missed</th><th>Unresolved</th><th>p50 ms</th><th>p95 ms</th><th>Window valid TPS</th><th>Drain valid</th><th>Traffic Mbit/s</th></tr>" + "".join(table) + "</table></div><p class='note'>Latency: client operation start → original valid commit-status observation, nearest-rank percentiles, 200 samples per fully successful case. Window TPS excludes completions after the 40-second window. Drain completions are listed separately. Traffic includes client socket TLS/HTTP/2 bytes; excludes TCP/IP headers, retransmissions and peer/orderer links.</p></section>"
    page += "<section><h2>p95 completion latency</h2>" + "".join(bars) + "<p class='note'>Bars show passing cases only; incomplete cases remain in the results table. Individual runs do not provide error bounds or show a causal ranking across single observations.</p></section>"
    page += "<section><h2>Scope and evidence</h2><p>Auction, payment, fair exchange, PQ signing and Caliper were not run in this report. Capacity, stable tail latency and production behavior require longer repeated runs. Inspect calibration RTT/queue/drop records alongside the configured delay. The single orderer does not test fault tolerance.</p><p><a href='report.csv'>Download CSV</a> · <a href='report.json'>Result JSON</a> · <a href='live-plan.json'>Saved plan</a> · <a href='source-sha256.json'>Source hashes</a> · <a href='cleanup.json'>Shaping cleanup status</a></p></section></main></html>"
    (batch / "report.html").write_text(page, encoding="utf-8")
    renderer = batch / "report-generator-source"
    renderer.mkdir(exist_ok=True)
    hashes = {}
    for name in ("live_report.py", "compare.py", "reconcile.py"):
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
