# Milestone A: prove one committed transfer

The pilot signs as Org1 User1, commits one setup `CreateAsset`, commits one
`TransferAsset`, then reads the asset through Org1's Gateway. It checks the ID,
owner (`User2`), color, size, and appraised value. Setup and transfer have separate
transaction IDs, validation codes, and block numbers in `smoke.json`.

This is the classical ECDSA/SHA-256 baseline. `Owner` is a string in the sample
contract; the transfer does not require User2's signature or prove fair exchange.
Five Org1 users are provisioned for the next milestone; this pilot uses only User1.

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
