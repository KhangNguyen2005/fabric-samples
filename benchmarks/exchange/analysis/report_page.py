"""Build the explanatory HTML from saved benchmark observations."""
from datetime import datetime
import html
import json
from pathlib import Path
from string import Template


PROFILE_NAMES = {
    "HB-LL": "High bandwidth, low added latency",
    "LB-LL": "Low bandwidth, low added latency",
    "HB-HL": "High bandwidth, high added latency",
    "LB-HL": "Low bandwidth, high added latency",
}


def render_page(batch, plan, rows):
    cfg = plan["config"]
    count = cfg["transactions_per_case"]
    rate = cfg["total_tps"]
    seconds = count / rate
    interval = 1000 / rate
    network_rows = []
    for profile in cfg["profiles"]:
        settings = plan["profiles"][profile]
        measured = []
        for direction in ("forward", "reverse"):
            path = batch / "calibration" / profile / (direction + ".json")
            if path.exists():
                data = json.loads(path.read_text())
                bps = data.get("end", {}).get("sum_received", {}).get("bits_per_second")
                measured.append(f"{bps / 1e6:.2f}" if bps is not None else "Unavailable")
            else:
                measured.append("Pending")
        network_rows.append(
            f"<tr><th scope='row'>{profile}<small>{PROFILE_NAMES.get(profile, profile)}</small></th>"
            f"<td>{settings['mbit']:,}</td><td>{settings['delay_ms']}</td>"
            f"<td>{measured[0]}</td><td>{measured[1]}</td></tr>")
    population_rows = "".join(
        f"<tr><th scope='row'>{users}</th><td>{count // users}</td><td>{count}</td>"
        f"<td>{users / rate:g} seconds</td></tr>" for users in cfg["users"])
    order = {profile: index for index, profile in enumerate(cfg["profiles"])}
    results = []
    for row in sorted(rows, key=lambda r: (order[r["profile"]], r["users"])):
        def number(key, divisor=1, precision=0):
            value = row.get(key)
            return f"{value / divisor:.{precision}f}" if value is not None else "—"
        incomplete = row["status"] == "INCOMPLETE"
        css = " class='incomplete'" if incomplete else ""
        status = "Incomplete*" if incomplete else row["status"].title()
        results.append(
            f"<tr{css}><th scope='row'><a href='{html.escape(row['case'])}/summary.json'>{row['profile']}</a></th>"
            f"<td>{row['users']}</td><td><span class='status'>{html.escape(status)}</span></td>"
            f"<td>{number('valid')} / {count}</td><td>{number('missed')}</td>"
            f"<td>{number('p50_ms', 1000, 3)}</td><td>{number('p95_ms', 1000, 3)}</td>"
            f"<td>{number('window_valid_tps', precision=3)}</td><td>{number('drain_valid')}</td></tr>")
    totals = {key: sum(r.get(key, 0) for r in rows) for key in
              ("valid", "attempts", "missed", "invalid", "unresolved", "matching_states")}
    passed = sum(r["status"] == "PASS" for r in rows)
    example = next((r for r in rows if r["profile"] == "HB-HL" and r["users"] == 100 and r.get("valid")), None)
    throughput_example = "A completion observed after the scheduling window counts toward eventual valid commits, but not toward throughput inside that window."
    if example:
        inside = example["valid"] - example["drain_valid"]
        throughput_example = (
            f"Actual example: HB-HL with 100 users committed {example['valid']} transfers eventually. "
            f"{example['drain_valid']} completed after {seconds:g} seconds, leaving {inside} inside the window. "
            f"Window throughput = {inside} ÷ {seconds:g} = <strong>{inside / seconds:.3f} TPS</strong>.")
    traffic = [r["client_gateway_mbps"] for r in rows if r.get("client_gateway_mbps") is not None]
    traffic_note = (
        f"Measured workload traffic was {min(traffic):.3f}–{max(traffic):.3f} Mbit/s total, below the "
        "10 Mbit/s low-bandwidth cap. This run did not establish bandwidth-limited capacity."
        if traffic else "Workload traffic measurements are pending.")
    continuation = ""
    if (batch / "continuation.json").exists():
        continuation = (
            "<p>The runner stopped after the incomplete 20-user LB-HL case. After confirming zero unresolved "
            "submissions, the unstarted 100-user case was completed with fresh calibration and a separate "
            "25-transfer warm-up. The incomplete case was retained and was not retried.</p>")
    timing_example = ""
    sample = next((r for r in rows if r["profile"] == "HB-LL" and r["users"] == 5), None)
    if sample:
        try:
            directory = batch / sample["case"]
            attempt = json.loads((directory / "attempts.jsonl").read_text().splitlines()[0])
            for line in (directory / "commits.jsonl").read_text().splitlines():
                commit = json.loads(line)
                if (commit["attempt_id"] == attempt["attempt_id"] and commit["category"] == "valid"
                        and commit["observation"] == "initial"):
                    timing_example = (
                        "<div class='definition'><p><strong>One recorded transfer:</strong> "
                        f"{html.escape(attempt['user'])} transferred its asset to the owner label "
                        f"{html.escape(attempt['arguments'][1])} in the five-user HB-LL case. "
                        f"Its client timer measured <strong>{commit['elapsed_seconds']:.3f} seconds</strong>, "
                        f"ending when VALID was observed in block {commit['block_number']}.</p></div>")
                    break
        except (OSError, ValueError, IndexError, KeyError):
            pass
    stamp = datetime.fromisoformat(plan["created_at"])
    date = f"{stamp:%B} {stamp.day}, {stamp.year}"
    template = Template(Path(__file__).with_name("report_template.html").read_text(encoding="utf-8"))
    return template.substitute(
        date=date, batch_id=html.escape(plan["batch_id"]), case_count=len(rows),
        network_count=len(cfg["profiles"]), population_count=len(cfg["users"]),
        count=count, rate=f"{rate:g}", seconds=f"{seconds:g}", interval=f"{interval:g}",
        max_in_flight=cfg["max_in_flight"], warmup=cfg["warmup_transactions"],
        warmup_seconds=f"{cfg['warmup_transactions'] / rate:g}",
        network_rows="\n".join(network_rows), population_rows=population_rows,
        results="\n".join(results), passed=passed, incomplete=len(rows) - passed,
        valid=f"{totals['valid']:,}", attempted=f"{totals['attempts']:,}",
        missed=totals["missed"], invalid=totals["invalid"], unresolved=totals["unresolved"],
        matching=f"{totals['matching_states']:,}", throughput_example=throughput_example,
        traffic_note=traffic_note, continuation=continuation, timing_example=timing_example)
