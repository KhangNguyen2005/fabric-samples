# Classical asset-transfer pilot

For demo-day parameter tables, five-paper evidence, deterministic application
recipes and the Caliper/network-profile helpers, see [DEMO_DAY.md](DEMO_DAY.md).

November 7 live results: [HTML report](reports/2026-11-07/report.html)
and [CSV](reports/2026-11-07/report.csv). The exploratory Go matrix
finished 12 cases: 11 passed; one missed two scheduling slots. All 2,398 submitted
transfers committed validly and all 2,400 final states matched. Network limits
were removed afterward. This is a fixed-load report, not maximum capacity.

For configurable 5/20/100-user bandwidth and latency experiments, see
[user comparison commands and metrics](USER_COMPARISON.md).

For maximum sustainable TPS across the four network profiles, see
[capacity search](CAPACITY.md). It ramps load, adjusts concurrency, refines the
boundary, and confirms the best candidate with three fresh repetitions.

Milestone A is committed locally as `76bdef93`. Milestone B adds five independent
signing identities and a scheduled 25-transfer run. Both use the prepared stock
Fabric 2.5.16 network.

**Milestone B passed November 3:** [first run](results/b-20261103T233548-9916/summary.json)
and [reproduction](results/b-20261103T233920-24769/summary.json) each had 25 valid
transfers, five per identity, 25 matching final states, and zero missed or
unresolved requests. Both used the same driver binary SHA-256. Evidence stays
local under the ignored `results/` directory.

## Milestone B: five users, 25 transfers

From workspace-root PowerShell, with the development container and existing
network running:

```powershell
wsl -d Ubuntu -- bash repos/fabric-samples/benchmarks/exchange/scripts/run-pilot.sh
```

If resuming after a restart, first run `docker compose -f compose.dev.yaml up -d`
and `wsl -d Ubuntu -- bash scripts/resume-milestone-a.sh` from that same directory.
These reuse existing identities and ledger volumes. The workspace helpers and
container configuration live outside the `fabric-samples` Git repository.

The driver verifies five distinct certificate fingerprints and their matching
private keys, then opens one Gateway per identity on a shared gRPC connection.
Each identity creates and checks five independent assets before measurement.
Slot `k` uses User `(k % 5) + 1` and asset index `k / 5`, transferring to the next
owner label (User5 wraps to User1). The recipient does not countersign.

The schedule starts one transfer every five seconds for a fixed 125-second
window: 0.2 offered TPS in total, maximum one request in flight, no write retries.
Busy slots are missed instead of queued. An unresolved submission prevents
further writes; retained commit objects can be queried again during a drain
bounded at 60 seconds after the measurement window. A submit error without a
commit object remains unresolved. Every final asset field is checked after
measurement; state alone never establishes transaction history.

The run reserves a fresh evidence namespace and saves:

- `manifest.json`, source snapshot/hashes, build info, image IDs/digests, container
  limits, deployed policy, and actual channel batching configuration.
- `setup.jsonl`, `attempts.jsonl`, `commits.jsonl`, `missed.jsonl`, `state.jsonl`,
  and measurement/drain boundaries in `timing.json`.
- `summary.json`, independently recomputed by `analysis/reconcile.py`.

Recompute a saved run from Ubuntu or any Python 3 environment:

```bash
cd repos/fabric-samples/benchmarks/exchange
python3 analysis/reconcile.py results/<run-id>
```

The reconciler checks `scheduled = attempts + missed` and
`attempts = valid + invalid + not_submitted + unresolved`, joins identity and
transaction IDs, and derives expected state from final commit categories.
Acceptance requires 25 valid transfers, five per signing identity, and all 25
states matching. Query failures stay separate from commit failures. Client
completion observations define the reported window TPS; they are not exact
ledger commit times. Latency uses nearest-rank p50/p95, with sample count and
reconciled outcomes reported separately. This small pilot establishes workload
correctness, not stable performance or fair-exchange results.

Run the Go checks in `crypto-dev` with `go test -race ./...` and `go vet ./...`.
Run the reconciler checks from this directory with
`python3 -m unittest discover -s analysis -v`. They include the 10-attempt fixture
with seven valid, one invalid, one not submitted, and one unresolved outcome.

## Milestone A: prove one committed transfer

The pilot signs as Org1 User1, commits one setup `CreateAsset`, commits one
`TransferAsset`, then reads the asset through Org1's Gateway. It checks the ID,
owner (`User2`), color, size, and appraised value. Setup and transfer have separate
transaction IDs, validation codes, and block numbers in `smoke.json`.

This is the classical ECDSA/SHA-256 baseline. `Owner` is a string in the sample
contract; the transfer does not require User2's signature or prove fair exchange.
Five Org1 users are provisioned; smoke mode uses only User1.

## Run on the prepared network

From PowerShell at `C:\Users\nghkh\Modern Cryptography`, with Docker Desktop running:

