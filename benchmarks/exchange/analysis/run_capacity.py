#!/usr/bin/env python3
"""Search sustainable committed TPS per client/Gateway profile. Offline unless --run."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import statistics
import sys
import threading
import uuid

from compare import summarize_run, write_csv
from reconcile import percentile, read, rows
from run_live_demo import BENCHMARK, CONTAINER_DIR, WORKSPACE, capture_stats, command, save


class TrialLimit(ValueError):
    """A generator/resource boundary, rather than measured blockchain capacity."""


def validate(config):
    profiles = read(BENCHMARK / "experiments", "demo.json")["profiles"]
    for key in ("seed", "users", "start_tps", "warmup_seconds", "measurement_seconds",
                "initial_in_flight", "setup_concurrency", "confirmation_repeats",
                "refinement_steps"):
        if type(config[key]) is not int or config[key] < (0 if key in ("seed", "refinement_steps") else 1):
            raise ValueError(f"{key} must be a positive integer (seed/refinement_steps may be zero)")
    for key in ("minimum_delivery_fraction", "maximum_missed_fraction",
                "maximum_latency_growth", "maximum_backlog_growth_seconds"):
        if type(config[key]) not in (int, float) or not math.isfinite(config[key]) or config[key] <= 0:
            raise ValueError(f"{key} must be finite and positive")
    if not 2 <= config["users"] <= 1000:
        raise ValueError("users must be 2..1000")
    ceiling = config.get("max_tps")
    if ceiling is not None and (type(ceiling) is not int or ceiling < config["start_tps"]):
        raise ValueError("max_tps must be null (search until a measured limit), or an integer >= start_tps")
    for key in ("max_trial_assets", "maximum_p95_seconds"):
        value = config.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
            raise ValueError(f"{key} must be null or finite and positive")
    if config.get("max_trial_assets") is not None and type(config["max_trial_assets"]) is not int:
        raise ValueError("max_trial_assets must be null or a positive integer")
    concurrency_budget = config.get("max_in_flight")
    if concurrency_budget is not None and (type(concurrency_budget) is not int or concurrency_budget < config["initial_in_flight"]):
        raise ValueError("max_in_flight must be null or an integer >= initial_in_flight")
    if config["setup_concurrency"] > 10000 or config["confirmation_repeats"] < 3:
        raise ValueError("setup_concurrency must be <= 10000; confirmation_repeats must be >= 3")
    if config["measurement_seconds"] < 60 or config["measurement_seconds"] % 4:
        raise ValueError("measurement_seconds must be >= 60 and divisible by 4")
    if config["minimum_delivery_fraction"] > 1 or config["maximum_missed_fraction"] >= 1:
        raise ValueError("delivery must be <= 1 and missed fraction < 1")
    if config["maximum_latency_growth"] < 1:
        raise ValueError("maximum_latency_growth must be >= 1")
    if not config["profiles"] or len(set(config["profiles"])) != len(config["profiles"]) or any(p not in profiles for p in config["profiles"]):
        raise ValueError("profiles must be a unique nonempty subset of demo.json profiles")
    trial_size(config, config["start_tps"])


def trial_size(config, rate):
    # Round up to equal per-identity counts; retain the requested measurement duration.
    seconds = config["warmup_seconds"] + config["measurement_seconds"]
    per_user = (rate * seconds + config["users"] - 1) // config["users"]
    if rate > 1_000_000_000:
        raise TrialLimit("offered rate exceeds the Go scheduler's one-nanosecond clock resolution")
    if per_user > sys.maxsize // config["users"]:
        raise TrialLimit("trial count exceeds the driver's integer representation")
    budget = config.get("max_trial_assets")
    if budget is not None and per_user * config["users"] > budget:
        raise TrialLimit("trial exceeds the configured max_trial_assets resource budget")
    if per_user * config["users"] / rate > 86400:
        raise ValueError("trial exceeds driver's 24-hour window")
    return per_user


def assess(directory, config, rate, exit_code):
    """Derive capacity decisions from reconciled evidence, excluding warm-up/drain."""
    summary = summarize_run(directory)
    if summary["integrity_errors"] or not summary["setup_verified"]:
        raise RuntimeError(f"Evidence/setup failed: {directory}: {summary['integrity_errors']}")
    if summary["outcomes"]["unresolved"] or summary["state_query_errors"] or summary["matching_states"] != summary["scheduled_slots"]:
        raise RuntimeError(f"Unresolved commit or unverified state; stopping new writes: {directory}")
    if exit_code and summary["run_passed"]:
        raise RuntimeError(f"Driver failed despite complete evidence: {directory}")
    attempts, commits, missed = (rows(directory, name) for name in ("attempts.jsonl", "commits.jsonl", "missed.jsonl"))
    initial = {c["attempt_id"]: c for c in commits if c["observation"] == "initial"}
    start = config["warmup_seconds"]
    end = start + config["measurement_seconds"]
    width = config["measurement_seconds"] / 4
    bins = []
    for index in range(4):
        left, right = start + index * width, start + (index + 1) * width
        valid = [c for c in initial.values() if c["category"] == "valid" and left <= c["observed_seconds"] < right]
        pending = sum(a["started_seconds"] < right and
                      (a["attempt_id"] not in initial or initial[a["attempt_id"]]["observed_seconds"] >= right)
                      for a in attempts)
        bins.append({"start_seconds": left, "end_seconds": right, "valid": len(valid),
                     "valid_tps": len(valid) / width, "pending": pending,
                     "p95_seconds": percentile([c["elapsed_seconds"] for c in valid], .95)})
    measured_valid = [c for c in initial.values() if c["category"] == "valid" and start <= c["observed_seconds"] < end]
    p95 = percentile([c["elapsed_seconds"] for c in measured_valid], .95)
    throughput = len(measured_valid) / config["measurement_seconds"]
    reasons = Counter(m["reason"] for m in missed)
    missed_fraction = len(missed) / summary["scheduled_slots"]
    latency_stable = (bins[0]["p95_seconds"] is not None and bins[-1]["p95_seconds"] is not None and
                      bins[-1]["p95_seconds"] <= bins[0]["p95_seconds"] * config["maximum_latency_growth"] + .1)
    backlog_growth = bins[-1]["pending"] - bins[0]["pending"]
    sustainable = (not any(summary["outcomes"][key] for key in ("invalid", "not_submitted", "unresolved")) and
                   missed_fraction <= config["maximum_missed_fraction"] and
                   throughput >= rate * config["minimum_delivery_fraction"] and
                   p95 is not None and (config.get("maximum_p95_seconds") is None or p95 <= config["maximum_p95_seconds"]) and latency_stable and
                   backlog_growth <= max(5, rate * config["maximum_backlog_growth_seconds"]))
    # Missing scheduler deadlines is a generator limitation, never proof of Fabric saturation.
    generator_limited = reasons["slot_expired"] / summary["scheduled_slots"] > config["maximum_missed_fraction"]
    status = "GENERATOR_LIMIT" if generator_limited else "SUSTAINABLE" if sustainable else "NOT_SUSTAINABLE"
    result = {"run_id": directory.name, "target_tps": rate, "status": status,
              "valid_tps": throughput, "p95_seconds": p95, "missed": len(missed),
              "missed_reasons": dict(reasons), "backlog_growth": backlog_growth,
              "latency_stable": latency_stable, "outcomes": summary["outcomes"], "bins": bins,
              "client_gateway_mbps_including_warmup": summary["bandwidth"]["measurement_total_mbps"]}
    save(directory / "capacity.json", result)
    return result


def search(config, trial):
    """Double offered load, bisect the boundary, then confirm with fresh repetitions."""
    history, accepted = [], {}
    concurrency = config["initial_in_flight"]

    def probe(rate, phase):
        nonlocal concurrency
        while True:
            try:
                result = trial(rate, concurrency, phase)
            except TrialLimit as error:
                result = {"run_id": None, "target_tps": rate, "status": "RESOURCE_LIMIT",
                          "valid_tps": None, "missed_reasons": {}, "limit_reason": str(error)}
            history.append(result)
            # Grow to the trial's total request count, unless the user set a budget.
            trial_requests = trial_size(config, rate) * config["users"] if result["status"] != "RESOURCE_LIMIT" else concurrency
            concurrency_budget = config.get("max_in_flight") or trial_requests
            if (result["status"] == "NOT_SUSTAINABLE" and
                    result["missed_reasons"].get("in_flight_limit", 0) and concurrency < concurrency_budget):
                concurrency = min(concurrency_budget, concurrency * 2)
                continue
            if result["status"] == "NOT_SUSTAINABLE" and result["missed_reasons"].get("in_flight_limit", 0):
                result["status"] = "CONCURRENCY_LIMIT"
                result["limit_reason"] = "client queue budget reached; this does not establish Fabric capacity"
            if result["status"] == "SUSTAINABLE":
                accepted[rate] = result
            return result

    ceiling = config.get("max_tps")
    rate, low, high, stop = config["start_tps"], None, None, "MAX_RATE_REACHED"
    while True:
        result = probe(rate, "ramp")
        if result["status"] != "SUSTAINABLE":
            high, stop = rate, result["status"]
            break
        low = rate
        if ceiling is not None and rate == ceiling:
            break
        rate = rate * 2 if ceiling is None else min(ceiling, rate * 2)
    if low is not None and high is not None:
        for _ in range(config["refinement_steps"]):
            if high - low <= 1:
                break
            middle = (low + high) // 2
            result = probe(middle, "refine")
            if result["status"] == "SUSTAINABLE":
                low = middle
            else:
                high, stop = middle, result["status"]
    confirmed = []
    for candidate in sorted(accepted, reverse=True):
        confirmations = [probe(candidate, "confirm") for _ in range(config["confirmation_repeats"])]
        if all(r["status"] == "SUSTAINABLE" for r in confirmations):
            confirmed = confirmations
            break
    result = {"status": "CONFIRMED" if confirmed else "NO_CONFIRMED_RATE",
              "search_stop": stop, "first_failing_or_limited_tps": high,
              "confirmed_offered_tps": confirmed[0]["target_tps"] if confirmed else None,
              "median_valid_tps": statistics.median(r["valid_tps"] for r in confirmed) if confirmed else None,
              "min_valid_tps": min(r["valid_tps"] for r in confirmed) if confirmed else None,
              "max_valid_tps": max(r["valid_tps"] for r in confirmed) if confirmed else None,
              "confirmation_runs": [r["run_id"] for r in confirmed], "trials": history}
    return result


def write_report(batch, results, config=None):
    config = config or read(BENCHMARK / "experiments", "capacity.json")
    profiles = read(BENCHMARK / "experiments", "demo.json")["profiles"]
    save(batch / "capacity-report.json", results)
    records = [{"profile": profile, "mbit": profiles[profile]["mbit"], "one_way_delay_ms": profiles[profile]["delay_ms"],
                **{key: value for key, value in result.items() if key not in ("trials", "confirmation_runs")}}
               for profile, result in results.items()]
    fields = ["profile", "mbit", "one_way_delay_ms", "status", "search_stop", "first_failing_or_limited_tps", "confirmed_offered_tps",
              "median_valid_tps", "min_valid_tps", "max_valid_tps"]
    write_csv(batch / "capacity-report.csv", records, fields)
    lines = ["# Asset-transfer capacity search", "",
             f"Each profile fixes client/Gateway bandwidth and one-way delay. Every trial uses {config['users']} signing identities.",
             "Independent assets are created and checked before timing. Offered TPS doubles until a limit, then the boundary is refined.",
             f"Each trial runs {config['warmup_seconds']} seconds of warm-up and {config['measurement_seconds']} seconds of measurement; setup, final reads, and drain are excluded from capacity TPS.",
             f"Acceptance: at least {100 * config['minimum_delivery_fraction']:g}% of offered TPS committed during measurement, at most {100 * config['maximum_missed_fraction']:g}% missed slots, and no failed/unresolved transactions. Absolute p95 limit: {config.get('maximum_p95_seconds')} (None means disabled).",
             f"The last quarter's p95 must be <= {config['maximum_latency_growth']:g} times the first quarter's p95 + 0.1 seconds; pending work may grow by at most max(5, offered TPS * {config['maximum_backlog_growth_seconds']:g}). A candidate must pass {config['confirmation_repeats']} fresh confirmations.",
             "TPS counts original client observations of VALID commit status; final states are checked separately. These are not ledger timestamps.",
             "Read plan.json for the actual settings and each trial's capacity.json for four measurement bins and missed-slot causes.", "",
             "| Profile | Mbit/s | One-way ms | Confirmed offered TPS | Median valid TPS | Valid TPS range | Search stopped at |",
             "| --- | ---: | ---: | ---: | ---: | --- | --- |"]
    for row in records:
        median = f"{row['median_valid_tps']:.2f}" if row["median_valid_tps"] is not None else "unconfirmed"
        span = f"{row['min_valid_tps']:.2f}–{row['max_valid_tps']:.2f}" if row["min_valid_tps"] is not None else "—"
        lines.append(f"| {row['profile']} | {row['mbit']} | {row['one_way_delay_ms']} | {row['confirmed_offered_tps']} | {median} | {span} | {row['search_stop']} |")
    lines += ["", "There is no default TPS ceiling. MAX_RATE_REACHED is a lower bound when an optional max_tps is configured. GENERATOR_LIMIT is a client scheduling limit, not Fabric's maximum.",
              "RESOURCE_LIMIT means a configured asset budget or generator representation limit prevented another trial; capacity remains unmeasured above the confirmed rate.",
              "CONCURRENCY_LIMIT means the configured client queue budget filled; increase max_in_flight to search further. This does not establish Fabric's maximum.",
              "NOT_SUSTAINABLE brackets a limit under these thresholds and concurrency budget; it does not identify the bottleneck by itself.",
              "Only client/Gateway links are shaped. CPU, disk, shared gRPC connection, and peer/orderer links can limit throughput first.",
              "Existing ledger history is retained. Run order and source hashes are saved; accumulated state can affect comparisons."]
    (batch / "capacity-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(args, config):
    batch_id = "capacity-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    batch = BENCHMARK / "results" / batch_id
    batch.mkdir(parents=True)
    profile_order = list(config["profiles"])
    random.Random(config["seed"]).shuffle(profile_order)
    profiles = read(BENCHMARK / "experiments", "demo.json")["profiles"]
    save(batch / "plan.json", {"config": config, "profiles": profiles, "order": profile_order,
                               "client": args.client, "image": args.image,
                               "traffic_scope": "client to Org1 Gateway; peer/orderer links excluded"})
    source = batch / "source"
    source.mkdir()
    for name in ("analysis", "cmd", "scripts", "experiments"):
        shutil.copytree(BENCHMARK / name, source / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("go.mod", "go.sum"):
        shutil.copy2(BENCHMARK / name, source / name)
    save(batch / "source-sha256.json", {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
                                       for p in source.rglob("*") if p.is_file()})
    command(["docker", "inspect", args.client, "peer0.org1.example.com", "peer0.org2.example.com", "orderer.example.com"], batch / "containers.json")
    binary = f"results/{batch_id}/pilot"
    command(["docker", "exec", "-w", CONTAINER_DIR, args.client, "go", "build", "-o", binary, "./cmd/pilot"], batch / "build.log")
    save(batch / "binary-sha256.json", {"pilot": hashlib.sha256((batch / "pilot").read_bytes()).hexdigest()})
    # Fail before shaping if the selected client binary/mount is not the checkout being tested.
    command(["docker", "exec", "-w", CONTAINER_DIR, args.client, "./" + binary, "-h"], batch / "driver-help.txt")
    prefix = ["wsl", "-d", "Ubuntu", "--", "bash"] if os.name == "nt" else ["bash"]
    command(prefix + [str((BENCHMARK / "scripts/record-channel.sh").relative_to(WORKSPACE)).replace("\\", "/"),
                      str((batch / "network").relative_to(WORKSPACE)).replace("\\", "/")], batch / "network.log")
    results, sequence = {}, 0

    def shape(profile, log):
        command([sys.executable, str(BENCHMARK / "analysis/network_profile.py"), profile,
                 "--image", args.image, "--client", args.client, "--apply"], log)

    def qdisc(directory):
        for container in (args.client, "peer0.org1.example.com"):
            base = ["docker", "run", "--rm", "--network", f"container:{container}", "--cap-add=NET_ADMIN",
                    "--entrypoint", "tc", args.image]
            for kind in ("qdisc", "filter"):
                command(base + ["-s", "-j", kind, "show", "dev", "eth0"], directory / f"{container}-{kind}.json")

    def trial(profile, rate, concurrency, phase):
        nonlocal sequence
        sequence += 1
        run_id = f"{batch_id}-{profile}-t{rate}-c{concurrency}-{sequence:03d}"
        per_user = trial_size(config, rate)
        directory = batch / run_id
        directory.mkdir()
        cmd = ["docker", "exec", "-w", CONTAINER_DIR, args.client, "./" + binary,
               "-mode", "scale", "-endpoint", "peer0.org1.example.com:7051", "-run-id", run_id,
               "-user-count", str(config["users"]), "-transfers-per-user", str(per_user), "-tps", str(rate),
               "-max-in-flight", str(concurrency), "-setup-concurrency", str(config["setup_concurrency"]),
               "-buffered-evidence", "-network-profile", profile, "-output", f"results/{batch_id}/{run_id}"]
        save(directory / "command.json", {"phase": phase, "command": cmd})
        stop = threading.Event()
        monitor = threading.Thread(target=capture_stats, args=(args.client, directory / "docker-stats.jsonl", stop), daemon=True)
        monitor.start()
        print(f"{profile}: {phase}, {rate} offered TPS, {concurrency} in flight; setup {per_user * config['users']} assets", flush=True)
        try:
            completed = command(cmd, directory / "pilot.log", check=False)
        finally:
            stop.set()
            monitor.join(timeout=10)
        save(directory / "driver-exit.json", {"exit_code": completed.returncode})
        qdisc(directory)
        result = assess(directory, config, rate, completed.returncode)
        result.update(phase=phase, max_in_flight=concurrency)
        save(directory / "capacity.json", result)
        print(f"  {result['status']}: {result['valid_tps']:.2f} valid TPS; p95={result['p95_seconds']}; missed={result['missed']}", flush=True)
        return result

    print("REPORT_DIRECTORY=" + str(batch), flush=True)
    try:
        shape("clear", batch / "initial-clear.log")
        for profile in profile_order:
            calibration = batch / ("calibration-" + profile)
            calibration.mkdir()
            shape(profile, calibration / "apply.log")
            for reverse in (False, True):
                command(["docker", "exec", args.client, "iperf3", "-c", "peer0.org1.example.com", "-t", "5", "-O", "1", "-J"] + (["-R"] if reverse else []),
                        calibration / ("reverse.json" if reverse else "forward.json"))
            # Calibration finishes before any application writes.
            results[profile] = search(config, lambda rate, concurrency, phase: trial(profile, rate, concurrency, phase))
            write_report(batch, results, config)
            shape("clear", calibration / "clear.log")
    finally:
        try:
            shape("clear", batch / "final-clear.log")
            save(batch / "cleanup.json", {"shaping_removed": True})
        except Exception as error:
            save(batch / "cleanup.json", {"shaping_removed": False, "error": str(error)})
            raise
        finally:
            write_report(batch, results, config)
    print("REPORT=" + str(batch / "capacity-report.md"), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BENCHMARK / "experiments/capacity.json")
    parser.add_argument("--client", default="fabric-benchmark-client")
    parser.add_argument("--image", help="immutable tc/iperf3 image ID; defaults to the archived demo image")
    parser.add_argument("--run", action="store_true", help="submit the capacity workload to the prepared network")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    validate(config)
    if not args.run:
        print(json.dumps({"mode": "OFFLINE_PLAN", "config": config,
                          "largest_trial_assets": trial_size(config, config["max_tps"]) * config["users"] if config.get("max_tps") is not None else None,
                          "search": "double offered TPS until a measured or generator/resource limit; no default TPS ceiling",
                          "note": "Run with --run after starting the prepared network/client; runtime depends on the discovered limit and setup."}, indent=2))
        return
    if not args.image:
        args.image = read(BENCHMARK / "reports/2026-11-07", "live-plan.json")["tool_image"]
    run(args, config)


if __name__ == "__main__":
    main()
