# Capacity search

`analysis/run_capacity.py` measures the highest repeatable valid committed TPS
under each client/Gateway bandwidth and latency profile. It uses the classical
Go driver and 100 signing identities, held constant across profiles.

From workspace-root PowerShell, inspect the plan without Docker or writes:

```powershell
wsl -d Ubuntu -- python3 repos/fabric-samples/benchmarks/exchange/analysis/run_capacity.py
```

With the existing Fabric network, `fabric-benchmark-client`, and Gateway-side
iperf3 server running (the same prerequisites as the November 7 live demo):

```powershell
wsl -d Ubuntu -- python3 repos/fabric-samples/benchmarks/exchange/analysis/run_capacity.py --run
```

Docker Desktop must be running. After a restart, resume the existing network
with `wsl -d Ubuntu -- bash scripts/resume-milestone-a.sh` and start the existing
benchmark client and calibration server. The runner uses the archived immutable
tools-image ID; pass `--image sha256:<actual-local-image-id>` if using a rebuilt
tools image. It builds a separate driver inside the mounted client and saves
channel batching/policy, source hashes, image details, and resource samples.
Run only one load generator at a time.

The profiles are 1000 or 10 Mbit/s, combined with 1 or 50 ms one-way delay.
Bidirectional iperf3 calibration completes before application writes. Shaping
is removed on normal exit or an exception; inspect `cleanup.json` afterward.

Each trial creates independent assets and checks their initial states, then
schedules transfers at the chosen aggregate rate. It excludes the first 30
seconds from capacity measurement and measures the next 120 seconds. Setup,
final-state reads, and the bounded drain do not contribute to capacity TPS.
Equal per-user counts can extend the submission window by less than
`users / offered TPS` seconds; that extra tail is also excluded from capacity TPS.
Evidence is buffered during capacity trials and flushed/synced before success;
an interrupted trial may have incomplete evidence and cannot establish capacity.

The search doubles offered load from 5 TPS with no preset TPS ceiling:
5, 10, 20, ... 2560, 5120, 10240, 20480, and onward until a trial cannot sustain
the offered load. It then refines the boundary with three bisection trials.
If the in-flight queue fills, it doubles
concurrency from 128 and retries the same rate, with no preset concurrency ceiling
(there is no need to exceed the total requests in a trial). Setup stays at 32
workers so increasing measurement concurrency does not overload asset creation.
Scheduler deadline misses are reported as a generator limitation.

A sustainable trial must deliver at least 98% of offered TPS, miss at most 0.5%
of slots, have no failed/unresolved transactions, and verify every final state.
Four measurement quarters check latency and pending work: the last quarter's
p95 may be at most 1.25 times the first + 0.1
seconds, and pending work may grow by at most max(5, offered TPS × 1 second).
The highest candidate must pass three fresh confirmation trials; a failed
confirmation falls back to a lower candidate.

Settings are in `experiments/capacity.json`; use `--config <path>` for a variant.
`max_tps`, `max_in_flight`, `max_trial_assets`, and `maximum_p95_seconds` default to
`null`, so there is no chosen rate ceiling, client queue cap, fixed asset budget,
or absolute latency cutoff.
Set these only if you want to constrain the experiment. Stability and delivery
checks still apply. The driver also accepts rates above 10,000 TPS and counts
above one million assets; it rejects integer overflow and intervals shorter
than its clock resolution.

These are explicit acceptance thresholds, not a universal Fabric capacity
definition. Trial asset count grows with offered TPS and duration; for example,
20,480 offered TPS prepares 3,072,000 assets. Setup and verification can take much longer
than the nominal 150-second load window. Existing ledger history is retained.

Results are saved under `results/capacity-<UTC time>-<id>/`:

- `capacity-report.md`, `.csv`, and `.json`: confirmed offered rate and the
  median/range of valid TPS across confirmations for each profile.
- Each trial's `capacity.json`: four time bins, p95, backlog growth, missed-slot
  causes, and the capacity decision, alongside the full reconciled evidence.
- `calibration-*`, `network`, `source-sha256.json`, and `cleanup.json`: environment
  and shaping evidence.

`MAX_RATE_REACHED` applies only when you explicitly configure `max_tps`; the
result is a lower bound. `GENERATOR_LIMIT`
means the client could not maintain scheduling. `NOT_SUSTAINABLE` brackets a
limit under the stability and delivery constraints. `CONCURRENCY_LIMIT` means
an explicitly configured client queue budget filled; raise that
budget to search further. `RESOURCE_LIMIT` denotes an optional asset budget or
generator representation limit. Neither resource status establishes Fabric's
maximum. Hardware failures or incomplete evidence abort the experiment.
TPS uses client observations of VALID commit status, rather than ledger commit
timestamps. Only client/Gateway links are shaped; peer/orderer links are excluded.
