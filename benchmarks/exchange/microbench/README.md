# Post-Quantum Crypto Microbenchmarks & Block-Space Model

This directory provides the Go-backed cryptographic microbenchmark runner and
Python 4-architecture block-space / CPU overhead model for Hyperledger Fabric.

## Covered Schemes

- **Classical baselines:** `ECDSA-P256` (with SHA-256 BCCSP digest), `Ed25519`
- **Post-quantum (pure Go CIRCL via `fabric-lib-go/bccsp/sw`):**
  - `MLDSA44` (NIST Level 2), `MLDSA65` (NIST Level 3), `MLDSA87` (NIST Level 5)
  - Representative SLH-DSA variants (`SLH-DSA-SHA2-128f`, `SLH-DSA-SHA2-128s`, `SLH-DSA-SHAKE-128f`, or all 12 variants via `--all-pq`)
  - Optional Falcon (`Falcon-512`, `Falcon-1024`, `Falcon-padded-512`, `Falcon-padded-1024`) when built with `CGO_ENABLED=1 -tags liboqs`

Each entry measures:
1. `keygen_ns`, `sign_ns`, `verify_ns` (plus allocation counts) over a 1 KiB Fabric payload.
2. `pk_bytes`, `sk_bytes`, `sig_bytes`, `cert_der_bytes`, `cert_pem_bytes`, and `serialized_identity_bytes` (`msp.SerializedIdentity` wrapping the Fabric hybrid X.509 enrollment certificate with `subjectAltPublicKeyInfo` OID `2.5.29.72`).

## Modeled Fabric Architectures

`compare_crypto.py` models per-transaction and per-block space and CPU across:

1. **`baseline-classical`**: Classical client signature + cert + `N` endorser signatures + `N` endorser certs.
2. **`pq-unaggregated`**: Client PQ signature + hybrid cert + `N` PQ endorser signatures + `N` hybrid endorser certs.
3. **`pq-aggregated`**: Client PQ signature + hybrid cert + `N` hybrid endorser certs + 1 Labrador/SNARK aggregated proof (`--proof-bytes`, default `36864` B / 36 KiB, configurable e.g. 30–50 KB) replacing `N` endorser signatures. Supports `--agg-scope per-tx` (1 proof per transaction) and `--agg-scope per-block` (1 proof per block of `B` transactions).
4. **`pq-aggregated-peer-registry`**: Aggregated proof + client PQ signature/cert + compact peer registry indices (`--peer-index-bytes`, default `4` B/endorser) instead of `N` endorser certificates.

## Commands (WSL Ubuntu)

Run Go size & JSON microbenchmarks + generate `microbench/out/microbench.json`, `comparison.json`, and `comparison.md`:

```bash
cd '/mnt/c/Users/nghkh/Modern Cryptography/repos/fabric-samples/benchmarks/exchange'
python3 microbench/run_microbench.py --go-bench
```

Run Go BCCSP microbenchmarks directly in `fabric-lib-go`:

```bash
cd '/mnt/c/Users/nghkh/Modern Cryptography/repos/fabric-lib-go'
CGO_ENABLED=0 go test -v ./bccsp/sw -run 'TestPQMicrobenchSizes|TestPQMicrobenchEmitJSON'
CGO_ENABLED=0 go test ./bccsp/sw -run '^$' -bench '^BenchmarkPQMicrobench' -benchmem -benchtime=200ms
```

Run Python unit tests:

```bash
cd '/mnt/c/Users/nghkh/Modern Cryptography/repos/fabric-samples/benchmarks/exchange'
python3 -B -m unittest discover -s microbench -v
```
