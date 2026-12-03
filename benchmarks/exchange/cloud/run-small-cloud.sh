#!/usr/bin/env bash
# Small-environment cloud sanity & pilot benchmark runner (target: 4 vCPU / 8-16 GiB Linux VM).
# Runs offline checks, deploys basic + paymentexchange on test-network, verifies smoke.sh,
# and executes a fast subset of full_suite.py (HB-LL & LB-HL, 5 users) with tc + iperf3 cleanup.
set -euo pipefail

CLOUD_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
BENCHMARK=$(cd "$CLOUD_DIR/.." && pwd -P)
SAMPLES=$(cd "$BENCHMARK/../.." && pwd -P)
WORKSPACE=$(cd "$SAMPLES/../.." && pwd -P)

CONFIG=${CONFIG:-$BENCHMARK/experiments/cloud-small.json}
USERS=${USERS:-5}
ARCHS=${ARCHS:-baseline-classical}
APPS=${APPS:-asset-transfer payment fair-exchange}
PROFILES=${PROFILES:-HB-LL LB-HL}
SKIP_NETWORK_UP=false
WITH_AUCTION=false
DRY_RUN=false
NETTOOLS_IMAGE=${NETTOOLS_IMAGE:-}

usage() {
  cat <<'EOF'
Usage: run-small-cloud.sh [options]
  --config <path>       Suite config JSON (default: experiments/cloud-small.json)
  --users <count>       User count for small run (default: 5)
  --arch <list>         Quoted space-separated architectures (default: "baseline-classical")
  --app <list>          Quoted space-separated apps (default: "asset-transfer payment fair-exchange")
  --profile <list>      Quoted space-separated profiles (default: "HB-LL LB-HL")
  --image <sha256:...>  Immutable network-tools image ID (auto-detected if cloud-env.json or local tag exists)
  --skip-network-up     Reuse an already-running test-network + deployed chaincode
  --with-auction        Also deploy auction chaincode and include auction in default apps
  --dry-run             Print planned stages and validate offline plans without Docker/network changes
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG=$2; shift 2 ;;
    --users) USERS=$2; shift 2 ;;
    --arch) ARCHS=$2; shift 2 ;;
    --app) APPS=$2; shift 2 ;;
    --profile) PROFILES=$2; shift 2 ;;
    --image) NETTOOLS_IMAGE=$2; shift 2 ;;
    --skip-network-up) SKIP_NETWORK_UP=true; shift ;;
    --with-auction) WITH_AUCTION=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if $WITH_AUCTION && [[ "$APPS" == "asset-transfer payment fair-exchange" ]]; then
  APPS="asset-transfer auction payment fair-exchange"
fi

BATCH_ID="cloud-small-$(date -u +%Y%m%dT%H%M%S)"
OUT_DIR="$BENCHMARK/results/$BATCH_ID"

echo "==> Small Cloud Benchmark Plan (batch=$BATCH_ID, users=$USERS, archs=$ARCHS, apps=$APPS, profiles=$PROFILES)"

# Stage 1: Always run fast offline validation first.
(cd "$SAMPLES/payment-exchange" && bash -n smoke.sh && npm test)
(cd "$BENCHMARK" && python3 -B -m unittest discover -s analysis -v)
(cd "$BENCHMARK" && python3 -B -m unittest discover -s microbench -v)
(cd "$BENCHMARK" && CGO_ENABLED=0 go test -count=1 ./...)
python3 -B "$BENCHMARK/analysis/full_suite.py" \
  --config "$CONFIG" \
  --batch-id "$BATCH_ID" \
  --arch $ARCHS \
  --app $APPS \
  --profile $PROFILES \
  --users "$USERS" \
  --plan

if $DRY_RUN; then
  echo "[dry-run] Offline tests and plan validated. Skipping Docker, network deployment, and live transactions."
  exit 0
fi

