#!/usr/bin/env bash
# Large-scale cloud benchmark runner (target: 16-32 vCPU / 32-64 GiB Linux VM or multi-node Fabric).
# Runs native host PQ microbenchmarks, provisions up to 100+ users (classical or PQ cryptogen),
# executes full_suite.py across architectures/apps/profiles/scales, optionally runs capacity search,
# and packages a sanitized results tarball (without private keys) for team sharing.
set -euo pipefail

CLOUD_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
BENCHMARK=$(cd "$CLOUD_DIR/.." && pwd -P)
SAMPLES=$(cd "$BENCHMARK/../.." && pwd -P)
WORKSPACE=$(cd "$SAMPLES/../.." && pwd -P)

CONFIG=${CONFIG:-$BENCHMARK/experiments/cloud-large.json}
CAPACITY_CONFIG=${CAPACITY_CONFIG:-$BENCHMARK/experiments/capacity.json}
ARCHS=${ARCHS:-"baseline-classical pq-unaggregated pq-aggregated pq-aggregated-peer-registry"}
APPS=${APPS:-"asset-transfer payment fair-exchange"}
PROFILES=${PROFILES:-"HB-LL LB-LL HB-HL LB-HL"}
USERS_LIST=${USERS_LIST:-"5 20 100"}
CRYPTOGEN_ALGO=${CRYPTOGEN_ALGO:-ecdsa}
SIGNATURE_SCHEME=${SIGNATURE_SCHEME:-}
CLIENT_CONTAINER=${CLIENT_CONTAINER:-crypto-dev}
PEER_CONTAINER=${PEER_CONTAINER:-peer0.org1.example.com}
NETTOOLS_IMAGE=${NETTOOLS_IMAGE:-}
WITH_AUCTION=false
WITH_CAPACITY=false
SKIP_NETWORK_SETUP=false
ARCHIVE_OUT=""
DRY_RUN=false

usage() {
  cat <<'EOF'
Usage: run-large-cloud.sh [options]
  --config <path>            Suite config JSON (default: experiments/cloud-large.json)
  --capacity-config <path>   Capacity config JSON (default: experiments/capacity.json)
  --arch "<list>"            Space-separated architectures (default: all 4 architectures)
  --app "<list>"             Space-separated apps (default: "asset-transfer payment fair-exchange")
  --profile "<list>"         Space-separated profiles (default: "HB-LL LB-LL HB-HL LB-HL")
  --users "<list>"           Space-separated user counts (default: "5 20 100")
  --cryptogen-algo <algo>    cryptogen algorithm for extend-users.sh (default: ecdsa; e.g. mldsa44)
  --signature-scheme <name>  Optional -signature-scheme override passed to full_suite.py
  --client <container>       Client container name (default: crypto-dev)
  --peer <container>         Gateway peer container for iperf3/tc (default: peer0.org1.example.com)
  --image <sha256:...>       Immutable network-tools image ID
  --with-auction             Deploy auction chaincode and include auction in default apps
  --with-capacity            Also run analysis/run_capacity.py --run after full_suite.py
  --skip-network-setup       Skip network bring-up/chaincode deployment (for pre-deployed/PQ clusters)
  --archive-out <path.tar.gz> Package sanitized results bundle (no private keys)
  --dry-run                  Validate host checks, configs, and plan without executing live runs
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG=$2; shift 2 ;;
    --capacity-config) CAPACITY_CONFIG=$2; shift 2 ;;
    --arch) ARCHS=$2; shift 2 ;;
    --app) APPS=$2; shift 2 ;;
    --profile) PROFILES=$2; shift 2 ;;
    --users) USERS_LIST=$2; shift 2 ;;
    --cryptogen-algo) CRYPTOGEN_ALGO=$2; shift 2 ;;
    --signature-scheme) SIGNATURE_SCHEME=$2; shift 2 ;;
    --client) CLIENT_CONTAINER=$2; shift 2 ;;
    --peer) PEER_CONTAINER=$2; shift 2 ;;
    --image) NETTOOLS_IMAGE=$2; shift 2 ;;
    --with-auction) WITH_AUCTION=true; shift ;;
    --with-capacity) WITH_CAPACITY=true; shift ;;
    --skip-network-setup) SKIP_NETWORK_SETUP=true; shift ;;
    --archive-out) ARCHIVE_OUT=$2; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if $WITH_AUCTION && [[ "$APPS" == "asset-transfer payment fair-exchange" ]]; then
  APPS="asset-transfer auction payment fair-exchange"
