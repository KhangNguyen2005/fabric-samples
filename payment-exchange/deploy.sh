#!/usr/bin/env bash
# Run with bash from the Fabric samples test-network directory.
set -eu
src=$(cd "$(dirname "$0")" && pwd)
package=$(mktemp -d)
trap 'rm -f "$package/index.js" "$package/package.json" "$package/package-lock.json"; rmdir "$package"' EXIT
cp "$src"/{index.js,package.json,package-lock.json} "$package/"
./network.sh deployCC -ccn paymentexchange -ccv 1.1 -ccl javascript -ccp "$package" -c "${1:-mychannel}"
