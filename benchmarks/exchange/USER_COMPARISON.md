# Compare user count, bandwidth, and latency

Run these commands in PowerShell from `C:\Users\nghkh\Modern Cryptography`.
Docker Desktop and the previously deployed Milestone A/B network are required.

Preview the configuration without Docker access, new identities, or transactions:

```powershell
wsl -d Ubuntu -- bash repos/fabric-samples/benchmarks/exchange/scripts/compare-users.sh --plan
```

Run the experiment:

```powershell
wsl -d Ubuntu -- bash repos/fabric-samples/benchmarks/exchange/scripts/compare-users.sh
```

The runner resumes the prepared network, extends Org1 to 100 distinct signing
identities using its existing CA, and verifies that existing public certificates
are unchanged. It retains the existing ledger, creates fresh independent assets,
and builds the driver once for all runs. Setup and final queries are excluded
from measured transfer traffic and latency. It does not change peer count,
endorsement policy, signature algorithm, or network limits.

Edit [experiments/users.json](experiments/users.json) to change the experiment:

| Setting | Default |
|---|---|
| Distinct signing users | 5, 20, 100 |
| Transfers per user | 5, using a separate asset for each transfer |
| Repetitions | 1; increase to 3 for repeated observations |
| Fixed total offered load | 5 TPS for every user count |
| Fixed offered load per user | 0.2 TPS/user: 1, 4, 20 TPS total |
| Maximum requests in flight | 64, held fixed across all runs |

Fixed-total measurement windows are 5, 20, and 100 seconds. Fixed-per-user windows
are 25 seconds. Setup, final queries, and up to 60 seconds of drain add time.
The groups have different sample counts (25, 100, 500 attempts); short runs and
small samples do not establish stable tail latency or maximum system capacity.
Run order is shuffled with a recorded seed. Completed runs add to ledger history;
the suite does not reset global ledger state between groups. Run only one load
generator at a time. Missed slots are logged when concurrency is exhausted or
scheduling falls behind; they are never queued into a catch-up burst. An
unresolved transaction stops new scheduling, with outstanding work drained and
commit status requeried when retained. No write is automatically retried.

Output goes to `results/users-<UTC timestamp>-<suffix>/`:

- `comparison.csv` and `comparison.md`: one row per user/load/repetition, with
  target/actual load, valid/invalid/unresolved counts, missed slots, matching
  states, latency sample count and p50/p95, sent/received Mb/s, and bytes per
  valid completion. Incomplete runs remain visible.
- `<run-id>/transactions.csv`: signer, transaction ID, outcome, original valid
  completion latency, and gRPC request/response bytes for each attempted transfer.
- Each run retains the raw attempts, commit observations, states, and
  `traffic.json`; the batch saves the plan, source and binary hashes, build,
  host resources, image IDs/digests, deployed policy, and channel configuration.

| Metric | Measurement boundary |
|---|---|
| Latency | Before proposal construction/signing to original successful commit-status observation; p50/p95 use nearest rank and exclude reconciled successes without original timing |
| Client↔Gateway Mb/s | Socket bytes read/written by the client over the measurement window, including TLS/HTTP/2; excludes TCP/IP headers, ACKs, retransmissions, and peer/orderer links |
| Transport bytes per valid completion | Client↔Gateway traffic across measurement plus actual drain, divided by valid completions; includes traffic from failed attempts and control frames |
| Per-transaction gRPC bytes | Context-attributed Endorse/Submit/CommitStatus messages, including gRPC message framing and any status requery; excludes HTTP/2/TLS overhead |

Socket traffic is reported for the whole connection because concurrent
transactions share it. Per-transaction gRPC bytes are attributed by attempt ID.
These are different measurement layers. Traffic consumption is measured;
available link bandwidth is not calibrated or capped by this experiment.

To regenerate the comparison without resubmitting transactions, use Ubuntu:

```bash
cd '/mnt/c/Users/nghkh/Modern Cryptography/repos/fabric-samples/benchmarks/exchange'
python3 analysis/compare.py results/users-<your-batch-id>
```

Prepared and checked with compilation, isolated byte-counter/reconciler tests,
Bash syntax checks, and `--plan`. The new comparison has not been run on Fabric.