fi

MAX_USERS=0
for u in $USERS_LIST; do
  if (( u > MAX_USERS )); then MAX_USERS=$u; fi
done

BATCH_ID="cloud-large-$(date -u +%Y%m%dT%H%M%S)"
OUT_DIR="$BENCHMARK/results/$BATCH_ID"
ARCHIVE_OUT=${ARCHIVE_OUT:-$BENCHMARK/results/${BATCH_ID}-bundle.tar.gz}

echo "==> Large Cloud Benchmark Plan"
echo "    Batch ID       : $BATCH_ID"
echo "    Config         : $CONFIG"
echo "    Architectures  : $ARCHS"
echo "    Applications   : $APPS"
echo "    Profiles       : $PROFILES"
echo "    User scales    : $USERS_LIST (max=$MAX_USERS, cryptogen_algo=$CRYPTOGEN_ALGO)"
echo "    With capacity  : $WITH_CAPACITY"

# Offline validation & exact case count check.
PLAN_CMD=(python3 -B "$BENCHMARK/analysis/full_suite.py"
  --config "$CONFIG"
  --batch-id "$BATCH_ID"
  --arch $ARCHS
  --app $APPS
  --profile $PROFILES
  --users $USERS_LIST)
if [[ -n "$SIGNATURE_SCHEME" ]]; then
  PLAN_CMD+=(--signature-scheme "$SIGNATURE_SCHEME")
fi
"${PLAN_CMD[@]}" --plan

if $WITH_CAPACITY; then
  python3 -B "$BENCHMARK/analysis/run_capacity.py" --config "$CAPACITY_CONFIG"
fi

if $DRY_RUN; then
  echo "[dry-run] Validated large-scale plans. Skipping system tuning, deployment, and live execution."
  exit 0
fi

# Host capacity & file descriptor checks.
CPUS=$(nproc 2>/dev/null || echo 1)
MEM_GB=$(awk '/MemTotal/ {printf "%.0f", $2/1024/1024}' /proc/meminfo 2>/dev/null || echo 0)
FREE_GB=$(df -BG "$BENCHMARK" | awk 'NR==2 {gsub(/G/,"",$4); print $4}')
echo "==> Host resources: ${CPUS} vCPUs, ${MEM_GB} GiB RAM, ${FREE_GB} GiB free disk"
if (( CPUS < 8 || MEM_GB < 16 || FREE_GB < 20 )); then
  echo "Warning: Large suite recommends >= 16 vCPU, >= 32 GiB RAM, >= 30 GiB free disk." >&2
fi
ulimit -n 65536 >/dev/null 2>&1 || true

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
  echo "==> Ensuring tc shaping is cleared and temporary calibration containers are stopped"
  python3 -B "$BENCHMARK/analysis/network_profile.py" clear \
    --image "$NETTOOLS_IMAGE" --client "$CLIENT_CONTAINER" --gateway "$PEER_CONTAINER" --interface auto --apply >/dev/null 2>&1 || true
  docker rm -f fabric-iperf-server >/dev/null 2>&1 || true
}
trap cleanup EXIT

