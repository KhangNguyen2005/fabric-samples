#!/usr/bin/env python3
"""Verify saved report coverage, accounting, hashes and local evidence links."""
import argparse
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href")


def verify(batch):
    plan = json.loads((batch / "live-plan.json").read_text())
    rows = json.loads((batch / "report.json").read_text())
    expected = {(p, n) for p in plan["config"]["profiles"] for n in plan["config"]["users"]}
    assert {(r["profile"], r["users"]) for r in rows} == expected, "matrix coverage mismatch"
    assert len(rows) == len(expected), "duplicate or missing cases"
    assert not any(r["status"] in {"PENDING", "ERROR"} for r in rows), "unfinished evidence"
    for row in rows:
        assert row["attempts"] + row["missed"] == plan["config"]["transactions_per_case"]
        assert row["valid"] + row["invalid"] + row["not_submitted"] + row["unresolved"] == row["attempts"]
        assert not row["integrity_errors"], row["integrity_errors"]
        manifest = json.loads((batch / row["case"] / "manifest.json").read_text())
        assert manifest["network_shaping"] is True
        assert manifest["declared_network_profile"] == row["profile"]
    for relative, digest in json.loads((batch / "source-sha256.json").read_text()).items():
        assert hashlib.sha256((batch / "source" / relative).read_bytes()).hexdigest() == digest
    for relative, digest in json.loads((batch / "report-generator-sha256.json").read_text()).items():
        assert hashlib.sha256((batch / "report-generator-source" / relative).read_bytes()).hexdigest() == digest
    assert json.loads((batch / "cleanup.json").read_text())["shaping_removed"] is True
    parser = Links()
    parser.feed((batch / "report.html").read_text(encoding="utf-8"))
    for link in parser.links:
        assert (batch / link).is_file(), f"Broken local evidence link: {link}"
    result = {"cases": len(rows), "passed": sum(r["status"] == "PASS" for r in rows),
              "incomplete": sum(r["status"] == "INCOMPLETE" for r in rows),
              "attempts": sum(r["attempts"] for r in rows), "valid": sum(r["valid"] for r in rows),
              "invalid": sum(r["invalid"] for r in rows), "unresolved": sum(r["unresolved"] for r in rows),
              "missed_slots": sum(r["missed"] for r in rows), "matching_states": sum(r["matching_states"] for r in rows),
              "source_hashes_verified": True, "report_links_verified": len(parser.links), "shaping_removed": True}
    (batch / "report-verification.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.batch), indent=2))
