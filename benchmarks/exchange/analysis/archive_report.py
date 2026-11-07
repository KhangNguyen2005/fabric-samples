#!/usr/bin/env python3
"""Copy a compact, linked report bundle without raw runs or identity material."""
import argparse
import json
from pathlib import Path
import shutil

from verify_live_report import Links


def archive(batch, destination, update=False):
    batch = batch.resolve()
    parser = Links()
    parser.feed((batch / "report.html").read_text(encoding="utf-8"))
    names = {"report.html", "report-verification.json", "report-generator-sha256.json", *parser.links}
    sources = []
    for name in sorted(names):
        source = (batch / name).resolve()
        relative = source.relative_to(batch)
        if not source.is_file() or source.suffix not in {".html", ".json", ".csv"}:
            raise ValueError(f"Unexpected report artifact: {relative}")
        sources.append((source, relative))
    if destination.exists() and update:
        existing = json.loads((destination / "live-plan.json").read_text())
        current = json.loads((batch / "live-plan.json").read_text())
        if existing["batch_id"] != current["batch_id"]:
            raise ValueError("Refusing to update an archive for a different benchmark batch")
    destination.mkdir(parents=True, exist_ok=update)
    for source, relative in sources:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    (destination / "README.md").write_text(
        "# November 7, 2026 exploratory asset-transfer report\n\n"
        "Open [report.html](report.html) or [report.csv](report.csv). "
        "Twelve scenarios finished: eleven passed; the 20-user LB-HL case missed two scheduling slots. "
        "All 2,398 submitted transfers committed validly; all 2,400 final states matched. "
        "This fixed-load Go-driver experiment does not establish maximum throughput or Caliper performance.\n\n"
        f"This compact archive preserves the HTML report and its linked summaries/configuration. "
        f"Full attempts, commit observations, calibration records and source snapshots remain locally under "
        f"`results/{batch.name}/`, which is ignored by Git. No identities or private keys are included.\n",
        encoding="utf-8")
    return len(sources)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--update", action="store_true", help="refresh an existing archive for the same batch")
    args = parser.parse_args()
    print(f"Archived {archive(args.batch, args.destination, args.update)} report files to {args.destination}")