```powershell
docker compose -f compose.dev.yaml up -d
wsl -d Ubuntu -- bash scripts/run-milestone-a.sh
```

The script first resumes the existing network through `resume-milestone-a.sh`,
using persistent configuration paths and the existing ledger volumes. It then
builds and runs the driver in `crypto-dev`, connecting to
`host.docker.internal:7051` with TLS server name `peer0.org1.example.com`.
Every invocation uses a new asset and writes to `results/a-<UTC time>-<random>/`.
Success requires both commits to be valid and the final state to match.
Results and the compiled binary are Git-ignored. Private keys stay in the
test-network's ignored generated identity directories.

`smoke.json` contains the proof; `manifest.json`, build information, source hashes,
local tracked diff, and container image IDs describe the run. Deployment logs,
the committed chaincode definition, image digests, and network config are under
`results/network-*/`. UTC folder dates can differ from the local Colorado date.
An uncertain commit outcome is a failure and retains its transaction ID for
investigation. The driver never retries a write automatically or overwrites an
existing evidence file. Reruns create new assets and keep previous results.

## First deployment on a fresh local environment

Ubuntu needs Bash, Docker access, Go, jq, curl, Git, and tar. From workspace-root
PowerShell, run:

```powershell
wsl -d Ubuntu -- bash scripts/prepare-milestone-a.sh
wsl -d Ubuntu -- bash scripts/start-milestone-a.sh
```

Preparation installs Fabric 2.5.16 Linux binaries if missing and creates
`/tmp/fabric-milestone-a`, a symlink to this checkout. The alias avoids spaces in
paths that upstream Bash scripts leave unquoted. Git attributes keep those
scripts in LF format. The alias is recreated after an Ubuntu restart if needed.

Startup refuses existing identities, named Fabric containers, or Fabric ledger
volumes. It generates five Org1 users, retains one peer per organization, creates
`mychannel`, and deploys `basic` with `AND('Org1MSP.peer','Org2MSP.peer')`.
Do not rerun startup on the prepared network. Inspect and preserve any existing
network before deciding how to recreate it.

The tested stock images are Fabric 2.5.16. Upstream Compose still references
mutable tags; use the recorded image digests when reproducing this environment
on another machine. No experimental PQ binaries are used in this milestone.

The direct driver command, inside `crypto-dev`, is:

```bash
cd /workspace/repos/fabric-samples/benchmarks/exchange
go run ./cmd/pilot -endpoint host.docker.internal:7051
```

Use `go run ./cmd/pilot -h` for explicit certificate/key paths, endpoint,
channel, chaincode, output, and run-ID options. From Ubuntu directly, the endpoint
is `localhost:7051`; run from this same benchmark directory for default paths.

## Integrated PQ & PaymentExchange Benchmark Suite

The integrated suite extends the classical pilot to compare 4 Fabric crypto
architectures (`baseline-classical`, `pq-unaggregated`, `pq-aggregated`,
`pq-aggregated-peer-registry`) × 4 applications (`asset-transfer`, `auction`,
`payment`, `fair-exchange`) × 4 network profiles (`HB-LL`, `LB-LL`, `HB-HL`,
`LB-HL`) × 3 user scales (`5`, `20`, `100` users):

- **Configuration & Planner/Runner**: `experiments/full-suite.json` and
  `analysis/full_suite.py` (`--plan`, `--write <dir>`, `--report <batch_dir>`,
  `--run --image <nettools-image>`). Unified reports (`unified-report.csv`,
  `unified-report.json`, `unified-report.md`, `report.html`) include bandwidth
  at fixed throughput (`client_gateway_total_mbps`, `kbps_per_valid_tps`),
  average block creation latency and block/tx byte sizes (`block_metrics`), and
  Go BCCSP microbenchmarks + 4-architecture block-space models (`microbench/out/`).
- **Executable Recipes**: `analysis/generate_workload.py` emits deterministic
  recipes for `asset-transfer`, `auction`, `payment` (`Pay`), `payment-channel`
  (`OpenChannel` -> `ClaimChannel` -> `CooperativeClose` with PayWord hash
  chains), and `fair-exchange` (`OpenOffer`->`AcceptOffer`,
  `OpenOffer`->`CancelOffer`, and HTLC `LockSwap`->`ClaimSwap`/`RefundSwap`).
- **Caliper Module**: `workloads/payment-exchange.js` implements Caliper 0.7.1
  `payment`, `payment-channel`, and `fair-exchange` modes with end-to-end
  latency tracking and final balance, receipt/channel/offer/swap, ownership, and
  `TotalSupply` verification (`node --test workloads/workload.test.js`).
- **PQ User Provisioning**: `scripts/extend-users.sh` accepts an optional
  `PublicKeyAlgorithm` (`--algorithm mldsa44`, etc.) and `--output <dir>` /
  `--dry-run` for provisioning PQ identities with the rebuilt `cryptogen`.
