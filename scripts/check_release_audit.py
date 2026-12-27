"""Compare the unfiltered uv audit with the release workflow's dated exceptions."""

import json
import os
import subprocess
import sys


def main() -> int:
    """Fail on audit errors, adverse statuses, new findings or stale exceptions."""
    audit = subprocess.run(  # noqa: S603
        ["uv", "audit", "--frozen", "--no-dev", "--output-format", "json"],  # noqa: S607
        stdout=subprocess.PIPE,
        check=False,
    )
    if audit.returncode not in (0, 1):
        return audit.returncode
    report = json.loads(audit.stdout)
    summary = report["summary"]
    print(summary)
    if (
        not summary["audited_packages"]
        or summary["adverse_statuses"]
        or report["adverse_statuses"]
        or summary["vulnerabilities"] != len(report["vulnerabilities"])
        or audit.returncode != int(bool(report["vulnerabilities"]))
    ):
        print("Incomplete audit or adverse package status", file=sys.stderr)
        return 1

    reviewed = sorted(
        line.partition("#")[0].strip()
        for line in os.environ["REVIEWED_ADVISORIES"].splitlines()
        if line.strip()
    )
    actual = []
    for finding in report["vulnerabilities"]:
        dep = finding["dependency"]
        fixes = ",".join(sorted(finding["fix_versions"])) or "none"
        actual.append(
            f"{dep['name']}=={dep['version']} {finding['display_id']} {fixes}"
        )
    if sorted(actual) != reviewed:
        print("Unreviewed findings:", sorted(set(actual) - set(reviewed)))
        print("Stale exceptions:", sorted(set(reviewed) - set(actual)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
