#!/usr/bin/env python3
"""Generate reproducible application recipes for asset-transfer, auction, payment, payment-channel, and fair-exchange."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import re

APPLICATIONS = ("asset-transfer", "auction", "payment", "payment-channel", "fair-exchange")
FAIR_EXCHANGE_PROTOCOLS = ("offer-accept", "offer-cancel", "htlc-claim", "htlc-refund")


def _payword_chain(seed_text, steps):
    """Build deterministic PayWord hash chain where chain[0] = SHA256^steps(chain[steps])."""
    chain = [""] * (steps + 1)
    chain[steps] = hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:32]
    for i in range(steps - 1, -1, -1):
        chain[i] = hashlib.sha256(chain[i + 1].encode("utf-8")).hexdigest()
    return chain


def generate(application, parties, workflows, seed, namespace, fair_exchange_mode="mixed"):
    if application not in APPLICATIONS:
        raise ValueError("unknown application")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", namespace):
        raise ValueError("invalid namespace")
    if not 2 <= parties <= 1000 or not 1 <= workflows <= 100000:
        raise ValueError("parties must be 2..1000; workflows 1..100000")
    if application == "auction" and parties < 3:
        raise ValueError("auction needs a seller and at least two competing bidders")
    if application in {"payment", "payment-channel", "fair-exchange"} and parties % 2:
        raise ValueError("pair workloads require an even party count")
    if fair_exchange_mode not in ("mixed", *FAIR_EXCHANGE_PROTOCOLS):
        raise ValueError("unknown fair-exchange protocol mode")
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
        elif application == "asset-transfer":
            sender = index % parties + 1
            receiver = sender % parties + 1
            row = {"id": identity, "application": application, "contract_status": "implemented-caliper",
                   "sender": f"User{sender}", "receiver": f"User{receiver}",
                   "steps": ["CreateAsset (setup)", "TransferAsset", "ReadAsset (verify)"],
                   "amount": rng.randint(1, 100), "state_partition": identity}
        else:
            sender = 2 * (index % (parties // 2)) + 1
            receiver = sender + 1
            sender_name = f"User{sender}"
            receiver_name = f"User{receiver}"
            amount_val = rng.randint(1, 100)
            row = {"id": identity, "application": application, "contract_status": "implemented-payment-exchange",
                   "chaincode": "paymentexchange", "sender": sender_name, "receiver": receiver_name,
                   "amount": amount_val, "state_partition": identity}
            if application == "payment":
                reference = f"pay-{identity}-{index}"
                row.update({
                    "steps": ["Register", "Pay", "Balance", "Receipt", "TotalSupply"],
                    "setup_calls": [
                        {"signer": sender_name, "function": "Register", "args": []},
                        {"signer": receiver_name, "function": "Register", "args": []},
                    ],
                    "calls": [
                        {"signer": sender_name, "function": "Pay", "args": ["<payeeAccountID>", str(amount_val), reference]},
                    ],
                    "verify_calls": ["Balance", "Receipt", "TotalSupply"],
                    "write_transactions": 1,
                    "reference": reference,
                    "expected": {"payer": sender_name, "payee": receiver_name, "amount": amount_val,
                                 "reference": reference, "supply_conserved": True},
                })
            elif application == "payment-channel":
                deposit = rng.randint(10, 100)
                claim_units = rng.randint(1, deposit - 1)
                final_units = rng.randint(claim_units, deposit - 1)
                chain = _payword_chain(f"{namespace}-pw-{seed}-{index}", final_units)
                close_proof = "" if final_units == claim_units else chain[final_units]
                timeout_seconds = 300
                row.update({
                    "amount": final_units,
                    "steps": ["OpenChannel", "ClaimChannel", "CooperativeClose", "Channel", "Balance", "TotalSupply"],
                    "setup_calls": [
                        {"signer": sender_name, "function": "Register", "args": []},
                        {"signer": receiver_name, "function": "Register", "args": []},
                    ],
                    "calls": [
                        {"signer": sender_name, "function": "OpenChannel",
                         "args": ["<payeeAccountID>", str(deposit), str(timeout_seconds), chain[0]]},
                        {"signer": receiver_name, "function": "ClaimChannel",
                         "args": ["<channelID>", str(claim_units), chain[claim_units]]},
                        {"signer": receiver_name, "function": "CooperativeClose",
                         "args": ["<channelID>", str(final_units), "2", close_proof]},
                    ],
                    "verify_calls": ["Channel", "Balance", "TotalSupply"],
                    "write_transactions": 3,
                    "channel": {"deposit": deposit, "claim_units": claim_units, "final_units": final_units,
                                "timeout_seconds": timeout_seconds, "hash_anchor": chain[0],
                                "claim_preimage": chain[claim_units], "close_preimage": close_proof, "nonce": "2"},
                    "expected": {"payer": sender_name, "payee": receiver_name, "deposit": deposit,
                                 "claimed": final_units, "refunded": deposit - final_units,
                                 "status": "closed", "supply_conserved": True},
                })
            else:  # fair-exchange
                protocol = (FAIR_EXCHANGE_PROTOCOLS[index % len(FAIR_EXCHANGE_PROTOCOLS)]
                            if fair_exchange_mode == "mixed" else fair_exchange_mode)
                row["protocol"] = protocol
                if protocol in {"offer-accept", "offer-cancel"}:
                    asset_desc = f"{identity}-item"
                    second_fn = "AcceptOffer" if protocol == "offer-accept" else "CancelOffer"
                    second_signer = receiver_name if protocol == "offer-accept" else sender_name
                    row.update({
                        "steps": ["CreateAsset", "OpenOffer", second_fn, "Asset", "Offer", "Balance", "TotalSupply"],
                        "setup_calls": [
                            {"signer": sender_name, "function": "Register", "args": []},
                            {"signer": receiver_name, "function": "Register", "args": []},
                            {"signer": sender_name, "function": "CreateAsset", "args": [asset_desc]},
                        ],
                        "calls": [
                            {"signer": sender_name, "function": "OpenOffer",
                             "args": ["<assetID>", "<buyerAccountID>", str(amount_val)]},
                            {"signer": second_signer, "function": second_fn, "args": ["<offerID>"]},
                        ],
                        "verify_calls": ["Asset", "Offer", "Balance", "TotalSupply"],
                        "write_transactions": 2,
                        "asset_description": asset_desc,
                        "expected": {"offer_status": "settled" if protocol == "offer-accept" else "cancelled",
                                     "asset_owner": receiver_name if protocol == "offer-accept" else sender_name,
                                     "asset_lock": "", "price": amount_val, "supply_conserved": True},
                    })
                else:
                    preimage = f"preimage-{identity}-{index}"
                    hashlock = hashlib.sha256(preimage.encode("utf-8")).hexdigest()
                    timeout_seconds = 300 if protocol == "htlc-claim" else 1
                    second_fn = "ClaimSwap" if protocol == "htlc-claim" else "RefundSwap"
                    second_signer = receiver_name if protocol == "htlc-claim" else sender_name
                    second_args = ["<swapID>", preimage] if protocol == "htlc-claim" else ["<swapID>"]
                    row.update({
                        "steps": ["LockSwap", second_fn, "Swap", "Balance", "TotalSupply"],
                        "setup_calls": [
                            {"signer": sender_name, "function": "Register", "args": []},
                            {"signer": receiver_name, "function": "Register", "args": []},
                        ],
                        "calls": [
                            {"signer": sender_name, "function": "LockSwap",
                             "args": [f"units:{amount_val}", "<counterpartyAccountID>", hashlock, str(timeout_seconds)]},
                            {"signer": second_signer, "function": second_fn, "args": second_args},
                        ],
                        "verify_calls": ["Swap", "Balance", "TotalSupply"],
                        "write_transactions": 2,
                        "htlc": {"target": f"units:{amount_val}", "hashlock": hashlock,
                                 "preimage": preimage if protocol == "htlc-claim" else "",
                                 "timeout_seconds": timeout_seconds},
                        "expected": {"swap_status": "claimed" if protocol == "htlc-claim" else "refunded",
                                     "kind": "token", "amount": amount_val, "hashlock": hashlock,
                                     "supply_conserved": True},
                    })
        row.update({"seed": seed, "namespace": namespace, "workflow_index": index})
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("application", choices=list(APPLICATIONS))
    parser.add_argument("--parties", type=int, required=True)
    parser.add_argument("--workflows", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261107)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--fair-exchange-mode", choices=["mixed", *FAIR_EXCHANGE_PROTOCOLS], default="mixed")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # Validate before reserving the output; exclusive creation prevents overwrite.
    rows = generate(args.application, args.parties, args.workflows, args.seed, args.namespace, args.fair_exchange_mode)
    first = next(rows)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(first) + "\n")
        for row in rows:
            stream.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
