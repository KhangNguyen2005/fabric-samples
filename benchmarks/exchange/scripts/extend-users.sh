#!/usr/bin/env bash
# Add local Org1 users with its existing CA. Existing MSPs are preserved.
set -euo pipefail
count=${1:?Pass the maximum user count}
[[ "$count" =~ ^[0-9]+$ ]] && (( count >= 2 && count <= 1000 )) || { echo 'User count must be 2..1000' >&2; exit 1; }
benchmark=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
samples=$(cd "$benchmark/../.." && pwd -P)
org="$samples/test-network/organizations/peerOrganizations/org1.example.com"
[[ -d "$org/ca" && -d "$org/tlsca" && -d "$org/peers/peer0.org1.example.com/msp" ]] || { echo 'Prepared cryptogen network required.' >&2; exit 1; }
[[ -x "$samples/bin/cryptogen" ]] || { echo 'Fabric cryptogen binary is missing.' >&2; exit 1; }
config=$(mktemp)
before=$(mktemp)
trap 'rm -f -- "$config" "$before"' EXIT
# Hash all existing public certificates to verify that extension preserves them.
find "$org" -type f \( -name '*.pem' -o -name '*.crt' \) ! -path '*/keystore/*' -print0 | sort -z | xargs -0 sha256sum > "$before"
cat > "$config" <<EOF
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
"$samples/bin/cryptogen" extend --config="$config" --input="$samples/test-network/organizations"
sha256sum --check --status "$before"
for ((i=1;i<=count;i++)); do
  [[ -d "$org/users/User$i@org1.example.com/msp/signcerts" && -d "$org/users/User$i@org1.example.com/msp/keystore" ]] || { echo "User$i was not provisioned" >&2; exit 1; }
done
echo "Ready: $count Org1 users; existing public certificates unchanged."
