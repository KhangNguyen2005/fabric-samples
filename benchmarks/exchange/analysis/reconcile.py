#!/usr/bin/env python3
"""Recompute pilot counts and state assertions from public JSON evidence."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import math


def rows(directory, name):
    with (directory / name).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def read(directory, name):
    return json.loads((directory / name).read_text(encoding="utf-8"))


def expected_asset(run, slot, transferred=False, users=5):
    user = slot % users + 1
    owner = user % users + 1 if transferred else user
    return {"ID": f"{run}-u{user}-a{slot // users}", "Color": "blue", "Size": 5,
            "Owner": f"User{owner}", "AppraisedValue": 100}


def percentile(values, fraction):
    if not values:
        return None
    values = sorted(values)
    # Nearest rank, with the convention stated in summary.json.
    return values[max(0, math.ceil(len(values) * fraction) - 1)]


def _extract_block_summary(timing, traffic, commits):
    bm = timing.get("block_metrics") or (traffic or {}).get("block_metrics") or {}
    if bm:
        bcl = bm.get("block_creation_latency_seconds") or {}
        has_bcl = not bcl.get("missing") and (bcl.get("count") or 0) > 0
        bs = bm.get("block_size_bytes") or {}
        has_bs = (bs.get("count") or 0) > 0
        ts = bm.get("tx_size_bytes") or {}
        tx_s = ts.get("tx_bytes") or {}
        prop_s = ts.get("proposal_bytes") or {}
        end_s = ts.get("endorsement_bytes") or {}
        return {
            "block_count": bm.get("block_count", 0),
            "block_events_observed": bm.get("block_events_observed", 0),
            "avg_block_creation_latency_s": bcl.get("mean") if has_bcl else None,
            "block_creation_p50_s": bcl.get("p50") if has_bcl else None,
            "block_creation_p95_s": bcl.get("p95") if has_bcl else None,
            "avg_block_bytes": bs.get("mean") if has_bs else None,
            "total_block_bytes": bs.get("total") if has_bs else None,
            "avg_tx_bytes": tx_s.get("mean") if (tx_s.get("count") or 0) > 0 else None,
            "avg_proposal_bytes": prop_s.get("mean") if (prop_s.get("count") or 0) > 0 else None,
            "avg_endorsement_bytes": end_s.get("mean") if (end_s.get("count") or 0) > 0 else None,
        }
    block_nums = {c.get("block_number") for c in commits if (c.get("block_number") or 0) > 0}
    tx_sizes = [c["tx_bytes"] for c in commits if isinstance(c.get("tx_bytes"), int) and c["tx_bytes"] > 0]
    prop_sizes = [c["proposal_bytes"] for c in commits if isinstance(c.get("proposal_bytes"), int) and c["proposal_bytes"] > 0]
    end_sizes = [c["endorsement_bytes"] for c in commits if isinstance(c.get("endorsement_bytes"), int) and c["endorsement_bytes"] > 0]
    return {
        "block_count": len(block_nums),
        "block_events_observed": 0,
        "avg_block_creation_latency_s": None,
        "block_creation_p50_s": None,
        "block_creation_p95_s": None,
        "avg_block_bytes": None,
        "total_block_bytes": None,
        "avg_tx_bytes": sum(tx_sizes) / len(tx_sizes) if tx_sizes else None,
        "avg_proposal_bytes": sum(prop_sizes) / len(prop_sizes) if prop_sizes else None,
        "avg_endorsement_bytes": sum(end_sizes) / len(end_sizes) if end_sizes else None,
    }


def reconcile(directory):
    manifest, timing = read(directory, "manifest.json"), read(directory, "timing.json")
    attempts, commits = rows(directory, "attempts.jsonl"), rows(directory, "commits.jsonl")
    missed, states, setup = (rows(directory, name) for name in
                             ("missed.jsonl", "state.jsonl", "setup.jsonl"))
    run, slots = manifest["config"]["run_id"], manifest["scheduled_slots"]
    user_count = manifest["config"].get("user_count", 5)
    per_user_target = slots // user_count
    window, interval = manifest["measurement_seconds"], manifest["slot_seconds"]
    app = manifest.get("app") or timing.get("app") or "asset-transfer"
    crypto_mode = manifest.get("crypto_mode") or timing.get("crypto_mode") or "baseline-classical"
    signature_scheme = manifest.get("signature_scheme") or timing.get("signature_scheme") or "ecdsa-p256"
    errors = []

    def require(condition, message):
        if not condition:
            errors.append(message)

    identities = {u["name"]: u["certificate_sha256"] for u in manifest["identities"]}
    require(len(identities) == user_count and len(set(identities.values())) == user_count,
            f"expected {user_count} distinct signing certificates")
    require(all(u["msp_id"] == "Org1MSP" for u in manifest["identities"]), "unexpected MSP")
    ids = {a["attempt_id"]: a for a in attempts}
    require(len(ids) == len(attempts), "duplicate attempt IDs")
    transaction_ids = [a["transaction_id"] for a in attempts if a.get("transaction_id")]
    require(len(transaction_ids) == len(set(transaction_ids)), "duplicate transaction IDs")
    attempt_slots = [a["slot"] for a in attempts]
    missed_slots = [a["slot"] for a in missed]
    require(len(set(missed_slots)) == len(missed_slots), "duplicate missed slots")
    require(not set(attempt_slots) & set(missed_slots), "slot both attempted and missed")
    if app == "asset-transfer":
        require(len(set(attempt_slots)) == len(attempt_slots), "duplicate attempted slots")
        require(set(attempt_slots + missed_slots) == set(range(slots)), "scheduled slots do not reconcile")
        require(slots == len(attempts) + len(missed), "scheduled != attempts + missed")
    else:
        require(set(attempt_slots) | set(missed_slots) == set(range(slots)), "scheduled workflow slots do not reconcile")

    origin = datetime.fromisoformat(timing["measurement_start"].replace("Z", "+00:00"))
    for a in attempts:
        slot = a["slot"]
        require(a["run_id"] == run, "attempt run ID mismatch")
        require(a["certificate_sha256"] == identities.get(a["user"]), f"wrong signing identity at slot {slot}")
        if app == "asset-transfer":
            target = expected_asset(run, slot, True, user_count)
            require(a["user"] == f"User{slot % user_count + 1}", f"wrong user at slot {slot}")
            require(a["asset_id"] == target["ID"] and a["arguments"] == [target["ID"], target["Owner"]]
                    and a["function"] == "TransferAsset", f"wrong transfer at slot {slot}")
            require(slot * interval <= a["started_seconds"] < min((slot + 1) * interval, window),
                    f"attempt outside its slot at {slot}")
            scheduled = datetime.fromisoformat(a["scheduled_at"].replace("Z", "+00:00"))
            require(abs((scheduled - origin).total_seconds() - slot * interval) < 0.001,
                    f"wrong scheduled timestamp at slot {slot}")
        else:
            require(a["user"] in identities, f"unknown user at slot {slot}")
    observations = {attempt_id: [] for attempt_id in ids}
    for c in commits:
        attempt_id = c["attempt_id"]
        require(attempt_id in ids, "commit has no attempt: " + attempt_id)
        if attempt_id not in ids:
            continue
        require(c.get("transaction_id", "") == ids[attempt_id].get("transaction_id", ""),
                "transaction ID mismatch: " + attempt_id)
        previous = observations[attempt_id]
        require(c["observation"] == ("reconciled" if previous else "initial"), "invalid observation order")
        if previous:
            require(previous[-1]["category"] == "unresolved", "known outcome changed by reconciliation")
            require(c["observed_seconds"] >= previous[-1]["observed_seconds"], "observation time went backwards")
        require(c["category"] in {"valid", "invalid", "not_submitted", "unresolved"}, "unknown outcome category")
        if c["category"] in {"valid", "invalid"}:
            require(bool(c.get("transaction_id")) and c.get("block_number", 0) > 0, "commit lacks transaction or block")
            require((c.get("validation_code") == "VALID") == (c["category"] == "valid"), "validation code mismatch")
        if c["category"] == "not_submitted":
            require(c["stage"] in {"proposal", "endorsement"}, "submission ambiguity classified as not submitted")
        previous.append(c)

    final = {key: value[-1] if value else {"category": "unresolved"} for key, value in observations.items()}
    counts = Counter(c["category"] for c in final.values())
    for category in ("valid", "invalid", "not_submitted", "unresolved"):
        counts.setdefault(category, 0)
    require(sum(counts.values()) == len(attempts), "attempt categories do not reconcile")
    per_user = {user: {"attempts": 0, "valid": 0} for user in identities}
    for a in attempts:
        if a["user"] in per_user:
            per_user[a["user"]]["attempts"] += 1
            per_user[a["user"]]["valid"] += final[a["attempt_id"]]["category"] == "valid"

    by_slot = {a["slot"]: final[a["attempt_id"]]["category"] for a in attempts}
    matching, state_errors, unresolved_states = 0, 0, 0
    if app == "asset-transfer":
        require(len(states) == slots and {s["slot"] for s in states} == set(range(slots)), "state checks missing or duplicated")
        for s in states:
            category = by_slot.get(s["slot"], "missed")
            expected = None if category == "unresolved" else expected_asset(run, s["slot"], category == "valid", user_count)
            require(s["asset_id"] == expected_asset(run, s["slot"], users=user_count)["ID"], "state asset ID mismatch")
            require(s["expected"] == expected, "logged state expectation differs from reconciled outcome")
            actual_match = expected is not None and s["actual"] == expected and not s.get("error")
            require(s["match"] == actual_match, "logged state match is incorrect")
            matching += actual_match
            state_errors += bool(s.get("error")) and category != "unresolved"
            unresolved_states += category == "unresolved"

        creates = [s for s in setup if "commit" in s]
        setup_states = [s for s in setup if "state" in s]
        setup_ok = (len(creates) == slots and len(setup_states) == slots
                    and {s["slot"] for s in creates} == set(range(slots))
                    and {s["slot"] for s in setup_states} == set(range(slots)))
        for s in creates:
            c = s["commit"]
            setup_ok &= (c.get("successful") is True and c.get("validation_code") == "VALID"
                         and c.get("function") == "CreateAsset" and bool(c.get("transaction_id"))
                         and c.get("block_number", 0) > 0 and not s.get("error")
                         and s["user"] == f"User{s['slot'] % user_count + 1}"
                         and s["certificate_sha256"] == identities.get(s["user"]))
        for s in setup_states:
            expected = expected_asset(run, s["slot"], users=user_count)
            setup_ok &= (s["state"]["expected"] == expected and s["state"]["actual"] == expected
                         and s["state"]["match"] is True and not s["state"].get("error"))
        require(setup_ok, "setup commits or initial states did not verify")
    else:
        for s in states:
            actual_match = bool(s.get("match")) and not s.get("error")
            matching += actual_match
            state_errors += bool(s.get("error"))
        setup_ok = len(setup) >= 1 and all(not s.get("error") for s in setup)
        require(setup_ok, "workflow setup did not verify")

    initial_valid = [values[0] for values in observations.values() if values and values[0]["category"] == "valid"]
    valid = [c for c in final.values() if c["category"] == "valid"]
    in_window = sum(c["observed_seconds"] < window for c in valid)
    in_drain = sum(window <= c["observed_seconds"] <= window + manifest["drain_seconds"] for c in valid)
    elapsed = max([window] + [c["observed_seconds"] for c in final.values() if "observed_seconds" in c])
    latency = [c["elapsed_seconds"] for c in initial_valid]
    if app == "asset-transfer":
        passed = (not errors and len(attempts) == slots and counts["valid"] == slots and matching == slots
                  and len(per_user) == user_count and slots % user_count == 0
                  and all(u == {"attempts": per_user_target, "valid": per_user_target} for u in per_user.values()))
        accepted = passed and slots == 25 and user_count == 5
    else:
        passed = (not errors and len(missed) == 0 and len(set(attempt_slots)) == slots
                  and counts["invalid"] == 0 and counts["not_submitted"] == 0 and counts["unresolved"] == 0
                  and counts["valid"] == len(attempts) and matching == slots)
        accepted = False
    traffic = read(directory, "traffic.json") if (directory / "traffic.json").exists() else None
    bandwidth = None
    if traffic:
        duration = traffic["measurement_seconds"]
        sent, received = traffic["measurement_sent_bytes"], traffic["measurement_received_bytes"]
        cohort_bytes = traffic["cohort_sent_bytes"] + traffic["cohort_received_bytes"]
        require(duration > 0 and traffic["cohort_seconds"] >= duration, "invalid traffic measurement duration")
        require(all(type(traffic[key]) is int and traffic[key] >= 0 for key in
                    ("measurement_sent_bytes", "measurement_received_bytes", "cohort_sent_bytes", "cohort_received_bytes")),
                "invalid transport byte counts")
        require(traffic["cohort_sent_bytes"] >= sent and traffic["cohort_received_bytes"] >= received,
                "measurement bytes exceed cohort bytes")
        for c in final.values():
            data = c.get("rpc_bytes", {})
            require(all(type(data.get(k)) is int and data[k] >= 0 for k in ("grpc_request_bytes", "grpc_response_bytes")),
                    "per-transaction gRPC byte counts missing or invalid")
            if c["category"] in {"valid", "invalid"}:
                require(data.get("grpc_request_bytes", 0) > 0 and data.get("grpc_response_bytes", 0) > 0,
                        "committed transaction has no measured gRPC traffic")
        bandwidth = {**traffic, "measurement_sent_mbps": sent * 8 / duration / 1e6,
                     "measurement_received_mbps": received * 8 / duration / 1e6,
                     "measurement_total_mbps": (sent + received) * 8 / duration / 1e6,
                     "cohort_transport_bytes_per_attempt": cohort_bytes / len(attempts) if attempts else None,
                     "cohort_transport_bytes_per_valid": cohort_bytes / counts["valid"] if counts["valid"] else None,
                     "grpc_request_bytes": sum(c.get("rpc_bytes", {}).get("grpc_request_bytes", 0) for c in final.values()),
                     "grpc_response_bytes": sum(c.get("rpc_bytes", {}).get("grpc_response_bytes", 0) for c in final.values())}
    passed = passed and not errors
    accepted = accepted and not errors
    block_summary = _extract_block_summary(timing, traffic, commits)
    workflow_metrics = timing.get("workflow_metrics") or (traffic or {}).get("workflow_metrics")
    return {"run_id": run, "app": app, "crypto_mode": crypto_mode, "signature_scheme": signature_scheme,
            "milestone_b_accepted": accepted, "run_passed": passed, "user_count": user_count,
            "max_in_flight": manifest.get("max_in_flight", 1), "bandwidth": bandwidth,
            "block_metrics": block_summary, "workflow_metrics": workflow_metrics,
            "integrity_errors": errors,
            "scheduled_slots": slots, "attempts": len(attempts), "missed_slots": len(missed),
            "outcomes": dict(counts), "per_user": per_user, "setup_verified": bool(setup_ok),
            "state_checks": len(states), "matching_states": matching,
            "state_query_errors": state_errors, "unresolved_state_expectations": unresolved_states,
            "measurement_seconds": window, "target_offered_tps": slots / window,
            "actual_attempted_tps": len(attempts) / window,
            "client_observed_valid_completions_in_window": in_window,
            "client_observed_valid_completions_tps": in_window / window,
            "client_observed_valid_completions_in_drain": in_drain,
            "eventual_cohort_success_fraction": counts["valid"] / len(attempts) if attempts else None,
            "cohort_interval_seconds": elapsed, "eventual_cohort_valid_per_second": counts["valid"] / elapsed,
            "latency_seconds": {"sample_count": len(latency), "p50": percentile(latency, .5),
                                "p95": percentile(latency, .95), "percentile_method": "nearest rank",
                                "excludes": "reconciled outcomes without an original valid completion observation"},
            "reconciled_valid_without_original_latency": len(valid) - len(initial_valid),
            "error_codes": dict(Counter(c["error_code"] for c in commits if c.get("error")))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    summary = reconcile(args.directory)
    output = json.dumps(summary, indent=2) + "\n"
    (args.directory / "summary.json").write_text(output, encoding="utf-8")
    print(output, end="")
    return 0 if summary["run_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
