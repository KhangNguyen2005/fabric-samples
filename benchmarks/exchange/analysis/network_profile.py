#!/usr/bin/env python3
"""Apply filtered egress shaping inside two Docker network namespaces only.

Defaults to printing commands. Requires a digest-pinned image containing tc.
No host network containers, host interfaces, or pre-existing root qdiscs are changed.
"""
import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess

ROOT = "7a00:"
BENCHMARK = Path(__file__).resolve().parent.parent


def commands(client, gateway, interface, image, profile):
    result = []
    for container, direction in ((client, "dport"), (gateway, "sport")):
        base = ["docker", "run", "--rm", "--network", f"container:{container}",
                "--cap-add=NET_ADMIN", "--entrypoint", "tc", image]
        result.append(base + ["qdisc", "add", "dev", interface, "root", "handle", ROOT, "prio", "bands", "3",
                              "priomap", *(["0"] * 16)])
        result.append(base + ["qdisc", "add", "dev", interface, "parent", "7a00:3", "handle", "7a30:",
                              "netem", "limit", "1000", "delay", f"{profile['delay_ms']}ms", "rate", f"{profile['mbit']}mbit"])
        for port in (7051, 5201):
            result.append(base + ["filter", "add", "dev", interface, "parent", ROOT, "protocol", "ip", "prio", "1",
                                  "u32", "match", "ip", "protocol", "6", "0xff", "match", "ip", direction, str(port),
                                  "0xffff", "flowid", "7a00:3"])
    return result


def inspect(container, interface, image):
    info = json.loads(subprocess.check_output(["docker", "inspect", container], text=True))[0]
    if not info["State"]["Running"] or info["HostConfig"]["NetworkMode"] == "host":
        raise ValueError("Only running containers with isolated networks are supported")
    if info["HostConfig"]["NetworkMode"].startswith("container:"):
        raise ValueError("Specify the namespace-owning container")
    base = ["docker", "run", "--rm", "--network", f"container:{container}", "--cap-add=NET_ADMIN", "--entrypoint", "tc", image]
    qdiscs = json.loads(subprocess.check_output(base + ["-j", "qdisc", "show", "dev", interface], text=True))
    return base, [q for q in qdiscs if q.get("root")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=["HB-LL", "LB-LL", "HB-HL", "LB-HL", "clear"])
    parser.add_argument("--client", default="crypto-dev")
    parser.add_argument("--gateway", default="peer0.org1.example.com")
    parser.add_argument("--interface", default="eth0")
    parser.add_argument("--image", required=True, help="tool image@sha256:digest containing tc, iperf3, ping")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:[^\s]+@)?sha256:[0-9a-f]{64}", args.image) or args.client == args.gateway:
        parser.error("Use a digest-pinned tool image or immutable local image ID, and distinct containers")
    if args.profile == "clear":
        planned = [["docker", "run", "--rm", "--network", f"container:{c}", "--cap-add=NET_ADMIN",
                    "--entrypoint", "tc", args.image, "qdisc", "del", "dev", args.interface, "root", "handle", ROOT]
                   for c in (args.client, args.gateway)]
    else:
        profiles = json.loads((BENCHMARK / "experiments/demo.json").read_text())["profiles"]
        planned = commands(args.client, args.gateway, args.interface, args.image, profiles[args.profile])
    for cmd in planned:
        print(shlex.join(cmd), flush=True)
    if not args.apply:
        return
    # Complete read-only preflight on BOTH endpoints before changing either.
    endpoints = [inspect(c, args.interface, args.image) for c in (args.client, args.gateway)]
    for base, roots in endpoints:
        if args.profile == "clear":
            if any(q.get("handle") != ROOT for q in roots if q.get("kind") != "noqueue"):
                raise ValueError("Refusing to remove an unrelated root qdisc")
        elif any(q.get("kind") != "noqueue" for q in roots):
            raise ValueError("Root qdisc already exists; clear only this tool's profile first")
    changed = []
    try:
        for cmd in planned:
            if args.profile == "clear":
                index = 0 if f"container:{args.client}" in cmd else 1
                if not any(q.get("handle") == ROOT for q in endpoints[index][1]):
                    continue
            subprocess.run(cmd, check=True)
            if args.profile != "clear" and "root" in cmd:
                changed.append(cmd[:cmd.index("qdisc")] + ["qdisc", "del", "dev", args.interface, "root", "handle", ROOT])
    except BaseException:
        for rollback in reversed(changed):
            subprocess.run(rollback, check=False)
        raise
    for base, _ in endpoints:
        subprocess.run(base + ["-s", "qdisc", "show", "dev", args.interface], check=True)


if __name__ == "__main__":
    main()
