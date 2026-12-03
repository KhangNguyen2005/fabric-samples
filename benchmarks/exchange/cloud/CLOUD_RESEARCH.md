# Cloud Environment Research & Sizing for Fabric PQ + Fair-Exchange Benchmarks

This guide evaluates cloud providers and VM topologies for running the integrated benchmark suite (`payment-exchange`, `asset-transfer-basic`, `auction`, `microbench`, `full_suite.py`, and `run_capacity.py`) in `repos/fabric-samples/benchmarks/exchange`.

---

## 1. Why Move Off a Laptop to Linux Cloud VMs

1. **No WSL2 / Docker Desktop virtualization tax:** `crypto-dev`, Fabric peers (`peer0.org1`, `peer0.org2`), `orderer`, chaincode containers, and `tc netem` run directly on a native Linux kernel with accurate packet timers and predictable `iperf3` calibration.
2. **CPU isolation for PQ & Labrador proofs:** ML-DSA/SLH-DSA verification and Labrador proof generation are CPU-intensive. Compute-optimized x86_64 instances (Intel Sapphire Rapids / Ice Lake with AVX2/AVX-512) avoid laptop thermal throttling.
3. **Scaling to 100+ users & high TPS:** `run_capacity.py` bisects offered load upward without an artificial TPS ceiling and creates thousands of setup assets per trial. A cloud VM gives dedicated cores, fast NVMe/EBS IOPS for LevelDB/CouchDB, and >= 30 GB free disk.

---

## 2. Cloud Provider Comparison (2026 Sizing & Rates)

| Option | Small Smoke/Pilot Tier | Large Single-Host Tier | Multi-Node Cluster Tier | Network / Egress & Notes |
|---|---|---|---|---|
| **CloudLab** (Utah / Clemson / Wisconsin) | 1x bare-metal node (free w/ academic project) | 1x bare-metal node (16–64 cores, 64–256 GB RAM) | 4–5 bare-metal nodes on 10–100 Gbps LAN | **Best for research:** `$0` academic cost, bare-metal, zero noisy neighbors, real kernel `tc netem` without hypervisor jitter. |
| **Chameleon Cloud** (CHI@UC / CHI@TACC) | 1x bare-metal or KVM node (free academic allocation) | 1x Skylake/Cascade/Ice Lake bare-metal node | 4–5 bare-metal nodes | `$0` academic cost; strong OpenStack/Ironic isolation for reproducible `tc` + `iperf3` experiments. |
| **AWS EC2** (`us-east-1` On-Demand) | `c7i.xlarge` (4 vCPU, 8 GiB, up to 12.5 Gbps) **~$0.178/hr** | `c7i.4xlarge` (16 vCPU, 32 GiB, up to 12.5 Gbps) **~$0.714/hr** or `c7i.8xlarge` (32 vCPU, 64 GiB) **~$1.428/hr** | 4–5x `c7i.2xlarge` (8 vCPU, 16 GiB, **~$0.357/hr each**) | Same-AZ private VPC traffic is `$0.00/GB`; cross-AZ traffic is `~$0.01/GB` each way. Use `gp3` EBS (3,000+ IOPS) for peer ledgers. |
| **GCP Compute Engine** | `c3-standard-4` (4 vCPU, 16 GiB, up to 23 Gbps) **~$0.201–$0.233/hr** or `n2-standard-4` **~$0.194/hr** | `c3-standard-16` (16 vCPU, 64 GiB) or `c3-highcpu-16` | 4–5x `c3-standard-4` / `c3-standard-8` | Same-zone internal VPC traffic is free; cross-zone/region egress is charged. Titanium/gVNIC gives high baseline PPS. |
| **Azure** (`East US` Linux) | `Standard_F4s_v2` (4 vCPU, 8 GiB, 10 Gbps) **~$0.169/hr** | `Standard_F16s_v2` (16 vCPU, 32 GiB, 14–16 Gbps) **~$0.677/hr** | 4–5x `Standard_F8s_v2` (8 vCPU, 16 GiB, **~$0.338/hr each**) | Enable **Accelerated Networking** on every NIC; use Premium SSD (`P10`/`P15`) for peer/orderer volumes. |

