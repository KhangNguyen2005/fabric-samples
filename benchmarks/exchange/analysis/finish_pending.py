#!/usr/bin/env python3
"""Finish unstarted cases after an inspected stop; never rerun existing cohorts."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import threading

from compare import summarize_run
from live_report import report
from run_live_demo import BENCHMARK, CONTAINER_DIR, capture_stats, command, save


def finish(batch, image, client):
    data = json.loads((batch / "live-plan.json").read_text())
    existing = report(batch)
    if any(r.get("unresolved", 0) for r in existing):
        raise RuntimeError("Reconcile unresolved submissions before continuing")
    pending = [r for r in existing if r["status"] == "PENDING"]
    save(batch / "continuation.json", {"at": datetime.now(timezone.utc).isoformat(),
         "reason": "Inspected previous stop: missed scheduling slots, zero unresolved/invalid commits. Preserve original incomplete case and finish only unstarted cohorts.",
         "pending": [r["case"] for r in pending]})
    cfg = data["config"]
    def shape(profile, output):
        command([sys.executable, str(BENCHMARK / "analysis/network_profile.py"), profile,
                 "--client", client, "--image", image, "--apply"], output)
    def pilot(directory, run_id, users, per_user, profile):
        directory.mkdir()
        cmd = ["docker", "exec", "-w", CONTAINER_DIR, client, "./pilot", "-mode", "scale",
               "-endpoint", "peer0.org1.example.com:7051", "-run-id", run_id,
               "-user-count", str(users), "-transfers-per-user", str(per_user), "-tps", str(cfg["total_tps"]),
               "-max-in-flight", str(cfg["max_in_flight"]), "-network-profile", profile,
               "-output", str(directory.relative_to(BENCHMARK))]
        save(directory / "command.json", cmd)
        stop = threading.Event()
        monitor = threading.Thread(target=capture_stats, args=(client, directory / "docker-stats.jsonl", stop), daemon=True)
        monitor.start()
        try:
            result = command(cmd, directory / "pilot.log", check=False)
        finally:
            stop.set()
            monitor.join(timeout=10)
        save(directory / "driver-exit.json", {"exit_code": result.returncode})
        summary = summarize_run(directory)
        print(f"{run_id}: valid={summary['outcomes']['valid']}, missed={summary['missed_slots']}, PASS={summary['run_passed']}", flush=True)
        if summary["outcomes"]["unresolved"]:
            raise RuntimeError("Unresolved submission; stop new writes")
        return summary
    try:
        for profile in dict.fromkeys(r["profile"] for r in pending):
            directory = batch / "calibration" / (profile + "-continuation")
            directory.mkdir()
            shape(profile, directory / "apply.log")
            for reverse in (False, True):
                command(["docker", "exec", client, "iperf3", "-c", "peer0.org1.example.com", "-t", "5", "-O", "1", "-J"] + (["-R"] if reverse else []),
                         directory / ("reverse.json" if reverse else "forward.json"))
            warmup = f"{data['batch_id']}-{profile}-continuation-warmup"
            warm = pilot(batch / warmup, warmup, 5, cfg["warmup_transactions"] // 5, profile)
            if not warm["run_passed"]:
                raise RuntimeError("Continuation warm-up failed")
            for item in (r for r in pending if r["profile"] == profile):
                pilot(batch / item["case"], item["case"], item["users"], cfg["transactions_per_case"] // item["users"], profile)
                for container in (client, "peer0.org1.example.com"):
                    for kind in ("qdisc", "filter"):
                        command(["docker", "run", "--rm", "--network", f"container:{container}", "--cap-add=NET_ADMIN", "--entrypoint", "tc", image,
                                 "-s", "-j", kind, "show", "dev", "eth0"], batch / item["case"] / f"after-workload-{container}-{kind}.json")
                report(batch)
            shape("clear", directory / "clear.log")
    finally:
        try:
            shape("clear", batch / "continuation-final-clear.log")
            save(batch / "cleanup.json", {"shaping_removed": True, "at": datetime.now(timezone.utc).isoformat()})
        except Exception as error:
            save(batch / "cleanup.json", {"shaping_removed": False, "error": str(error)})
        report(batch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--client", default="fabric-benchmark-client")
    args = parser.parse_args()
    finish(args.batch.resolve(), args.image, args.client)
