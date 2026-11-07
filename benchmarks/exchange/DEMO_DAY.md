# Benchmark parameters for demo day

Checked November 7, 2026. The tables below define proposed experiments, not measured capacity. Application scope: asset transfer, auction, payment and fair exchange. Payment and fair exchange remain specifications, as requested. Party counts mean distinct application identities; workers, peers and organizations are separate counts.

## Network cases

Use a 2 x 2 design to distinguish bandwidth cost from communication delay. These numeric levels are engineering starting points, not values prescribed by the papers.

| Case | Bandwidth cap in each direction | Added delay in each direction | Added round-trip delay | Test question |
|---|---:|---:|---:|---|
| HB-LL: high bandwidth, low latency | 1,000 Mbit/s | 1 ms | About 2 ms | Reference with modest added delay |
| LB-LL: low bandwidth, low latency | 10 Mbit/s | 1 ms | About 2 ms | Does message volume limit performance? |
| HB-HL: high bandwidth, high latency | 1,000 Mbit/s | 50 ms | About 100 ms | Does waiting for dependent messages dominate? |
| LB-HL: low bandwidth, high latency | 10 Mbit/s | 50 ms | About 100 ms | What happens when both constraints apply? |
| Unshaped calibration | None | None | Measured baseline | What can this machine actually deliver? |

Total observed RTT also includes baseline delay, serialization and queueing. A 1,000 Mbit/s cap does not establish 1 Gbit/s achievable bandwidth. If the machine cannot clearly separate the bandwidth levels, lower the high level and record the actual values before comparing cases.

First shape **client <-> Org1 Gateway** only, using filtered egress at both ends. Keep peer/orderer traffic unchanged. The helper filters IPv4 TCP service port 7051 and calibration port 5201; ICMP is deliberately unshaped. Verify interfaces/routes first, use the same path for calibration and workload, and run only one generator. The helper uses a 1,000-packet queue; record drops/backlog because queueing can add substantial delay. A later, separate experiment can shape identified peer/orderer links; it is not implemented by this helper.

