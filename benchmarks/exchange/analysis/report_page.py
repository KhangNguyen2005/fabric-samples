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


def _render_microbench_section(microbench, crypto_comparison):
    if not microbench and not crypto_comparison:
        return ""
    parts = ["<section><h2>6. Cryptographic microbenchmarks &amp; 4-architecture block-space model</h2>"]
    if microbench and microbench.get("algorithms"):
        meta = (
            f"Go {html.escape(str(microbench.get('go_version', '?')))} "
            f"({html.escape(str(microbench.get('goos', '?')))}/{html.escape(str(microbench.get('goarch', '?')))}, "
            f"{microbench.get('message_bytes', 1024)} B message)"
        )
        parts.append(f"<p class='note'>Measured BCCSP software timings and hybrid X.509 certificate sizes (<code>subjectAltPublicKeyInfo</code> OID 2.5.29.72) on {meta}.</p>")
        parts.append(
            "<div class='scroll'><table><thead><tr>"
            "<th scope='col'>Scheme</th><th scope='col'>Family</th><th scope='col'>PQ</th>"
            "<th scope='col'>KeyGen (us)</th><th scope='col'>Sign (us)</th><th scope='col'>Verify (us)</th>"
            "<th scope='col'>PK (B)</th><th scope='col'>Sig (B)</th><th scope='col'>Cert DER (B)</th><th scope='col'>MSP ID (B)</th>"
            "</tr></thead><tbody>"
        )
        for alg in microbench["algorithms"]:
            parts.append(
                f"<tr><th scope='row'>{html.escape(alg['name'])}</th>"
                f"<td>{html.escape(str(alg.get('family', '')))}</td>"
                f"<td>{'Yes' if alg.get('post_quantum') else 'No'}</td>"
                f"<td>{alg['keygen_ns'] / 1000:.2f}</td>"
                f"<td>{alg['sign_ns'] / 1000:.2f}</td>"
                f"<td>{alg['verify_ns'] / 1000:.2f}</td>"
                f"<td>{alg['pk_bytes']:,}</td>"
                f"<td>{alg['sig_bytes']:,}</td>"
                f"<td>{alg.get('cert_der_bytes', 0):,}</td>"
                f"<td>{alg.get('serialized_identity_bytes', 0):,}</td></tr>"
            )
        parts.append("</tbody></table></div>")
    if crypto_comparison and crypto_comparison.get("per_block"):
        cfg = crypto_comparison.get("config", {})
        proof_bytes = cfg.get("proof_bytes", 36864)
        peer_idx = cfg.get("peer_index_bytes", 4)
        parts.append(
            f"<h3>4-architecture block-space &amp; CPU model (2 endorsers, 10 tx/block, proof={proof_bytes:,} B, peer index={peer_idx} B)</h3>"
            "<div class='scroll'><table><thead><tr>"
            "<th scope='col'>Architecture</th><th scope='col'>Scheme</th>"
            "<th scope='col'>Block crypto (B)</th><th scope='col'>Block total (B)</th>"
            "<th scope='col'>Batch-agg crypto (B)</th><th scope='col'>Overhead vs classical</th>"
            "<th scope='col'>Verify CPU (ms)</th><th scope='col'>Total CPU (ms)</th>"
            "</tr></thead><tbody>"
        )
        selected = [
            row for row in crypto_comparison["per_block"]
            if row.get("endorsers") == 2 and row.get("block_tx_count") == 10
            and row.get("pq_scheme") in (cfg.get("classical_baseline", "ECDSA-P256"), "MLDSA44", "MLDSA65", "SLH-DSA-SHA2-128f")
        ]
        if not selected:
            selected = [row for row in crypto_comparison["per_block"] if row.get("endorsers") == 2 and row.get("block_tx_count") == 10][:16]
        for row in selected:
            ratio = row.get("crypto_overhead_vs_baseline")
            ratio_str = f"{ratio:.2f}x" if isinstance(ratio, (int, float)) else "—"
            parts.append(
                f"<tr><th scope='row'>{html.escape(str(row.get('architecture_label', row['architecture'])))}</th>"
                f"<td>{html.escape(row['algorithm'])}</td>"
                f"<td>{row['block_crypto_bytes']:,}</td>"
                f"<td>{row['block_total_bytes']:,}</td>"
                f"<td>{row['block_batch_agg_crypto_bytes']:,}</td>"
                f"<td>{ratio_str}</td>"
                f"<td>{row['block_committer_verify_ms']:.3f}</td>"
                f"<td>{row['block_total_cpu_ms']:.3f}</td></tr>"
            )
        parts.append("</tbody></table></div>")
    parts.append("</section>")
    return "\n".join(parts)


