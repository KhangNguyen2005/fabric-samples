#!/usr/bin/env python3
"""Run Go BCCSP microbenchmarks in fabric-lib-go and generate 4-architecture comparisons."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

from compare_crypto import ModelConfig, compute_architecture_matrix, load_microbench, write_outputs


DEFAULT_FABRIC_LIB_GO = Path(__file__).resolve().parents[4] / "fabric-lib-go"
DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "out"


def run_go_microbench(
    fabric_lib_go: Path,
    json_out: Path,
    duration_ms: int = 150,
    all_pq: bool = False,
    liboqs: bool = False,
    run_go_bench: bool = False,
    benchtime: str = "200ms",
) -> Path:
    """Execute TestPQMicrobenchEmitJSON (and optionally go test -bench) in fabric-lib-go."""
    if not (fabric_lib_go / "go.mod").exists():
        raise FileNotFoundError(f"fabric-lib-go go.mod not found at {fabric_lib_go}")

    json_out.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PQ_MICROBENCH_JSON"] = str(json_out.resolve())
    env["PQ_MICROBENCH_DURATION_MS"] = str(duration_ms)
    if all_pq:
        env["PQ_MICROBENCH_ALL_PQ"] = "1"
    env["CGO_ENABLED"] = "1" if liboqs else "0"

    cmd = ["go", "test", "-v", "./bccsp/sw", "-run", "^TestPQMicrobenchEmitJSON$"]
    if liboqs:
        cmd.extend(["-tags", "liboqs"])

    subprocess.run(cmd, cwd=fabric_lib_go, env=env, check=True)

    if run_go_bench:
        bench_cmd = [
            "go",
            "test",
            "./bccsp/sw",
            "-run",
            "^$",
            "-bench",
            "^BenchmarkPQMicrobench",
            "-benchmem",
            f"-benchtime={benchtime}",
        ]
        if liboqs:
            bench_cmd.extend(["-tags", "liboqs"])
        result = subprocess.run(
            bench_cmd,
            cwd=fabric_lib_go,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        (json_out.parent / "go_bench.txt").write_text(result.stdout, encoding="utf-8")

    return json_out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fabric-lib-go", type=Path, default=DEFAULT_FABRIC_LIB_GO, help="Path to fabric-lib-go repo")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for JSON/Markdown")
    parser.add_argument("--duration-ms", type=int, default=150, help="Target duration per operation in ms")
    parser.add_argument("--all-pq", action="store_true", help="Benchmark all 15 pure PQ variants instead of representative set")
    parser.add_argument("--liboqs", action="store_true", help="Enable CGO_ENABLED=1 -tags liboqs for Falcon")
    parser.add_argument("--go-bench", action="store_true", help="Also run standard go test -bench and save go_bench.txt")
    parser.add_argument("--benchtime", default="200ms", help="go test -benchtime when --go-bench is set")
    parser.add_argument("--skip-go", action="store_true", help="Skip running Go; read existing --input or out-dir/microbench.json")
    parser.add_argument("--input", type=Path, help="Existing microbench JSON when --skip-go is set")
    parser.add_argument("--proof-bytes", type=int, default=36864, help="Labrador/SNARK aggregated proof size in bytes")
    parser.add_argument("--peer-index-bytes", type=int, default=4, help="Peer registry index size in bytes")
    parser.add_argument("--agg-scope", choices=["per-tx", "per-block"], default="per-tx", help="Aggregation scope")
    args = parser.parse_args(argv)

    micro_json = args.input or (args.out_dir / "microbench.json")
    if not args.skip_go:
        run_go_microbench(
            fabric_lib_go=args.fabric_lib_go,
            json_out=micro_json,
            duration_ms=args.duration_ms,
            all_pq=args.all_pq,
            liboqs=args.liboqs,
            run_go_bench=args.go_bench,
            benchtime=args.benchtime,
        )

    micro = load_microbench(micro_json)
    cfg = ModelConfig(
        proof_bytes=args.proof_bytes,
        peer_index_bytes=args.peer_index_bytes,
        agg_scope=args.agg_scope,
    )
    report = compute_architecture_matrix(micro, cfg=cfg)
    out_json = args.out_dir / "comparison.json"
    out_md = args.out_dir / "comparison.md"
    write_outputs(report, out_json, out_md)
    print(f"Wrote {micro_json}, {out_json}, and {out_md}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
