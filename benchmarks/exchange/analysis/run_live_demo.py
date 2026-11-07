#!/usr/bin/env python3
"""Run the exploratory Go/Fabric network-and-user matrix on prepared containers."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import threading
import time
import uuid

from live_report import report

BENCHMARK = Path(__file__).resolve().parent.parent
WORKSPACE = BENCHMARK.parents[3]
CONTAINER_DIR = "/workspace/repos/fabric-samples/benchmarks/exchange"


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def command(args, output, check=True):
    with output.open("w", encoding="utf-8") as stream:
        return subprocess.run(args, cwd=WORKSPACE, stdout=stream, stderr=subprocess.STDOUT, check=check)


def capture_stats(client, destination, stop):
    with destination.open("w", encoding="utf-8") as stream:
        while not stop.is_set():
            start = datetime.now(timezone.utc).isoformat()
            result = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}", client,
                                     "peer0.org1.example.com", "peer0.org2.example.com", "orderer.example.com"],
                                    capture_output=True, text=True)
            for line in result.stdout.splitlines():
                try:
                    stream.write(json.dumps({"observed_at": start, "stats": json.loads(line)}) + "\n")
                except ValueError:
                    pass
            stream.flush()
            stop.wait(1)


def run(args):
    config = json.loads((BENCHMARK / "experiments/demo-live.json").read_text())
    if config["repeats"] != 1:
        raise ValueError("This exploratory runner supports one repetition; use the full plan for repeated experiments")
    profiles = json.loads((BENCHMARK / "experiments/demo.json").read_text())["profiles"]
    batch_id = "live-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    batch = BENCHMARK / "results" / batch_id
    batch.mkdir()
    rng = random.Random(config["seed"])
    profile_order = list(config["profiles"])
    rng.shuffle(profile_order)
    runs = []
    for profile in profile_order:
        users = list(config["users"])
        rng.shuffle(users)
        runs.extend({"run_id": f"{batch_id}-{profile}-u{n:04d}", "users": n, "profile": profile} for n in users)
    plan = {"batch_id": batch_id, "config": config, "profiles": profiles, "profile_order": profile_order, "runs": runs,
            "tool_image": args.image, "client": args.client, "created_at": datetime.now(timezone.utc).isoformat()}
    save(batch / "live-plan.json", plan)
    snapshot = batch / "source"
    snapshot.mkdir()
    for name in ("analysis", "cmd", "scripts", "experiments", "workloads"):
        shutil.copytree(BENCHMARK / name, snapshot / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("go.mod", "go.sum", "DEMO_DAY.md"):
        shutil.copy2(BENCHMARK / name, snapshot / name)
    save(batch / "source-sha256.json", {str(p.relative_to(snapshot)): hashlib.sha256(p.read_bytes()).hexdigest()
                                      for p in snapshot.rglob("*") if p.is_file()})
    save(batch / "binary-sha256.json", {"pilot": hashlib.sha256((BENCHMARK / "pilot").read_bytes()).hexdigest()})
    command(["docker", "exec", args.client, "go", "version", "-m", CONTAINER_DIR + "/pilot"], batch / "client-build.txt")
    command(["docker", "inspect", "--format", "{{.Name}} {{.Config.Image}} {{.Image}} limits={{.HostConfig.Memory}}/{{.HostConfig.NanoCpus}}",
             args.client, "peer0.org1.example.com", "peer0.org2.example.com", "orderer.example.com"], batch / "containers.txt")
    command(["docker", "info", "--format", "cpus={{.NCPU}} memory={{.MemTotal}} OS={{.OperatingSystem}} kernel={{.KernelVersion}}"], batch / "host.txt")
    command(["docker", "exec", args.client, "dpkg-query", "-W", "iproute2", "iperf3"], batch / "tools.txt")
    for repo in ("fabric-samples", "fabric-project", "fabric-lib-go"):
        path = WORKSPACE / "repos" / repo
        command(["git", "-c", f"safe.directory={path}", "-C", str(path), "rev-parse", "HEAD"], batch / f"{repo}-commit.txt")
    record_script = BENCHMARK / "scripts/record-channel.sh"
    prefix = ["wsl", "-d", "Ubuntu", "--", "bash"] if os.name == "nt" else ["bash"]
    command(prefix + [str(record_script.relative_to(WORKSPACE)).replace("\\", "/"),
                      str((batch / "network").relative_to(WORKSPACE)).replace("\\", "/")], batch / "network.log")
    tc = ["docker", "run", "--rm", "--network", "container:peer0.org1.example.com", "--cap-add=NET_ADMIN", "--entrypoint", "tc", args.image]

    def shape(profile, output):
        return command([sys.executable, str(BENCHMARK / "analysis/network_profile.py"), profile,
                        "--image", args.image, "--client", args.client, "--apply"], output)

    def qdisc(directory, label):
        for container in (args.client, "peer0.org1.example.com"):
            base = ["docker", "run", "--rm", "--network", f"container:{container}", "--cap-add=NET_ADMIN", "--entrypoint", "tc", args.image]
            for kind in ("qdisc", "filter"):
                command(base + ["-s", "-j", kind, "show", "dev", "eth0"], directory / f"{label}-{container}-{kind}.json")

    def pilot(directory, run_id, users, per_user, profile, tps):
        directory.mkdir()
        relative = str(directory.relative_to(BENCHMARK)).replace("\\", "/")
        cmd = ["docker", "exec", "-w", CONTAINER_DIR, args.client, "./pilot", "-mode", "scale",
               "-endpoint", "peer0.org1.example.com:7051", "-run-id", run_id,
               "-user-count", str(users), "-transfers-per-user", str(per_user), "-tps", str(tps),
               "-max-in-flight", str(config["max_in_flight"]), "-network-profile", profile, "-output", relative]
        save(directory / "command.json", cmd)
        stop = threading.Event()
        monitor = threading.Thread(target=capture_stats, args=(args.client, directory / "docker-stats.jsonl", stop), daemon=True)
        monitor.start()
        try:
            result = command(cmd, directory / "pilot.log", check=False)
        finally:
            stop.set()
            monitor.join(timeout=10)
        save(directory / "driver-exit.json", {"exit_code": result.returncode})
        from compare import summarize_run
        summary = summarize_run(directory)
        print(f"{profile} users={users}: valid={summary['outcomes']['valid']}/{summary['attempts']}, p95={summary['latency_seconds']['p95']}, PASS={summary['run_passed']}", flush=True)
        if result.returncode or not summary["run_passed"]:
            raise RuntimeError("A live case failed reconciliation; stopping new writes")

    print("REPORT_DIRECTORY=" + str(batch), flush=True)
    report(batch)
    try:
        shape("clear", batch / "initial-clear.log")
        baseline = batch / "calibration/unshaped"
        baseline.mkdir(parents=True)
        for reverse in (False, True):
            command(["docker", "exec", args.client, "iperf3", "-c", "peer0.org1.example.com", "-t", "5", "-O", "1", "-J"] + (["-R"] if reverse else []),
                    baseline / ("reverse.json" if reverse else "forward.json"))
        for profile in profile_order:
            print("Calibrating " + profile, flush=True)
            directory = batch / "calibration" / profile
            directory.mkdir(parents=True)
            shape(profile, directory / "apply.log")
            qdisc(directory, "before-calibration")
            for reverse in (False, True):
                result = command(["docker", "exec", args.client, "iperf3", "-c", "peer0.org1.example.com", "-t", "5", "-O", "1", "-J"] + (["-R"] if reverse else []),
                                 directory / ("reverse.json" if reverse else "forward.json"))
            qdisc(directory, "after-calibration")
            # Quiet TCP echo probe on the separately filtered calibration port is not required:
            # iperf JSON retains TCP_INFO RTT; qdisc counters prove selected-path traffic.
            warmup_id = f"{batch_id}-{profile}-warmup"
            pilot(batch / warmup_id, warmup_id, 5, config["warmup_transactions"] // 5, profile, config["total_tps"])
            for item in (r for r in runs if r["profile"] == profile):
                destination = batch / item["run_id"]
                if config["transactions_per_case"] % item["users"]:
                    raise ValueError("Each case must exercise equal per-user attempts")
                pilot(destination, item["run_id"], item["users"], config["transactions_per_case"] // item["users"], profile, config["total_tps"])
                qdisc(destination, "after-workload")
                report(batch)
            shape("clear", directory / "clear.log")
    finally:
        try:
            shape("clear", batch / "final-clear.log")
            save(batch / "cleanup.json", {"shaping_removed": True, "at": datetime.now(timezone.utc).isoformat()})
        except Exception as error:
            save(batch / "cleanup.json", {"shaping_removed": False, "error": str(error)})
        report(batch)
    print("REPORT=" + str(batch / "report.html"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--client", default="fabric-benchmark-client")
    args = parser.parse_args()
    run(args)