Before each network case, save unshaped/shaped TCP RTT, forward and reverse `iperf3 -J` results, and `tc -s qdisc`/filter counters. TCP RTT can be sampled with `ss -ti` in the client namespace during port-5201 calibration; ordinary ping only measures the unshaped baseline here. Check that filter counters increase. Stop calibration traffic before benchmarking. Repeat calibration after changing profiles. Netem models added delay/rate but has TCP/timer limitations; use measured link behavior when interpreting results. [iproute2 netem source](https://github.com/iproute2/iproute2/blob/main/man/man8/tc-netem.8), [iperf3 manual](https://software.es.net/iperf/invoking.html).

## Application scale and workload cases

There is no paper-supported universal minimum for a "proper" benchmark. The correctness minimum exercises roles; the scale ladder tests sensitivity. Whether it is enough depends on throughput variation, generator capacity, contention and the deployment being modeled. Keep the current two organizations, two peers, one orderer and deployed endorsement policy fixed for initial comparisons. A one-orderer test is a performance pilot and does not test Raft fault tolerance.

| Application | Correctness minimum | Proposed small / medium / large scale | Generated work and state dependencies | Success evidence | Implementation status |
|---|---|---|---|---|---|
| Asset transfer | 2 role labels; sample requires only sender signature | 5 / 20 / 100 signing users | Pre-create independent assets; one `TransferAsset` per asset; `ReadAsset` afterward | Valid commit plus all expected asset fields; actual signer coverage | Existing Go driver; new Caliper workload/config generator |
| Sealed-bid auction | 1 seller + 2 bidders = 3 identities | 1 seller + 5 / 20 / 100 bidders = 6 / 21 / 101 identities per auction | `CreateAuction`; each bidder `CreateBid` then `SubmitBid`; seller `CloseAuction`; each `RevealBid`; seller `EndAuction`; query result | Every write valid; ended state; highest valid revealed bid wins at expected price | Deterministic recipes and sequential lifecycle executor; adapter identity provisioning/deployment still needed |
| Payment | 1 payer + 1 payee = 2 identities | 5 / 20 / 100 pairs = 10 / 40 / 200 identities | Fund balances outside timing; transfer fixed integer amount; check both balances and supply | Debit equals credit; supply conserved; duplicates/replays rejected per selected contract | Specification and recipes only; contract unselected |
| Fair exchange | 2 counterparties; add an arbiter only if protocol requires one | 5 / 20 / 100 pairs = 10 / 40 / 200 identities; arbiter count separate | Prepare/lock, counterparty action, complete; separately exercise timeout/refund branches | Protocol-specific fairness invariant; both obtain agreed outputs or recover according to protocol; no double settlement | Specification and recipes only; protocol unselected |

Auction identity count and market concurrency are different axes. First keep **5 bidders per auction** and test **1 / 5 / 20 independent auctions** with disjoint participant groups (6 / 30 / 120 identities), isolating workflow concurrency. Then hold concurrent auctions at one and vary bidders 5 / 20 / 100, isolating fan-in. The recipe generator's `--parties` counts identities in one auction; it rotates seller role across recipes. Generate one recipe per disjoint group/namespace when testing disjoint markets. Hold bidder organization distribution fixed; adding a bidder organization can change state-based endorsement requirements. [Pinned auction contract](https://github.com/raja-vardhan/fabric-auction-simple/blob/c7d852ad568669ea82331636888724774ff5fc76/auction-chaincode/contract/auction-contract.go).

For B bidders, the inspected auction has **3B + 3 committed writes** per completed auction, plus queries: create auction, B private bids, B public submissions, close, B reveals, end. With 5 bidders that is 18 writes. Thus one completed auction/second requires at least 18 successful writes/second; submitted bids/second alone does not establish auction completion throughput. The executor preserves identical transient bid bytes for create/reveal and retains returned bid transaction IDs. Use actual `GetSubmittingClientIdentity` results, not `UserN` labels, as bidder IDs.

Payment/fair-exchange recipes intentionally contain symbolic steps, not invented chaincode function names. Funding amount, balances, signature roles, timeout units, abort/refund rules and exact write count must come from the selected contract before executing them. Asset transfer's unauthenticated Owner string and auction settlement do not implement payment or fair exchange.

## Load, timing and controls

| Parameter | Initial case values | Why / interpretation |
|---|---|---|
| Fixed aggregate load | 5 TPS with 5, 20, 100 users | Isolate user population while keeping offered work constant |
| Fixed per-user load | 0.2 TPS/user -> 1, 4, 20 TPS | Model demand growth with more users; changes population and demand |
| Capacity sweep | 10, 25, 50, 100 aggregate TPS at 100 users | Locate saturation; refine around the knee rather than asserting a maximum |
| Warm-up / measurement | Nominal 30 s / 120 s | Separate warm-up observations from measured observations |
| Repetitions | 3 initially; increase if run variation remains material | Report each run and median/range; three is a pilot, not a statistical guarantee |
| Worker processes | 5 for all generated asset cases | User counts divide evenly; each worker rotates its own equally sized identity subset |
| Asset keys | One per attempt; fresh suite/phase namespace | Avoid accidental write conflicts; no namespace reuse |
| Payload | Fixed blue/size=1/value=100 fields | Hold application payload constant; this is not total wire size |
| Retry policy | No automatic write retries | Preserve original offered load; uncertain submissions require reconciliation |
| Network faults | Zero configured random loss/jitter | Initial experiment isolates rate and delay; queue drops still possible |
| State contention extension | Disjoint state, then separately 10% / 50% requests on a hot key/account/auction | Proposed extension; do not mix conflict invalidations into independent-state crypto comparison |
| Crypto comparison | Classical baseline first | Custom PQ client/connector path needs a valid-commit correctness check before comparison |

The generated Caliper rounds use `txNumber = target TPS x nominal seconds`. This gives equal scheduled sample counts across network cases at a given load and avoids asset-pool overruns. **Actual elapsed time may exceed 120 s** when overloaded: record it; do not divide all successes by 120 and call that sustained TPS. Initialization creates the independent assets outside the timed round; final queries also run outside timing. Warm-up and measurement each have their own setup/assets. This does not promise continuous steady load across the phase boundary. Discard unstable runs or extend warm-up when required.

The Caliper asset suite contains **120 cases**: (3 populations x 2 load models + 4 capacity rates) x 4 network profiles x 3 repeats. Nominal warm-up plus measurement is **5 hours**, before setup, drain and final queries. Run a single case first for correctness, then a small comparison subset; the planner never starts this sweep automatically. The existing Go suite retains its previous settings and semantics.

Caliper fixed-rate TPS is cumulative across workers. Its fixed-rate controller may catch up after delay; it does not implement the existing Go driver's missed-slot/no-catch-up policy. Treat generator type and actual send timing as experimental controls. Verify the generator can maintain demand before attributing a plateau to Fabric. [Caliper fixed-rate controller](https://github.com/hyperledger-caliper/caliper/blob/9312ac98cd9486ced09c3128c9ef81e67f53e779/packages/caliper-core/lib/worker/rate-control/fixedRate.js), [benchmark config](https://hyperledger-caliper.github.io/caliper/0.7.1/concepts/bench-config/).

## What the five papers contribute

| Source and inspected section | Relevant evidence | Design decision here | Boundary |
|---|---|---|---|
| [What Blocks My Blockchain's Throughput?](https://arxiv.org/html/2404.02930v1), section 3 and Fabric analysis | Increase offered load, compare requests with successful responses, inspect CPU/network/storage to locate bottlenecks | Separate scale and load sweeps; report resource evidence around saturation | Its setup does not prescribe our WAN levels or minimum user count |
| [PQFabric](https://arxiv.org/pdf/2010.06571), section V | 20,000 accounts, 10,000 transfers, disjoint account pairs, block size 100; peer block-processing timing | Independent-state baseline; explicitly define measurement boundary and object sizes | Accounts are not 20,000 simultaneous signers; older hybrid integration and peer timing differ from our client measurements |
| [Assessing the Impact of Post-Quantum Digital Signature Algorithms on Blockchains](https://arxiv.org/html/2510.09271v1), III and IV-C/D | Microbenchmarks feed Bitcoin/Ethereum simulation; key/signature sizes omitted from evaluation | Keep sign/verify timing separate; measure actual serialized/network bytes in later PQ comparison | Simulated results are not Fabric TPS or network measurements |
| [Optimizing Validation Phase of Hyperledger Fabric](https://arxiv.org/pdf/1907.08367), II-C and III | Break validation into VSCC, state reads, MVCC, ledger writes, state writes and other costs; repeat experiments | Diagnose validation/storage separately; repeat runs and fix database/batching configuration | Old Fabric v1.1 speedups and historical Caliper issues are not claims about 0.7.1 |
| [Post-Quantum Blockchains with Agility in Mind](https://link.springer.com/chapter/10.1007/978-3-032-28946-9_10), 6.3 | Under sustained load, larger signatures can cause block-size/propagation limits | Cross bandwidth and latency; retain transaction/block sizes and batching configuration | EVM transaction formats and gas rules do not transfer directly to Fabric |

## Measurements to put beside the parameter table

| Metric | Definition / evidence |
|---|---|
| Offered / actual load | Target schedule versus actual requests started per second; verify all intended signers acted |
| Successful committed throughput | Original valid commit observations in a fixed stated window / window seconds; drained completions separate |
| Batch completion rate | Valid completions / actual elapsed run-plus-drain seconds; label separately from window throughput |
| Latency | Client operation start to observed valid commit; p50/p95/p99 with sample count; no stable p99 claim from tiny samples |
| End-to-end workflow progress | Verified complete auctions/payments/exchanges per second and start-to-final-write completion latency |
| Failure categories | Valid, invalid with validation code where available, rejected before submission, unresolved, generator omissions; never count a timeout as proven invalid |
| Resources / bytes | Per-role CPU/RAM/disk/network, queue counters; actual wire/message measurement layer identified |
| Correctness | Final expected state and valid commit evidence; state alone cannot prove transaction history |

The new Caliper module saves per-worker JSONL with signer, asset, transaction ID, local elapsed latency, outcome and final-state checks. The pinned PeerGateway connector waits for commit status on success but collapses different failures into a failed TxStatus; this module labels those **failed-or-unresolved**, stops further submissions and fails acceptance. Detailed failure diagnosis/reconciliation needs connector logs or ledger queries. It does not invent validation codes, expose server-stage timings, or measure transport bytes. Use the existing Go evidence/reconciler for its richer transfer diagnostics. [Pinned connector](https://github.com/hyperledger-caliper/caliper/blob/9312ac98cd9486ced09c3128c9ef81e67f53e779/packages/caliper-fabric/lib/connector-versions/peer-gateway/PeerGateway.js).

Record exact source revisions, installed package lock, image digests, host CPU/RAM, limits, database, endorsement policy, channel batching and ledger starting size with every real run. Fresh asset namespaces avoid key collisions but do not reset ledger history. For repeatable capacity claims use matched isolated snapshots, or disclose history growth and randomized run order.

## Offline preparation and execution

From workspace-root PowerShell, these commands only generate/inspect files:

```powershell
wsl -d Ubuntu -- bash -lc 'cd "repos/fabric-samples/benchmarks/exchange" && python3 analysis/demo_plan.py'
wsl -d Ubuntu -- bash -lc 'cd "repos/fabric-samples/benchmarks/exchange" && python3 analysis/demo_plan.py --suite demo-day-01 --write results/demo-day-01-configs'
wsl -d Ubuntu -- bash -lc 'cd "repos/fabric-samples/benchmarks/exchange" && python3 analysis/generate_workload.py auction --parties 6 --namespace auction-demo-01 --output results/auction-demo-01.jsonl'
```

Use a new suite/namespace each time. The planner refuses an existing output directory; workloads reserve new evidence files. Recipes are deterministic for the same seed/namespace. Payment/fair-exchange recipes use pair counts; pass `--parties 10`, `40` or `200`.

For a real Caliper run, use Linux in the same client network namespace you shape. Provision the required existing-network users first with `scripts/extend-users.sh 100`; inspect its effect before changing identity material. Install Caliper CLI **0.7.1** and bind **fabric:fabric-gateway** in a separate local tool directory; preserve the generated npm lockfile. Use the declared Node >=22 / npm >=11.5.1 requirements. The reference repo stays unchanged. A Node classical signer is not evidence of our Go PQ path. From the benchmark directory in that Linux environment:

```bash
mkdir -p results/caliper-tool
cd results/caliper-tool
npm init -y
npm install --save-exact @hyperledger/caliper-cli@0.7.1
npx caliper bind --caliper-bind-sut fabric:fabric-gateway
cd ../..
export PATH="$PWD/results/caliper-tool/node_modules/.bin:$PATH"
```

From the benchmark directory inside that client environment, create network configuration referring to its local existing key paths (no private contents are copied):

```bash
python3 analysis/caliper_network.py \
  --users-dir ../../test-network/organizations/peerOrganizations/org1.example.com/users \
  --tls ../../test-network/organizations/peerOrganizations/org1.example.com/peers/peer0.org1.example.com/tls/ca.crt \
  --output results/demo-network.json
```

The default endpoint is `peer0.org1.example.com:7051`; join the client container to the Fabric Docker network if needed, and verify DNS/routing/TLS. Direct Linux/WSL execution instead uses `--endpoint localhost:7051`, but the Docker-client shaping helper would then not cover that client. The helper does not connect networks or install tools automatically.

With an installed pinned CLI on PATH, run one selected generated config:

```bash
caliper launch manager --caliper-workspace . \
  --caliper-benchconfig results/demo-day-01-configs/HB-LL-fixed-total-u0005-t5-r01.json \
  --caliper-networkconfig results/demo-network.json \
  --caliper-report-path results/demo-day-01/HB-LL-fixed-total-u0005-t5-r01/report.html
```

Network control is separate and defaults to printing commands. Supply a real digest-pinned Linux image containing `tc`, `iperf3`, `ss` and `ping`; no image digest is invented here:

```bash
python3 analysis/network_profile.py HB-LL --image "$NETTOOLS_IMAGE"
python3 analysis/network_profile.py HB-LL --image "$NETTOOLS_IMAGE" --apply
# Calibrate both directions; then run the selected case in crypto-dev.
python3 analysis/network_profile.py clear --image "$NETTOOLS_IMAGE" --apply
```

`--apply` inspects both namespace owners first, refuses host-network containers/unrelated root qdiscs, and rolls back a partially installed profile. Clear between profiles and on interruption. Check `eth0` is the service route on both containers. Scope is all IPv4 TCP traffic on ports 7051/5201 in those namespaces; other clients using those ports would also be affected. Use an isolated benchmark deployment. This is not an unattended runner: calibration, evidence capture and case selection remain explicit.

Auction execution uses `workloads/auction-lifecycle.js::runAuction(adapter, recipe, identities, config, record)`. It accepts a Fabric adapter with Caliper's `sendRequests` semantics, a generated recipe, an identity map (`UserN -> {mspId, clientId}`), channel/contract IDs and an evidence sink. It serializes dependent phases and verifies the winner. It is a correctness executor, not an integrated rate-controlled Caliper benchmark. Integrate a workflow scheduler or separate phase-level Caliper rounds before reporting auction capacity; account for all 3B+3 writes and distinguish workflow rate from request TPS.

Offline verification:

```bash
python3 -B -m unittest discover -s analysis -v
node --test workloads/workload.test.js
```

These checks validate plans, namespace/identity partitioning, state verification, stop-on-failure behavior and auction dependencies against mock adapters. They do not establish live Fabric/Caliper compatibility, effective shaping, bandwidth, auction deployment or measured capacity. The initial implementation was offline; live execution is a separate step below.

## Exploratory live report

`experiments/demo-live.json` defines a shorter Go-driver matrix: four network profiles x 5/20/100 signing users, one repetition, 200 independent transfers per case at 5 aggregate TPS (40 seconds of scheduling). A separate 25-transfer warm-up precedes each profile. This controls scheduled count and duration across populations. It is separate from the full 120-case Caliper plan and does not measure maximum throughput.

`analysis/run_live_demo.py` runs those cases on a prepared network with an isolated `fabric-benchmark-client` container on `fabric_test`, an `iperf3` server sharing the Org1 peer namespace on port 5201, and the existing Go pilot binary. It records bidirectional bandwidth calibration, TCP_INFO RTT, qdisc/filter counters, container resource samples, channel batching, commits and final states. It stops on failed reconciliation, updates a standalone HTML/CSV report after each case, and removes shaping in a `finally` block. Runtime manifests now record the declared externally applied profile; independent qdisc evidence verifies it.

The local tools image can be built using `scripts/network-tools.Dockerfile`. Resolve and record its immutable local image ID with `docker image inspect`; the shaping helper accepts that ID or a registry digest. Preparation must provision users, build/test the Go driver, mount this workspace in the isolated client and start the calibration server before this command. The tools image contains no test identity material; identities remain in the mounted, ignored test-network directories.

```powershell
# From the workspace root, with the prepared containers running:
wsl -d Ubuntu -- python3 -B repos/fabric-samples/benchmarks/exchange/analysis/run_live_demo.py --image <immutable-tools-image-id>

# Regenerate a saved report without submitting transactions:
wsl -d Ubuntu -- python3 -B repos/fabric-samples/benchmarks/exchange/analysis/live_report.py repos/fabric-samples/benchmarks/exchange/results/<live-batch-id>
```

Each batch saves `report.html`, `report.csv`, `report.json`, `live-plan.json`, source and binary hashes, calibration, per-case raw evidence and `cleanup.json`. Verify `shaping_removed: true` after a completed or interrupted run. Stop the dedicated calibration server/client containers after collecting results; retain the Fabric ledger and original development container.