if ! $SKIP_NETWORK_SETUP; then
  (
    cd "$SAMPLES/test-network"
    if ! docker ps --format '{{.Names}}' | grep -qx "$PEER_CONTAINER"; then
      ./network.sh up createChannel -c mychannel
      ./network.sh deployCC -c mychannel -ccn basic \
        -ccp ../asset-transfer-basic/chaincode-go -ccl go \
        -ccep "AND('Org1MSP.peer','Org2MSP.peer')"
      bash ../payment-exchange/deploy.sh mychannel
      bash ../payment-exchange/smoke.sh --initialize
    fi
    if $WITH_AUCTION && [[ -d "$WORKSPACE/references/fabric-auction-simple/auction-chaincode" ]]; then
      ./network.sh deployCC -c mychannel -ccn auction \
        -ccp "$WORKSPACE/references/fabric-auction-simple/auction-chaincode" -ccl go || true
    fi
  )
fi

# Provision up to MAX_USERS identities cleanly without altering existing certificates.
bash "$BENCHMARK/scripts/extend-users.sh" --count "$MAX_USERS" --algorithm "$CRYPTOGEN_ALGO"

docker start "$CLIENT_CONTAINER" >/dev/null
docker network connect fabric_test "$CLIENT_CONTAINER" >/dev/null 2>&1 || true
docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange "$CLIENT_CONTAINER" \
  go build -buildvcs=false -o pilot ./cmd/pilot

# 1. Native host microbenchmarks on this exact cloud CPU.
python3 -B "$BENCHMARK/microbench/run_microbench.py" --go-bench --duration-ms 300 --benchtime 500ms

# 2. Unshaped iperf3 baseline calibration.
docker rm -f fabric-iperf-server >/dev/null 2>&1 || true
docker run -d --name fabric-iperf-server --network "container:$PEER_CONTAINER" \
  --entrypoint iperf3 "$NETTOOLS_IMAGE" -s >/dev/null
sleep 1
docker run --rm --network "container:$CLIENT_CONTAINER" --entrypoint iperf3 "$NETTOOLS_IMAGE" \
  -c "$PEER_CONTAINER" -t 5 -O 1 -J > /tmp/"${BATCH_ID}-iperf-forward.json" || true
docker run --rm --network "container:$CLIENT_CONTAINER" --entrypoint iperf3 "$NETTOOLS_IMAGE" \
  -c "$PEER_CONTAINER" -t 5 -O 1 -R -J > /tmp/"${BATCH_ID}-iperf-reverse.json" || true

# 3. Full matrix execution (4 architectures x apps x 4 network profiles x scales).
"${PLAN_CMD[@]}" --client "$CLIENT_CONTAINER" --image "$NETTOOLS_IMAGE" --run

mkdir -p "$OUT_DIR/calibration"
mv -f /tmp/"${BATCH_ID}-iperf-forward.json" "$OUT_DIR/calibration/unshaped-forward.json" 2>/dev/null || true
mv -f /tmp/"${BATCH_ID}-iperf-reverse.json" "$OUT_DIR/calibration/unshaped-reverse.json" 2>/dev/null || true

# 4. Optional sustainable capacity bisection search across the 4 network profiles.
if $WITH_CAPACITY; then
  python3 -B "$BENCHMARK/analysis/run_capacity.py" \
    --config "$CAPACITY_CONFIG" \
    --client "$CLIENT_CONTAINER" \
    --image "$NETTOOLS_IMAGE" \
    --run
fi

# 5. Archive sanitized summary bundle (reports, manifests, CSV/JSON/HTML, microbench; no keys).
tar -czf "$ARCHIVE_OUT" \
  -C "$BENCHMARK/results" "$BATCH_ID" \
  -C "$BENCHMARK/microbench" out

echo "==> Large cloud benchmark run complete:"
echo "    HTML Report   : $OUT_DIR/report.html"
echo "    CSV Report    : $OUT_DIR/unified-report.csv"
echo "    MD Report     : $OUT_DIR/unified-report.md"
echo "    Shareable Bundle: $ARCHIVE_OUT"
