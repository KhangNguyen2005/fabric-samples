#!/usr/bin/env python3
"""Generate Caliper asset-transfer cases offline; never deploy or submit work."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import re
import uuid

BENCHMARK = Path(__file__).resolve().parent.parent


def cases(config, suite):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", suite):
        raise ValueError("suite must be 1..64 alphanumeric/hyphen characters")
    workers = config["workers"]
    if type(workers) is not int or workers < 1:
        raise ValueError("workers must be positive")
    if not config["users"] or len(set(config["users"])) != len(config["users"]):
        raise ValueError("users must be unique and nonempty")
    if any(type(n) is not int or not 2 <= n <= 1000 or n % workers for n in config["users"]):
        raise ValueError("users must be in 2..1000 and divisible by workers for equal identity load")
    for key in ("repeats", "warmup_seconds", "measurement_seconds"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    rates = [config["total_tps"], config["per_user_tps"], *config["capacity_tps"]]
    if any(type(v) not in (int, float) or not math.isfinite(v) or not 0 < v <= 10000 for v in rates):
        raise ValueError("rates must be finite in (0,10000]")
    if not config["profiles"]:
        raise ValueError("at least one network profile is required")
    for name, profile in config["profiles"].items():
        if not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise ValueError("invalid profile name")
        if any(type(profile[k]) not in (int, float) or not math.isfinite(profile[k]) or profile[k] <= 0
               for k in ("mbit", "delay_ms")):
            raise ValueError("profile bandwidth and delay must be finite and positive")
    runs = []
    for repeat in range(1, config["repeats"] + 1):
        for profile, network in config["profiles"].items():
            loads = [(model, n, config["total_tps"] if model == "fixed-total" else n * config["per_user_tps"])
                     for model in ("fixed-total", "fixed-per-user") for n in config["users"]]
            # Capacity sweep holds identity population constant at its largest value.
            loads += [("capacity", max(config["users"]), rate) for rate in config["capacity_tps"]]
            for model, users, rate in loads:
                counts = []
                for seconds in (config["warmup_seconds"], config["measurement_seconds"]):
                    count = rate * seconds
                    if not math.isfinite(count) or int(count) != count:
                        raise ValueError("rate * duration must be integral")
                    count = int(count)
                    if count % workers or count < users:
                        raise ValueError("round count must divide across workers and exercise every identity")
                    counts.append(count)
                case = f"{profile}-{model}-u{users:04d}-t{rate:g}-r{repeat:02d}"
                namespace = hashlib.sha256(f"{suite}-{case}".encode()).hexdigest()[:24]
                rounds = []
                for phase, count in zip(("warmup", "measure"), counts):
                    rounds.append({"label": phase, "txNumber": count,
                                   "rateControl": {"type": "fixed-rate", "opts": {"tps": rate}},
                                   "workload": {"module": "workloads/asset-transfer.js", "arguments": {
                                       "namespace": namespace + "-" + phase, "users": users,
                                       "assetsPerWorker": count // workers, "contractId": "basic",
                                       "channel": "mychannel", "mspId": "Org1MSP",
                                       "evidenceDir": f"results/{suite}/{case}/{phase}"}}})
                runs.append({"case": case, "application": "asset-transfer", "users": users,
                             "workers": workers, "load_model": model, "target_tps": rate,
                             "profile": profile, "network": network, "repeat": repeat,
                             "nominal_measurement_seconds": config["measurement_seconds"],
                             "benchmark": {"test": {"name": case, "description": "Classical independent asset transfers",
                                                        "workers": {"number": workers}, "rounds": rounds}}})
    random.Random(config["seed"]).shuffle(runs)
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BENCHMARK / "experiments/demo.json")
    parser.add_argument("--suite", default="demo-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8])
    parser.add_argument("--write", type=Path, help="new output directory; omit for a compact plan")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    runs = cases(config, args.suite)
    if args.write:
        args.write.mkdir(parents=True, exist_ok=False)
        (args.write / "plan.json").write_text(json.dumps({"suite": args.suite, "config": config, "runs": runs}, indent=2) + "\n", encoding="utf-8")
        for run in runs:
            (args.write / (run["case"] + ".json")).write_text(json.dumps(run["benchmark"], indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"suite": args.suite, "cases": len(runs),
                      "nominal_warmup_and_measurement_hours": len(runs) * (config["warmup_seconds"] + config["measurement_seconds"]) / 3600,
                      "setup_and_drain_excluded": True,
                      "caliper_workloads": ["asset-transfer"],
                      "correctness_executors_requiring_adapter": ["auction"],
                      "application_specs_only": ["payment", "fair-exchange"],
                      "first_case": runs[0]}, indent=2))


if __name__ == "__main__":
    main()
