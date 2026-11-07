#!/usr/bin/env bash
set -euo pipefail
destination=${1:?Pass evidence directory}
mkdir -p "$destination"
destination=$(cd "$destination" && pwd -P)
benchmark=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
workspace=$(cd "$benchmark/../../../.." && pwd -P)
bash "$workspace/scripts/record-milestone-a.sh" "$destination"
cd /tmp/fabric-milestone-a/test-network
export PATH="$PWD/../bin:$PATH" FABRIC_CFG_PATH="$PWD/../config" OVERRIDE_ORG="" VERBOSE=false
source scripts/envVar.sh
setGlobals 1
peer channel fetch config "$destination/channel-config.pb" -c mychannel \
  -o localhost:7050 --ordererTLSHostnameOverride orderer.example.com --tls \
  --cafile "$PWD/organizations/ordererOrganizations/example.com/orderers/orderer.example.com/tls/ca.crt"
configtxlator proto_decode --input "$destination/channel-config.pb" --type common.Block --output "$destination/channel-config.json"
jq '.data.data[0].payload.data.config.channel_group.groups.Orderer.values | {BatchSize, BatchTimeout, ConsensusType}' \
  "$destination/channel-config.json" > "$destination/block-settings.json"