### Cost Estimate for Typical Runs
- **Small validation run** (`run-small-cloud.sh`, ~15–20 min on `c7i.xlarge` / `F4s_v2`): **~$0.06** total.
- **Full 192-case matrix** (`run-large-cloud.sh`, ~2–4 hours on `c7i.4xlarge`): **~$1.50 – $3.00** total (plus ~$1–$2 if running `run_capacity.py --run` bisection across all 4 profiles).

---

## 3. Recommended Topologies: Small vs. Large Scale

### Phase 1: Small Environment (`cloud/run-small-cloud.sh`)
- **Host:** 1x Ubuntu 22.04/24.04 LTS VM, **4 vCPU, 8–16 GiB RAM, 30 GB SSD** (e.g., AWS `c7i.xlarge`, GCP `c3-standard-4`, Azure `Standard_F4s_v2`, or 1 CloudLab node).
- **What runs:**
  - All offline unit tests (`payment-exchange`, `cmd/pilot`, `analysis`, `microbench`, `workloads`)
  - Live Fabric `test-network` (2 orgs, 2 peers, 1 Raft orderer) + `basic` + `paymentexchange`
  - `payment-exchange/smoke.sh --initialize`
  - Fast `full_suite.py` sanity subset (`experiments/cloud-small.json`, `baseline-classical`, `asset-transfer` + `payment` + `fair-exchange`, `HB-LL` and `LB-HL`, `5` users, `20` tx/case).
- **Goal:** Prove the cloud Docker/Fabric/`tc netem`/`iperf3` pipeline works end-to-end before paying for larger VMs or long runs.

### Phase 2: Large-Scale Environment (`cloud/run-large-cloud.sh`)
- **Option A — Single Large VM (Simplest, Fast):** 1x **16–32 vCPU, 32–64 GiB RAM, 80+ GB SSD** (`c7i.4xlarge` / `c7i.8xlarge` / `c3-standard-16` / CloudLab bare-metal).
  - Keeps `crypto-dev` (driver) + peers + orderer on one machine with enough cores so `pilot` never starves peers during 100-user or high-TPS capacity sweeps.
  - Uses `network_profile.py` to shape **Client <-> Org1 Gateway** (`HB-LL`, `LB-LL`, `HB-HL`, `LB-HL`).
- **Option B — Multi-VM Cluster (Best for Peer-to-Orderer / Multi-Peer WAN & Aggregation):**
  - **VM 1:** Load generator (`pilot` / Caliper + `iperf3` client)
  - **VM 2:** `peer0.org1.example.com` (+ Org1 chaincode)
  - **VM 3:** `peer0.org2.example.com` (+ Org2 chaincode)
  - **VM 4:** `orderer.example.com` (where Labrador aggregation runs in Sidd/Raj's branch)
  - Deploy across VMs via Docker Swarm / Kubernetes or Docker context TLS + `-endpoint <org1-peer-ip>:7051`, and place VMs in **different regions** (real WAN RTT) or apply port/subnet-filtered `tc netem` on a **dedicated experiment NIC** (never the SSH interface!).

---

## 4. Cloud Gotchas Specific to This Suite

1. **Never lock yourself out of SSH with `tc`:** `analysis/network_profile.py` only attaches its `prio`/`netem` filter inside **container network namespaces** (`crypto-dev` and `peer0.org1.example.com`) and filters only TCP ports `7051` and `5201`. Host SSH on port `22` is untouched.
2. **Sibling repo layout:** `benchmarks/exchange/go.mod` uses `replace github.com/hyperledger/fabric-lib-go => ../../../fabric-lib-go`. Always clone `fabric-lib-go` and `fabric-samples` side-by-side under `<work_dir>/repos/`.
3. **File descriptors & memory maps:** On Ubuntu cloud VMs running 100-user sweeps or CouchDB/LevelDB, set `ulimit -n 65536` (handled in `cloud-bootstrap.sh`).
4. **Always clean up / stop VMs:** Both `run-small-cloud.sh` and `run-large-cloud.sh` install an `EXIT` trap to clear `tc` shaping (`network_profile.py clear`), and stop/terminate the VM once results are tarred and downloaded.
