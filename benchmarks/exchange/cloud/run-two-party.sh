#!/usr/bin/env bash
# 2-Party Sequential Timing Benchmark: measures setup, individual smart contract calls,
# micropayment channels, and fair-exchange (HTLC + DvP) end-to-end with zero MVCC conflicts.
set -euo pipefail

CLOUD_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
BENCHMARK=$(cd "$CLOUD_DIR/.." && pwd -P)

ROUNDS=${ROUNDS:-3}
APPS=${APPS:-all}
PROFILES=${PROFILES:-"unshaped HB-LL LB-HL"}
CRYPTO_MODE=${CRYPTO_MODE:-}
SIGNATURE_SCHEME=${SIGNATURE_SCHEME:-}
NETTOOLS_IMAGE=${NETTOOLS_IMAGE:-}
CLIENT_CONTAINER=${CLIENT_CONTAINER:-crypto-dev}
PEER_CONTAINER=${PEER_CONTAINER:-peer0.org1.example.com}
DRY_RUN=false

usage() {
  cat <<'EOF'
Usage: run-two-party.sh [options]
  --rounds <N>            Sequential rounds per workflow (default: 3)
  --app <name>            all, asset-transfer, payment, channel, fair-exchange (default: all)
  --profiles "<list>"     Space-separated profiles: unshaped, HB-LL, LB-LL, HB-HL, LB-HL (default: "unshaped HB-LL LB-HL")
  --crypto-mode <mode>    baseline-classical, pq-unaggregated, pq-aggregated, pq-aggregated-peer-registry
  --signature-scheme <s>  Optional signature scheme override
  --image <sha256:...>    Tools image ID for shaped profiles (optional if fabric-benchmark-nettools:local exists)
  --dry-run               Validate Go tests and print planned commands without live transactions
  -h, --help              Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rounds) ROUNDS=$2; shift 2 ;;
    --app) APPS=$2; shift 2 ;;
    --profiles) PROFILES=$2; shift 2 ;;
    --crypto-mode) CRYPTO_MODE=$2; shift 2 ;;
    --signature-scheme) SIGNATURE_SCHEME=$2; shift 2 ;;
    --image) NETTOOLS_IMAGE=$2; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

(cd "$BENCHMARK" && CGO_ENABLED=0 go test -count=1 ./...)

if $DRY_RUN; then
  echo "[dry-run] Would build ./pilot in $CLIENT_CONTAINER and run -mode two-party -app $APPS -rounds $ROUNDS across profiles: $PROFILES"
  exit 0
fi

NEEDS_SHAPING=false
for p in $PROFILES; do
  if [[ "$p" != "unshaped" ]]; then
    NEEDS_SHAPING=true
  fi
done

if $NEEDS_SHAPING && [[ -z "$NETTOOLS_IMAGE" ]]; then
  if [[ -f "$CLOUD_DIR/cloud-env.json" ]]; then
    NETTOOLS_IMAGE=$(jq -r '.nettools_image // empty' "$CLOUD_DIR/cloud-env.json")
  fi
  if [[ -z "$NETTOOLS_IMAGE" ]] && docker image inspect fabric-benchmark-nettools:local >/dev/null 2>&1; then
    NETTOOLS_IMAGE=$(docker image inspect fabric-benchmark-nettools:local --format '{{.Id}}')
  fi
  [[ -n "$NETTOOLS_IMAGE" ]] || { echo "Missing --image and fabric-benchmark-nettools:local for shaped profiles." >&2; exit 1; }
fi

cleanup() {
  if [[ -n "$NETTOOLS_IMAGE" ]]; then
    python3 -B "$BENCHMARK/analysis/network_profile.py" clear \
      --image "$NETTOOLS_IMAGE" --client "$CLIENT_CONTAINER" --gateway "$PEER_CONTAINER" --interface auto --apply >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

docker start "$CLIENT_CONTAINER" >/dev/null
docker network connect fabric_test "$CLIENT_CONTAINER" >/dev/null 2>&1 || true
docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange "$CLIENT_CONTAINER" \
  go build -buildvcs=false -o pilot ./cmd/pilot

BATCH_ID="two-party-$(date -u +%Y%m%dT%H%M%S)"
mkdir -p "$BENCHMARK/results/$BATCH_ID"

for profile in $PROFILES; do
  if [[ -n "$NETTOOLS_IMAGE" ]]; then
    python3 -B "$BENCHMARK/analysis/network_profile.py" clear \
      --image "$NETTOOLS_IMAGE" --client "$CLIENT_CONTAINER" --gateway "$PEER_CONTAINER" --interface auto --apply >/dev/null
    if [[ "$profile" != "unshaped" ]]; then
      python3 -B "$BENCHMARK/analysis/network_profile.py" "$profile" \
        --image "$NETTOOLS_IMAGE" --client "$CLIENT_CONTAINER" --gateway "$PEER_CONTAINER" --interface auto --apply
    fi
  fi

  RUN_ID="${BATCH_ID}-${profile}"
  CMD=(docker exec -w /workspace/repos/fabric-samples/benchmarks/exchange "$CLIENT_CONTAINER"
    ./pilot -mode two-party -app "$APPS" -rounds "$ROUNDS"
    -network-profile "$profile" -endpoint "${PEER_CONTAINER}:7051"
    -run-id "$RUN_ID" -output "results/${BATCH_ID}/${profile}")
  if [[ -n "$CRYPTO_MODE" ]]; then
    CMD+=(-crypto-mode "$CRYPTO_MODE")
  fi
  if [[ -n "$SIGNATURE_SCHEME" ]]; then
    CMD+=(-signature-scheme "$SIGNATURE_SCHEME")
  fi

  echo "==> Running 2-party experiment (profile=$profile, rounds=$ROUNDS, app=$APPS)"
  "${CMD[@]}"
done

echo "==> All 2-party results saved under: $BENCHMARK/results/$BATCH_ID"