# Resolve immutable tools image ID.
if [[ -z "$NETTOOLS_IMAGE" ]]; then
  if [[ -f "$CLOUD_DIR/cloud-env.json" ]]; then
    NETTOOLS_IMAGE=$(jq -r '.nettools_image // empty' "$CLOUD_DIR/cloud-env.json")
  fi
  if [[ -z "$NETTOOLS_IMAGE" ]] && docker image inspect fabric-benchmark-nettools:local >/dev/null 2>&1; then
    NETTOOLS_IMAGE=$(docker image inspect fabric-benchmark-nettools:local --format '{{.Id}}')
  fi
fi
[[ -n "$NETTOOLS_IMAGE" ]] || { echo "Missing --image and fabric-benchmark-nettools:local. Run cloud-bootstrap.sh first." >&2; exit 1; }

cleanup() {
  echo "==> Cleaning up tc shaping and sidecar calibration containers"
  python3 -B "$BENCHMARK/analysis/network_profile.py" clear \
    --image "$NETTOOLS_IMAGE" --client crypto-dev --interface auto --apply >/dev/null 2>&1 || true
  docker rm -f fabric-iperf-server >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Stage 2: Bring up test-network & deploy chaincodes if requested.
if ! $SKIP_NETWORK_UP; then
  (
    cd "$SAMPLES/test-network"
    ./network.sh down || true
    ./network.sh up createChannel -c mychannel
    ./network.sh deployCC -c mychannel -ccn basic \
      -ccp ../asset-transfer-basic/chaincode-go -ccl go \
      -ccep "AND('Org1MSP.peer','Org2MSP.peer')"
    bash ../payment-exchange/deploy.sh mychannel
    bash ../payment-exchange/smoke.sh --initialize
    if $WITH_AUCTION && [[ -d "$WORKSPACE/references/fabric-auction-simple/auction-chaincode" ]]; then
      ./network.sh deployCC -c mychannel -ccn auction \
        -ccp "$WORKSPACE/references/fabric-auction-simple/auction-chaincode" -ccl go
    fi
  )
fi

# Stage 3: Ensure requested user count exists & crypto-dev is on fabric_test + built pilot.
bash "$BENCHMARK/scripts/extend-users.sh" --count "$USERS"
docker start crypto-dev >/dev/null
docker network connect fabric_test crypto-dev >/dev/null 2>&1 || true
docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange crypto-dev \
  go build -buildvcs=false -o pilot ./cmd/pilot

# Stage 4: Run host microbenchmarks so unified report includes local cloud hardware timings.
python3 -B "$BENCHMARK/microbench/run_microbench.py" --go-bench --duration-ms 150 --benchtime 200ms

# Stage 5: Start iperf3 server in peer0.org1 namespace and verify unshaped baseline.
docker rm -f fabric-iperf-server >/dev/null 2>&1 || true
docker run -d --name fabric-iperf-server --network container:peer0.org1.example.com \
  --entrypoint iperf3 "$NETTOOLS_IMAGE" -s >/dev/null
sleep 1
docker run --rm --network container:crypto-dev --entrypoint iperf3 "$NETTOOLS_IMAGE" \
  -c peer0.org1.example.com -t 3 -J > /tmp/"${BATCH_ID}-iperf-baseline.json" || true

# Stage 6: Execute small cloud suite and report results.
python3 -B "$BENCHMARK/analysis/full_suite.py" \
  --config "$CONFIG" \
  --batch-id "$BATCH_ID" \
  --arch $ARCHS \
  --app $APPS \
  --profile $PROFILES \
  --users "$USERS" \
  --client crypto-dev \
  --image "$NETTOOLS_IMAGE" \
  --run

mkdir -p "$OUT_DIR/calibration"
mv -f /tmp/"${BATCH_ID}-iperf-baseline.json" "$OUT_DIR/calibration/unshaped.json" 2>/dev/null || true

echo "==> Small cloud run complete:"
echo "    HTML Report: $OUT_DIR/report.html"
echo "    CSV Report : $OUT_DIR/unified-report.csv"
echo "    MD Report  : $OUT_DIR/unified-report.md"