def render_page(batch, plan, rows, microbench=None, crypto_comparison=None):
    cfg = plan["config"]
    count = cfg["transactions_per_case"]
    rate = cfg.get("total_tps") or cfg.get("fixed_throughput_tps") or 5
    seconds = count / rate
    interval = 1000 / rate
    network_rows = []
    profiles_cfg = cfg["profiles"] if isinstance(cfg["profiles"], list) else list(cfg["profiles"].keys())
    for profile in profiles_cfg:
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
    order = {profile: index for index, profile in enumerate(profiles_cfg)}
    results = []
    for row in sorted(rows, key=lambda r: (r.get("app", ""), r.get("crypto_mode", ""), order.get(r["profile"], 99), r["users"])):
        def number(key, divisor=1, precision=0):
            value = row.get(key)
            return f"{value / divisor:.{precision}f}" if value is not None else "—"
        incomplete = row["status"] == "INCOMPLETE"
        css = " class='incomplete'" if incomplete else ""
        status = "Incomplete*" if incomplete else row["status"].title()
        app_tag = html.escape(row.get("app", "asset-transfer"))
        mode_tag = html.escape(row.get("crypto_mode", "baseline-classical"))
        results.append(
            f"<tr{css}><th scope='row'><a href='{html.escape(row['case'])}/summary.json'>{row['profile']}</a>"
            f"<small>{app_tag} · {mode_tag}</small></th>"
            f"<td>{row['users']}</td><td><span class='status'>{html.escape(status)}</span></td>"
            f"<td>{number('valid')} / {count}</td><td>{number('missed')}</td>"
            f"<td>{number('p50_ms', 1000, 3)}</td><td>{number('p95_ms', 1000, 3)}</td>"
            f"<td>{number('window_valid_tps', precision=3)}</td><td>{number('drain_valid')}</td>"
            f"<td>{number('client_gateway_mbps', precision=4)}</td>"
            f"<td>{number('avg_block_creation_latency_s', precision=3)}</td>"
            f"<td>{number('avg_block_bytes')}</td></tr>")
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
        f"Measured workload traffic at {rate:g} TPS was {min(traffic):.3f}–{max(traffic):.3f} Mbit/s total, below the "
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
        network_count=len(profiles_cfg), population_count=len(cfg["users"]),
        count=count, rate=f"{rate:g}", seconds=f"{seconds:g}", interval=f"{interval:g}",
        max_in_flight=cfg["max_in_flight"], warmup=cfg.get("warmup_transactions", 0),
        warmup_seconds=f"{cfg.get('warmup_transactions', 0) / rate:g}",
        network_rows="\n".join(network_rows), population_rows=population_rows,
        results="\n".join(results), passed=passed, incomplete=len(rows) - passed,
        valid=f"{totals['valid']:,}", attempted=f"{totals['attempts']:,}",
        missed=totals["missed"], invalid=totals["invalid"], unresolved=totals["unresolved"],
        matching=f"{totals['matching_states']:,}", throughput_example=throughput_example,
        traffic_note=traffic_note, continuation=continuation, timing_example=timing_example,
        microbench_section=_render_microbench_section(microbench, crypto_comparison))
