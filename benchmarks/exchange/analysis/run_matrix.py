#!/usr/bin/env python3
"""Plan or run user-count experiments on the prepared local Fabric network."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import shutil
import subprocess
import uuid

from compare import compare

BENCHMARK = Path(__file__).resolve().parent.parent
SAMPLES = BENCHMARK.parent.parent
WORKSPACE = SAMPLES.parent.parent
CONTAINER_DIR = "/workspace/repos/fabric-samples/benchmarks/exchange"


def validate(config):
    users = config["users"]
    if not users or len(set(users)) != len(users) or any(type(n) is not int or not 2 <= n <= 1000 for n in users):
        raise ValueError("users must contain unique integers in 2..1000")
    for key, upper in (("transfers_per_user", 1000), ("repeats", 100), ("max_in_flight", 10000)):
        if type(config[key]) is not int or not 1 <= config[key] <= upper:
            raise ValueError(f"{key} must be an integer in 1..{upper}")
    models = config["load_models"]
    if not models or len(set(models)) != len(models) or not set(models) <= {"fixed-total", "fixed-per-user"}:
        raise ValueError("load_models must contain fixed-total and/or fixed-per-user without duplicates")
    for key in ("total_tps", "per_user_tps"):
        value = config[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{key} must be finite and positive")
    if not isinstance(config["endpoint"], str) or not config["endpoint"]:
        raise ValueError("endpoint is required")
    if type(config["seed"]) is not int:
        raise ValueError("seed must be an integer")
    for model in models:
        for n in users:
            rate = config["total_tps"] if model == "fixed-total" else config["per_user_tps"] * n
            if rate > 10000 or n * config["transfers_per_user"] / rate > 86400:
                raise ValueError("effective TPS exceeds 10000 or measurement exceeds 24 hours")


def plan(config, batch_id):
    validate(config)
    runs = []
    for repeat in range(1, config["repeats"] + 1):
        for model in config["load_models"]:
            for users in config["users"]:
                tps = config["total_tps"] if model == "fixed-total" else users * config["per_user_tps"]
                # Keep asset-key lengths constant across user groups within a model.
                run_id = f"{batch_id}-{model}-u{users:04d}-r{repeat:03d}"
                runs.append({"run_id": run_id, "users": users, "repeat": repeat, "load_model": model,
                             "evidence_directory": f"results/{batch_id}/{run_id}",
                             "tps": tps, "transactions": users * config["transfers_per_user"],
                             "measurement_seconds": users * config["transfers_per_user"] / tps})
    random.Random(config["seed"]).shuffle(runs)
    return {"batch_id": batch_id, "config": config, "runs": runs}


def driver_command(config, run):
    return ["docker", "exec", "-w", CONTAINER_DIR, "crypto-dev", "./pilot", "-mode", "scale",
            "-endpoint", config["endpoint"], "-run-id", run["run_id"], "-user-count", str(run["users"]),
            "-transfers-per-user", str(config["transfers_per_user"]), "-tps", str(run["tps"]),
            "-max-in-flight", str(config["max_in_flight"]), "-output", run["evidence_directory"]]


def command(args, output=None):
    if output:
        with output.open("w", encoding="utf-8") as stream:
            subprocess.run(args, cwd=WORKSPACE, stdout=stream, stderr=subprocess.STDOUT, check=True)
    else:
        subprocess.run(args, cwd=WORKSPACE, check=True)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def execute(plan_data):
    import fcntl
    config = plan_data["config"]
    results = BENCHMARK / "results"
    results.mkdir(exist_ok=True)
    # Stop two matrix invocations from interleaving measurements.
    with (results / ".user-comparison.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        batch = results / plan_data["batch_id"]
        batch.mkdir()
        save(batch / "plan.json", plan_data)
        command(["docker", "compose", "-f", str(WORKSPACE / "compose.dev.yaml"), "up", "-d"])
        command(["bash", str(WORKSPACE / "scripts/resume-milestone-a.sh")])
        command(["bash", str(BENCHMARK / "scripts/extend-users.sh"), str(max(config["users"]))], batch / "provisioning.log")
        command(["bash", str(BENCHMARK / "scripts/record-channel.sh"), str(batch / "network")], batch / "network.log")
        command(["docker", "exec", "-w", CONTAINER_DIR, "crypto-dev", "go", "build", "-buildvcs=false", "-o", "pilot", "./cmd/pilot"])
        snapshot = batch / "source"
        snapshot.mkdir()
        for name in ("cmd", "analysis", "scripts", "experiments"):
            shutil.copytree(BENCHMARK / name, snapshot / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("go.mod", "go.sum", "README.md", "USER_COMPARISON.md"):
            shutil.copy2(BENCHMARK / name, snapshot / name)
        save(batch / "source-sha256.json", {str(p.relative_to(snapshot)): hashlib.sha256(p.read_bytes()).hexdigest()
                                          for p in snapshot.rglob("*") if p.is_file()})
        save(batch / "binary-sha256.json", {"pilot": hashlib.sha256((BENCHMARK / "pilot").read_bytes()).hexdigest()})
        command(["docker", "exec", "crypto-dev", "go", "version", "-m", CONTAINER_DIR + "/pilot"], batch / "client-build.txt")
        command(["docker", "inspect", "--format", "{{.Name}} {{.Config.Image}} {{.Image}} limits={{.HostConfig.Memory}}/{{.HostConfig.NanoCpus}}",
                 "crypto-dev", "orderer.example.com", "peer0.org1.example.com", "peer0.org2.example.com"], batch / "containers.txt")
        command(["docker", "info", "--format", "cpus={{.NCPU}} memory={{.MemTotal}} OS={{.OperatingSystem}} kernel={{.KernelVersion}}"], batch / "host.txt")
        for repo in ("fabric-samples", "fabric-project", "fabric-lib-go"):
            path = WORKSPACE / "repos" / repo
            command(["git", "-c", f"safe.directory={path}", "-C", str(path), "rev-parse", "HEAD"], batch / f"{repo}-commit.txt")
        command(["git", "-c", f"safe.directory={SAMPLES}", "-C", str(SAMPLES), "diff", "HEAD", "--", "benchmarks/exchange"], batch / "tracked-source.diff")
        for item in plan_data["runs"]:
            directory = batch / item["run_id"]
            if directory.exists():
                raise FileExistsError(directory)
            directory.mkdir()
            args = driver_command(config, item)
            save(directory / "command.json", args)
            print(f"\n{item['load_model']}: {item['users']} users, {item['tps']} TPS, {item['measurement_seconds']:.1f}s", flush=True)
            with (directory / "pilot.log").open("w", encoding="utf-8") as log:
                process = subprocess.Popen(args, cwd=WORKSPACE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for line in process.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                    log.flush()
                exit_code = process.wait()
            save(directory / "driver-exit.json", {"exit_code": exit_code})
            compare(batch)  # Preserve partial reports even if a later run is interrupted.
        records = compare(batch)
        print("\n" + (batch / "comparison.md").read_text(encoding="utf-8"))
        print("Results:", batch / "comparison.csv")
        return 0 if all(r["status"] == "PASS" for r in records) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BENCHMARK / "experiments/users.json")
    parser.add_argument("--plan", action="store_true", help="print the plan without Docker, provisioning, or transactions")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    batch_id = "users-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    data = plan(config, batch_id)
    if args.plan:
        print(json.dumps(data, indent=2))
        return 0
    return execute(data)


if __name__ == "__main__":
    raise SystemExit(main())
