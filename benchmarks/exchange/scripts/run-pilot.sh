#!/usr/bin/env bash
# Run against the prepared local test network. Never recreate identities or ledgers.
set -euo pipefail
benchmark=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
samples=$(cd "$benchmark/../.." && pwd -P)
workspace=$(cd "$samples/../.." && pwd -P)
run_id=${1:-b-$(date -u +%Y%m%dT%H%M%S)-${RANDOM}}
if [[ ! "$run_id" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
  echo 'Run ID must be one safe filename component.' >&2; exit 1
fi
result="$benchmark/results/$run_id"
# Reserve the whole run before any build or ledger operation.
mkdir "$result"
cd "$benchmark"
docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange crypto-dev \
  go build -buildvcs=false -o pilot ./cmd/pilot
docker exec crypto-dev go version > "$result/client-go-version.txt"
docker exec crypto-dev go version -m /workspace/repos/fabric-samples/benchmarks/exchange/pilot > "$result/client-build.txt"
git -c safe.directory="$samples" -C "$samples" rev-parse HEAD > "$result/source-commit.txt"
git -c safe.directory="$samples" -C "$samples" diff HEAD -- benchmarks/exchange test-network/organizations/cryptogen/crypto-config-org1.yaml > "$result/tracked-source.diff"
mkdir "$result/source"
cp -r cmd scripts go.mod go.sum README.md "$result/source/"
mkdir "$result/source/analysis"
cp analysis/*.py "$result/source/analysis/"
find "$result/source" -type f -print0 | sort -z | xargs -0 sha256sum > "$result/source-sha256sums.txt"
sha256sum pilot > "$result/binary-sha256.txt"
docker info --format '{{json .}}' | jq '{ServerVersion,OSType,OperatingSystem,Architecture,NCPU,MemTotal,KernelVersion}' > "$result/docker-host.json"
docker inspect crypto-dev orderer.example.com peer0.org1.example.com peer0.org2.example.com \
  --format '{{.Name}} {{.Config.Image}} {{.Image}} limits={{.HostConfig.Memory}}/{{.HostConfig.NanoCpus}}' > "$result/containers.txt"
for container in crypto-dev orderer.example.com peer0.org1.example.com peer0.org2.example.com; do
  image=$(docker inspect "$container" --format '{{.Image}}')
  docker image inspect "$image" --format '{{.Id}} {{json .RepoDigests}}'
done > "$result/images.txt"
bash "$workspace/scripts/record-milestone-a.sh" "$result/network"
# Query the actual committed channel configuration, beyond the source template.
(
  cd /tmp/fabric-milestone-a/test-network
  export PATH="$PWD/../bin:$PATH" FABRIC_CFG_PATH="$PWD/../config" OVERRIDE_ORG="" VERBOSE=false
  source scripts/envVar.sh
  setGlobals 1
  peer channel fetch config "$result/network/channel-config.pb" -c mychannel \
    -o localhost:7050 --ordererTLSHostnameOverride orderer.example.com --tls \
    --cafile "$PWD/organizations/ordererOrganizations/example.com/orderers/orderer.example.com/tls/ca.crt"
  configtxlator proto_decode --input "$result/network/channel-config.pb" --type common.Block \
    --output "$result/network/channel-config.json"
)
jq '.data.data[0].payload.data.config.channel_group.groups.Orderer.values | {BatchSize, BatchTimeout, ConsensusType}' \
  "$result/network/channel-config.json" > "$result/block-settings.json"
printf '%s\n' "bash benchmarks/exchange/scripts/run-pilot.sh $run_id" > "$result/command.txt"
printf '%s\n' 'From workspace-root PowerShell:' \
  'wsl -d Ubuntu -- bash repos/fabric-samples/benchmarks/exchange/scripts/run-pilot.sh' \
  'The default run ID creates fresh assets. Omit this evidence run ID on reproduction.' > "$result/reproduce.md"
set +e
docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange crypto-dev \
  ./pilot -mode pilot -endpoint host.docker.internal:7051 -run-id "$run_id" 2>&1 | tee "$result/pilot.log"
driver_status=${PIPESTATUS[0]}
set -e
python3 "$benchmark/analysis/reconcile.py" "$result" | tee "$result/reconciliation.log"
if (( driver_status != 0 )); then exit "$driver_status"; fi
echo "Milestone B evidence: $result"
