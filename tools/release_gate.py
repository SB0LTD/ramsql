"""Fail closed until every production release requirement has recorded evidence."""
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

def later(target, version):
    """True when target names a release after version (numeric x.y.z)."""
    if not target:
        return False
    parse = lambda v: tuple(int(n) for n in v.split("-")[0].split("."))
    return parse(target) > parse(version)

def main():
    gates = json.loads((ROOT / "compatibility/release-gates.json").read_text(encoding="utf-8"))
    report = json.loads((ROOT / "compatibility/postgres-report.json").read_text(encoding="utf-8"))
    version = re.search(r'pub const version = "([^"]+)"',
                        (ROOT / "src/root.sig").read_text(encoding="utf-8")).group(1)
    # A gate the release declaration defers to a later version does not block
    # this one; it still blocks once the source reaches that version.
    deferred = [item["id"] for item in gates["gates"] if item["status"] != "passed"
                and later(item.get("deferred_to"), version)]
    blocked = [item["id"] for item in gates["gates"]
               if item["status"] != "passed" and item["id"] not in deferred]
    # A compatibility report with no probes is never evidence of parity.
    probes = report.get("probes", [])
    mismatches = sum(not probe.get("match", False) for probe in probes)
    if not probes or mismatches:
        if "postgres_compatibility" not in blocked and "postgres_compatibility" not in deferred:
            blocked.append("postgres_compatibility")
    if gates.get("release_allowed") is not True and "readiness_declaration" not in blocked:
        blocked.append("readiness_declaration")
    print(json.dumps({"production_release_allowed": not blocked,
                      "compatibility_probes": len(probes), "compatibility_gaps": mismatches,
                      "deferred_gates": deferred, "blocked_gates": blocked}, indent=2))
    return 1 if blocked else 0

if __name__ == "__main__":
    sys.exit(main())
