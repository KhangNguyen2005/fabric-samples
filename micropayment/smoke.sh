#!/usr/bin/env bash
# Run in test-network. --initialize issues 1000 demo units once.
set -eo pipefail
export PATH="$PWD/../bin:$PATH" FABRIC_CFG_PATH="$PWD/../config"
export OVERRIDE_ORG="" VERBOSE=false
source scripts/envVar.sh
channel=${CHANNEL_NAME:-mychannel}
args() { jq -cn --args '$ARGS.positional | {Args: .}' "$@"; }
query() { peer chaincode query -C "$channel" -n micropayment -c "$(args "$@")"; }
invoke() {
    local log
    log=$(peer chaincode invoke -C "$channel" -n micropayment -c "$(args "$@")" \
        -o localhost:7050 --ordererTLSHostnameOverride orderer.example.com --tls --cafile "$ORDERER_CA" \
        --peerAddresses localhost:7051 --tlsRootCertFiles "$PEER0_ORG1_CA" \
        --peerAddresses localhost:9051 --tlsRootCertFiles "$PEER0_ORG2_CA" --waitForEvent 2>&1) || {
        echo "$log" >&2; return 1;
    }
    echo "$log" >&2
    local tx
    tx=$(sed -nE 's/.*txid \[([0-9a-f]{64})\] committed with status \(VALID\).*/\1/p' <<< "$log" | head -1)
    [[ -n "$tx" ]] || { echo 'Missing valid commit event' >&2; return 1; }
    echo "$tx"
}

setGlobals 1
invoke Register >/dev/null
buyer=$(query AccountID)
if [[ ${1:-} == --initialize ]]; then invoke InitializeSupply 1000 >/dev/null; fi
supply=$(query TotalSupply)
beforeBuyer=$(query Balance "$buyer")
setGlobals 2
invoke Register >/dev/null
seller=$(query AccountID)
beforeSeller=$(query Balance "$seller")

# Micropayment channel flow (PayWord hash-chain O(1) settlement + cooperative close)
w3="payword-seed-$(date +%s)-$$"
w2=$(printf '%s' "$w3" | sha256sum | awk '{print $1}')
w1=$(printf '%s' "$w2" | sha256sum | awk '{print $1}')
w0=$(printf '%s' "$w1" | sha256sum | awk '{print $1}')
pay_channel=$(invoke OpenChannel "$seller" 5 3600 "$w0")
invoke TopUpChannel "$pay_channel" 1 >/dev/null
query Channel "$pay_channel" | jq -e '.status == "open" and .deposit == "6"' >/dev/null
setGlobals 2
invoke ClaimChannel "$pay_channel" 2 "$w2" >/dev/null
invoke CooperativeClose "$pay_channel" 3 2 "$w3" >/dev/null

for org in 1 2; do
    setGlobals "$org"
    query Channel "$pay_channel" | jq -e '.status == "closed" and .claimed == "3"' >/dev/null
    [[ $(query Balance "$buyer") == "$((beforeBuyer - 3))" ]]
    [[ $(query Balance "$seller") == "$((beforeSeller + 3))" ]]
    [[ $(query TotalSupply) == "$supply" ]]
done
echo "Both peers verified micropayment channel $pay_channel (3 settled, 3 refunded, supply $supply conserved)."
