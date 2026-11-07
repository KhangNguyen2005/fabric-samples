#!/usr/bin/env python3
"""Write public Caliper config referencing existing keys; never copy key contents."""
import argparse
import hashlib
import json
from pathlib import Path


def network(users_dir, count, tls, endpoint):
    identities = []
    fingerprints = set()
    for n in range(1, count + 1):
        root = users_dir / f"User{n}@org1.example.com" / "msp"
        files = []
        for name in ("signcerts", "keystore"):
            matches = [p.resolve() for p in (root / name).iterdir() if p.is_file()]
            if len(matches) != 1:
                raise ValueError(f"Expected exactly one file in {root / name}")
            files.append(matches[0])
        fingerprint = hashlib.sha256(files[0].read_bytes()).hexdigest()
        if fingerprint in fingerprints:
            raise ValueError("Duplicate public certificate: users must be distinct")
        fingerprints.add(fingerprint)
        identities.append({"name": f"User{n}", "clientSignedCert": {"path": str(files[0])},
                           "clientPrivateKey": {"path": str(files[1])}})
    return {"name": "classical-asset-transfer", "version": "2.0.0", "caliper": {"blockchain": "fabric"},
            "channels": [{"channelName": "mychannel", "contracts": [{"id": "basic"}]}],
            "organizations": [{"mspid": "Org1MSP", "identities": {"certificates": identities},
                               "peers": [{"endpoint": endpoint, "tlsCACerts": {"path": str(tls.resolve())},
                                          "grpcOptions": {"ssl-target-name-override": "peer0.org1.example.com"}}]}]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users-dir", type=Path, required=True)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--tls", type=Path, required=True)
    parser.add_argument("--endpoint", default="peer0.org1.example.com:7051")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 2 <= args.count <= 1000 or not args.tls.is_file():
        parser.error("count must be 2..1000 and TLS root must exist")
    data = network(args.users_dir, args.count, args.tls, args.endpoint)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
