#!/usr/bin/env bash
# Add local Org1 users with its existing CA, optionally using a PQ PublicKeyAlgorithm.
# Existing MSPs and public certificates in the target organizations tree are preserved.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  extend-users.sh <count> [public_key_algorithm]
  extend-users.sh --count <N> [--algorithm <alg>] [--input <organizations_dir>] [--output <fresh_organizations_dir>] [--cryptogen <bin>] [--dry-run]

Examples:
  extend-users.sh 100
  extend-users.sh 100 mldsa44
  extend-users.sh --count 20 --algorithm mldsa65 --dry-run
  extend-users.sh --count 20 --algorithm mldsa44 --output /tmp/pq-organizations

Supported PublicKeyAlgorithm values (when using the rebuilt PQ cryptogen):
  ecdsa, ed25519, mldsa44, mldsa65, mldsa87,
  slh-dsa-sha2-128s, slh-dsa-sha2-128f, slh-dsa-sha2-192s, slh-dsa-sha2-192f,
  slh-dsa-sha2-256s, slh-dsa-sha2-256f, slh-dsa-shake-128s, slh-dsa-shake-128f,
  slh-dsa-shake-192s, slh-dsa-shake-192f, slh-dsa-shake-256s, slh-dsa-shake-256f,
  falcon512, falcon1024, falcon-padded-512, falcon-padded-1024
EOF
}

validate_algorithm() {
  case "${1,,}" in
    ""|ecdsa|ed25519|mldsa44|mldsa65|mldsa87|\
    slh-dsa-sha2-128s|slh-dsa-sha2-128f|slh-dsa-sha2-192s|slh-dsa-sha2-192f|slh-dsa-sha2-256s|slh-dsa-sha2-256f|\
    slh-dsa-shake-128s|slh-dsa-shake-128f|slh-dsa-shake-192s|slh-dsa-shake-192f|slh-dsa-shake-256s|slh-dsa-shake-256f|\
    falcon512|falcon1024|falcon-padded-512|falcon-padded-1024)
      return 0 ;;
    *)
      echo "Unsupported PublicKeyAlgorithm: $1" >&2
      return 1 ;;
  esac
}

benchmark=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
samples=$(cd "$benchmark/../.." && pwd -P)

count=""
algorithm=""
input_dir="$samples/test-network/organizations"
output_dir=""
cryptogen_bin="$samples/bin/cryptogen"
dry_run=0

while (( $# > 0 )); do
  case "$1" in
    -h|--help)
      usage
      exit 0 ;;
    --count|-c)
      count=${2:?Missing value for $1}
      shift 2 ;;
    --algorithm|--alg|-a)
      algorithm=${2:?Missing value for $1}
      shift 2 ;;
    --input|-i)
      input_dir=${2:?Missing value for $1}
      shift 2 ;;
    --output|-o)
      output_dir=${2:?Missing value for $1}
      shift 2 ;;
    --cryptogen)
      cryptogen_bin=${2:?Missing value for $1}
      shift 2 ;;
    --dry-run)
      dry_run=1
      shift ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1 ;;
    *)
      if [[ -z "$count" ]]; then
        count=$1
      elif [[ -z "$algorithm" ]]; then
        algorithm=$1
      else
        echo "Unexpected positional argument: $1" >&2
        exit 1
      fi
      shift ;;
  esac
done

: "${count:?Pass the maximum user count}"
[[ "$count" =~ ^[0-9]+$ ]] && (( count >= 2 && count <= 1000 )) || { echo 'User count must be 2..1000' >&2; exit 1; }
validate_algorithm "$algorithm"

render_config() {
  cat <<EOF
PeerOrgs:
  - Name: Org1
    Domain: org1.example.com
    EnableNodeOUs: true
    Template:
      Count: 1
      SANS:
        - localhost
    Users:
      Count: $count
EOF
  if [[ -n "$algorithm" ]]; then
    printf '      PublicKeyAlgorithm: %s\n' "${algorithm,,}"
  fi
}

target_input=${output_dir:-$input_dir}

if (( dry_run == 1 )); then
  render_config
  echo "# Command: $cryptogen_bin extend --config=<config> --input=$target_input"
  exit 0
fi

org="$input_dir/peerOrganizations/org1.example.com"
[[ -d "$org/ca" && -d "$org/tlsca" && -d "$org/peers/peer0.org1.example.com/msp" ]] || { echo 'Prepared cryptogen network required.' >&2; exit 1; }
[[ -x "$cryptogen_bin" ]] || { echo 'Fabric cryptogen binary is missing.' >&2; exit 1; }

if [[ -n "$output_dir" ]]; then
  if [[ -e "$output_dir/peerOrganizations/org1.example.com/users" ]]; then
    echo "Refusing to overwrite existing users in --output: $output_dir" >&2
    exit 1
  fi
  target_org="$output_dir/peerOrganizations/org1.example.com"
  mkdir -p "$target_org/users"
  cp -a "$org/ca" "$target_org/ca"
  cp -a "$org/tlsca" "$target_org/tlsca"
  [[ -d "$org/msp" ]] && cp -a "$org/msp" "$target_org/msp"
  cp -a "$org/peers" "$target_org/peers"
  if [[ -d "$org/users/Admin@org1.example.com" ]]; then
    cp -a "$org/users/Admin@org1.example.com" "$target_org/users/Admin@org1.example.com"
  fi
  org="$target_org"
fi

config=$(mktemp)
before=$(mktemp)
trap 'rm -f -- "$config" "$before"' EXIT
# Hash all existing public certificates to verify that extension preserves them.
find "$org" -type f \( -name '*.pem' -o -name '*.crt' \) ! -path '*/keystore/*' -print0 | sort -z | xargs -0 sha256sum > "$before"
render_config > "$config"
"$cryptogen_bin" extend --config="$config" --input="$target_input"
sha256sum --check --status "$before"
for ((i=1;i<=count;i++)); do
  [[ -d "$org/users/User$i@org1.example.com/msp/signcerts" && -d "$org/users/User$i@org1.example.com/msp/keystore" ]] || { echo "User$i was not provisioned" >&2; exit 1; }
done
echo "Ready: $count Org1 users${algorithm:+ (${algorithm,,})}; existing public certificates unchanged."
