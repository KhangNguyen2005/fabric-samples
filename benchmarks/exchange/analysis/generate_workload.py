#!/usr/bin/env python3
"""Generate reproducible application recipes, including specifications without contracts."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import re


def generate(application, parties, workflows, seed, namespace):
    if application not in {"asset-transfer", "auction", "payment", "fair-exchange"}:
        raise ValueError("unknown application")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", namespace):
        raise ValueError("invalid namespace")
    if not 2 <= parties <= 1000 or not 1 <= workflows <= 100000:
        raise ValueError("parties must be 2..1000; workflows 1..100000")
    if application == "auction" and parties < 3:
        raise ValueError("auction needs a seller and at least two competing bidders")
    if application in {"payment", "fair-exchange"} and parties % 2:
        raise ValueError("pair workloads require an even party count")
    rng = random.Random(seed)
    for index in range(workflows):
        identity = hashlib.sha256(f"{namespace}-{index}".encode()).hexdigest()[:24]
        if application == "auction":
            seller = index % parties + 1
            bidders = [u for u in range(1, parties + 1) if u != seller]
            prices = rng.sample(range(1, 1000001), len(bidders))
            row = {"id": identity, "application": application, "contract_status": "source-available-adapter-required",
                   "seller": f"User{seller}", "bids": [{"user": f"User{u}", "price": p} for u, p in zip(bidders, prices)],
                   "steps": ["CreateAuction", "CreateBid per bidder", "SubmitBid per bidder",
                             "CloseAuction", "RevealBid per bidder", "EndAuction", "QueryAuction"],
                   "write_transactions": 3 * len(bidders) + 3,
                   "expected": {"winner": f"User{bidders[prices.index(max(prices))]}", "price": max(prices), "status": "ended"}}
        else:
            if application == "asset-transfer":
                sender = index % parties + 1
                receiver = sender % parties + 1
                steps = ["CreateAsset (setup)", "TransferAsset", "ReadAsset (verify)"]
                status = "implemented-caliper"
            else:
                sender = 2 * (index % (parties // 2)) + 1
                receiver = sender + 1
                steps = (["fund accounts (setup)", "transfer amount", "verify balances and supply"] if application == "payment"
                         else ["prepare", "lock", "counterparty action", "complete OR timeout/refund", "verify fairness invariant"])
                status = "specification-only-no-contract"
            row = {"id": identity, "application": application, "contract_status": status,
                   "sender": f"User{sender}", "receiver": f"User{receiver}", "steps": steps,
                   "amount": rng.randint(1, 100), "state_partition": identity}
        row.update({"seed": seed, "namespace": namespace, "workflow_index": index})
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("application", choices=["asset-transfer", "auction", "payment", "fair-exchange"])
    parser.add_argument("--parties", type=int, required=True)
    parser.add_argument("--workflows", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261107)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # Validate before reserving the output; exclusive creation prevents overwrite.
    rows = generate(args.application, args.parties, args.workflows, args.seed, args.namespace)
    first = next(rows)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(first) + "\n")
        for row in rows:
            stream.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
