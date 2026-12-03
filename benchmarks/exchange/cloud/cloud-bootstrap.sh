#!/usr/bin/env bash
# Bootstrap an Ubuntu 22.04/24.04 cloud VM (AWS/GCP/Azure/CloudLab/Chameleon)
# for small or large-scale Fabric PQ + fair-exchange benchmarking.
set -euo pipefail

WORK_DIR=${WORK_DIR:-/opt/modern-cryptography}
BRANCH=${BRANCH:-khang/benchmark-study}
FABRIC_VERSION=${FABRIC_VERSION:-2.5.16}
CA_VERSION=${CA_VERSION:-1.5.17}
GO_VERSION=${GO_VERSION:-1.26.10}
NODE_MAJOR=${NODE_MAJOR:-22}
DRY_RUN=false
SKIP_PACKAGES=false
SKIP_FABRIC_INSTALL=false

usage() {
  cat <<'EOF'
Usage: cloud-bootstrap.sh [options]
  --work-dir <path>        Root workspace directory (default: /opt/modern-cryptography)
  --branch <name>          Git branch to check out (default: khang/benchmark-study)
  --fabric-version <ver>   Stock Fabric binaries/images version (default: 2.5.16)
  --skip-packages          Skip apt/Docker/Go/Node package installation
  --skip-fabric-install    Skip downloading Fabric binaries/Docker images
  --dry-run                Print planned commands without modifying the machine
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir) WORK_DIR=$2; shift 2 ;;
    --branch) BRANCH=$2; shift 2 ;;
    --fabric-version) FABRIC_VERSION=$2; shift 2 ;;
    --skip-packages) SKIP_PACKAGES=true; shift ;;
    --skip-fabric-install) SKIP_FABRIC_INSTALL=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

run() {
  if $DRY_RUN; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

SUDO=""
if [[ ${EUID:-$(id -u)} -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
  SUDO="sudo"
fi

echo "==> Bootstrapping cloud benchmark host in $WORK_DIR (branch=$BRANCH, dry_run=$DRY_RUN)"

if ! $SKIP_PACKAGES; then
  run $SUDO apt-get update
  run $SUDO apt-get install -y --no-install-recommends \
    ca-certificates curl git jq build-essential iproute2 iperf3 python3 tar gnupg lsb-release

  if ! command -v docker >/dev/null 2>&1; then
    if $DRY_RUN; then
      echo "[dry-run] Install Docker Engine + Compose plugin from get.docker.com"
    else
      curl -fsSL https://get.docker.com | $SUDO sh
      $SUDO usermod -aG docker "${USER:-root}" || true
    fi
  fi

  if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | sed 's/^v//;s/\..*//')" -lt "$NODE_MAJOR" ]]; then
    if $DRY_RUN; then
      echo "[dry-run] Install Node.js ${NODE_MAJOR}.x"
    else
      curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | $SUDO -E bash -
      $SUDO apt-get install -y nodejs
    fi
  fi

  if ! command -v go >/dev/null 2>&1; then
    ARCH=$(dpkg --print-architecture 2>/dev/null || echo amd64)
    GO_TAR="go${GO_VERSION}.linux-${ARCH}.tar.gz"
    if $DRY_RUN; then
      echo "[dry-run] Install Go ${GO_VERSION} (${ARCH}) to /usr/local/go"
    else
      curl -fsSL "https://go.dev/dl/${GO_TAR}" -o "/tmp/${GO_TAR}"
      $SUDO rm -rf /usr/local/go
      $SUDO tar -C /usr/local -xzf "/tmp/${GO_TAR}"
      rm -f "/tmp/${GO_TAR}"
      echo 'export PATH="/usr/local/go/bin:$PATH"' | $SUDO tee /etc/profile.d/golang.sh >/dev/null
    fi
  fi
fi

export PATH="/usr/local/go/bin:$PATH"

run $SUDO mkdir -p "$WORK_DIR/repos"
if [[ -n "$SUDO" && ! $DRY_RUN ]]; then
  $SUDO chown -R "$(id -u):$(id -g)" "$WORK_DIR"
fi

clone_repo() {
  local name=$1 url=$2
  local dest="$WORK_DIR/repos/$name"
  if [[ -d "$dest/.git" ]]; then
    run git -C "$dest" fetch origin
    run git -C "$dest" checkout "$BRANCH"
    run git -C "$dest" pull --ff-only origin "$BRANCH" || true
  else
    run git clone -b "$BRANCH" "$url" "$dest"
  fi
}

clone_repo fabric-lib-go "https://github.com/KhangNguyen2005/fabric-lib-go.git"
clone_repo fabric-samples "https://github.com/KhangNguyen2005/fabric-samples.git"
clone_repo fabric-project "https://github.com/KhangNguyen2005/fabric-project.git"

SAMPLES="$WORK_DIR/repos/fabric-samples"
BENCHMARK="$SAMPLES/benchmarks/exchange"

if ! $SKIP_FABRIC_INSTALL; then
  if $DRY_RUN; then
    echo "[dry-run] Install Fabric $FABRIC_VERSION binaries and Docker images into $SAMPLES"
  else
    if [[ ! -x "$SAMPLES/bin/peer" || ! -x "$SAMPLES/bin/cryptogen" ]]; then
      (cd "$SAMPLES" && bash ../fabric-project/scripts/install-fabric.sh \
        --fabric-version "$FABRIC_VERSION" --ca-version "$CA_VERSION" docker binary)
    fi
  fi
fi

if $DRY_RUN; then
  echo "[dry-run] npm ci in $SAMPLES/payment-exchange"
  echo "[dry-run] go build -o $BENCHMARK/pilot ./cmd/pilot"
  echo "[dry-run] docker build -t fabric-benchmark-nettools:local -f $BENCHMARK/scripts/network-tools.Dockerfile"
  echo "[dry-run] docker build/start crypto-dev container mounting $WORK_DIR:/workspace"
else
  (cd "$SAMPLES/payment-exchange" && npm ci)
  (cd "$BENCHMARK" && go build -o pilot ./cmd/pilot)

  # Build the dev image (matching docker/dev/Dockerfile) and network-tools image natively on Linux.
  docker build -t modern-cryptography-dev:go1.26.10 - <<'DOCKERFILE'
FROM golang:1.26.10-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl git jq docker.io \
    && rm -rf /var/lib/apt/lists/*
ENV GOCACHE=/root/.cache/go-build
WORKDIR /workspace/repos/fabric-samples
CMD ["sleep", "infinity"]
DOCKERFILE

  docker build -t fabric-benchmark-nettools:local -f "$BENCHMARK/scripts/network-tools.Dockerfile" "$BENCHMARK/scripts"
  NETTOOLS_ID=$(docker image inspect fabric-benchmark-nettools:local --format '{{.Id}}')

  if ! docker ps -a --format '{{.Names}}' | grep -qx crypto-dev; then
    docker run -d --name crypto-dev --restart unless-stopped \
      -v "$WORK_DIR:/workspace" \
      -v /var/run/docker.sock:/var/run/docker.sock \
      modern-cryptography-dev:go1.26.10
  else
    docker start crypto-dev >/dev/null
  fi

  jq -n \
    --arg work_dir "$WORK_DIR" \
    --arg branch "$BRANCH" \
    --arg fabric_version "$FABRIC_VERSION" \
    --arg nettools_image "$NETTOOLS_ID" \
    --arg hostname "$(hostname)" \
    --arg cpus "$(nproc)" \
    --arg mem_kb "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" \
    '{work_dir: $work_dir, branch: $branch, fabric_version: $fabric_version, nettools_image: $nettools_image, hostname: $hostname, cpus: ($cpus|tonumber), mem_kb: ($mem_kb|tonumber)}' \
    > "$BENCHMARK/cloud/cloud-env.json"

  echo "Bootstrap complete. Saved $BENCHMARK/cloud/cloud-env.json"
  cat "$BENCHMARK/cloud/cloud-env.json"
fi
