"""Generate an exact-commit, read-only engineering evidence snapshot."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# Expected contexts and integration IDs verified against the active protection
# rule and current check runs on November 30. This inventory is not a ruleset
# evaluator; current protection and release authority remain separate.
CONTEXTS = (
    ("Python 3.12 contracts and repository hygiene", 15368, "Foundation"),
    ("Django 5.2 school and household database tests", 15368, "Foundation"),
    ("PostgreSQL 16 migrations and integrity evidence", 15368, "Foundation"),
    ("SonarCloud Code Analysis", 12526, "Foundation"),
    ("Repository presentation and attribution", 15368, "Release evidence"),
    ("Exact-commit offline source and dependency bundle", 15368, "Release evidence"),
    ("Synthetic localhost Chromium browser E2E", 15368, "Release evidence"),
    ("Current Python dependency public advisory and wheel evidence", 15368, "Release evidence"),
)
# Do not require the bundle itself (circular) or the separately path-filtered
# dependency inventory before building an offline engineering artifact.
BUNDLE_PREREQUISITES = frozenset((
    "Python 3.12 contracts and repository hygiene",
    "Django 5.2 school and household database tests",
    "PostgreSQL 16 migrations and integrity evidence",
    "SonarCloud Code Analysis",
    "Repository presentation and attribution",
    "Synthetic localhost Chromium browser E2E",
))
SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_BYTES = 4_000_000
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "assurance"


def validate_identity(repo, sha):
    if (not REPOSITORY.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/"))
            or not SHA.fullmatch(sha)):
        raise ValueError("Exact repository and commit identity required")


def fetch_checks(repo, sha, token):
    validate_identity(repo, sha)
    if not token:
        raise ValueError("Read-only GitHub token required")
    url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?filter=latest&per_page=100"
    request = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "jireh-assurance-evidence/1.0",
    })
    with urlopen(request, timeout=30) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise ValueError("Oversized check-run evidence")
    return json.loads(payload)


def build_report(repo, sha, payload, observed_at):
    validate_identity(repo, sha)
    if type(payload) is not dict:
        raise ValueError("Invalid check-run evidence")
    runs, count = payload.get("check_runs"), payload.get("total_count")
    # Refuse partial or changing lists instead of treating absent rows as clean.
    if type(runs) is not list or type(count) is not int or count != len(runs) or count > 100:
        raise ValueError("Incomplete check-run evidence")
    ids = set()
    for run in runs:
        if (type(run) is not dict or run.get("head_sha") != sha
                or type(run.get("id")) is not int or run["id"] <= 0
                or run["id"] in ids or type(run.get("name")) is not str
                or type(run.get("app")) is not dict or type(run["app"].get("id")) is not int
                or type(run.get("status")) is not str
                or (run.get("conclusion") is not None and type(run["conclusion"]) is not str)):
            raise ValueError("Malformed or mismatched check run")
        ids.add(run["id"])

    rows = []
    for name, app_id, group in CONTEXTS:
        candidates = [run for run in runs if run["name"] == name and run["app"]["id"] == app_id]
        row = {"context": name, "integration_id": app_id, "group": group}
        if not candidates:
            row["state"] = "NOT OBSERVED"
        elif len(candidates) != 1:
            row["state"] = "AMBIGUOUS"
        else:
            run = candidates[0]
            row.update(check_run_id=run["id"], status=run["status"], conclusion=run.get("conclusion"),
                       evidence_url=f"https://github.com/{repo}/commit/{sha}/checks?check_run_id={run['id']}")
            if run["status"] != "completed":
                row["state"] = "PENDING"
            elif run.get("conclusion") == "success":
                row["state"] = "PASS"
            else:
                row["state"] = "NOT PASSED"
        rows.append(row)
    return {
        "schema": 1, "repository": repo, "source_sha": sha, "observed_at": observed_at,
        "inventory_baseline": "2026-11-30", "checks": rows,
        "all_listed_checks_pass": all(row["state"] == "PASS" for row in rows),
        "authorizes_release": False,
        "limitations": [
            "Snapshot of the listed check contexts only; not an evaluation of current branch protection.",
            "Missing, ambiguous, incomplete, skipped and failed results are never counted as passing.",
            "Check success is not a coverage percentage, a security certification or target acceptance.",
            "Path-filtered workflows may not run for every commit. Obtain same-commit release evidence separately.",
            "Use the production readiness ledger and owner decisions for release authority.",
        ],
    }


def bundle_prerequisite_state(report):
    """Require every independent pre-build context, never infer a missing pass."""
    selected = [row for row in report["checks"] if row["context"] in BUNDLE_PREREQUISITES]
    if (len(selected) != len(BUNDLE_PREREQUISITES)
            or {row["context"] for row in selected} != BUNDLE_PREREQUISITES):
        raise ValueError("Incomplete bundle prerequisite inventory")
    states = {row["state"] for row in selected}
    if states == {"PASS"}:
        return "READY"
    if states & {"AMBIGUOUS", "NOT PASSED"}:
        return "HELD"
    return "PENDING"


def automatic_bundle_admission(repo, sha, token, *, wait_seconds=180, interval_seconds=15,
                               fetch=fetch_checks, sleep=time.sleep, monotonic=time.monotonic):
    """Bounded read-only admission; missing/path-filtered checks leave no artifact.

    The workflow independently verifies that this is a successful same-repo
    foundation push on main and checks out that exact immutable commit.
    """
    deadline = monotonic() + wait_seconds
    while True:
        report = build_report(repo, sha, fetch(repo, sha, token),
                              datetime.now(timezone.utc).isoformat())
        state = bundle_prerequisite_state(report)
        if state != "PENDING" or monotonic() >= deadline:
            return state, report
        sleep(min(interval_seconds, max(0, deadline - monotonic())))


def render_markdown(report):
    lines = [
        "# Jireh engineering assurance snapshot", "",
        f"Source: {report['repository']} @ `{report['source_sha']}`",
        f"Observed: {report['observed_at']}", "",
        "| Area | Check | Result | Evidence |",
        "| --- | --- | --- | --- |",
    ]
    for row in report["checks"]:
        link = f"[Check run]({row['evidence_url']})" if "evidence_url" in row else "—"
        lines.append(f"| {row['group']} | {row['context']} | {row['state']} | {link} |")
    lines.extend([
        "", "All listed checks pass: " + ("yes" if report["all_listed_checks_pass"] else "no"),
        "", "**Release authorization: not granted by this report.**", "",
        *("- " + item for item in report["limitations"]), "",
    ])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--automatic-bundle-admission", action="store_true")
    args = parser.parse_args()
    if args.automatic_bundle_admission:
        state, report = automatic_bundle_admission(args.repo, args.sha, os.environ.get("GITHUB_TOKEN"))
        output = os.environ.get("GITHUB_OUTPUT")
        if not output:
            raise ValueError("Automatic admission requires a workflow output file")
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write("eligible=" + ("true" if state == "READY" else "false") + "\n")
        print("Automatic offline bundle admission: " + state)
        print(render_markdown(report))
        # No artifact is emitted by this job. A held or timed-out decision
        # skips the separate build job rather than claiming it succeeded.
        return 0
    report = build_report(args.repo, args.sha, fetch_checks(args.repo, args.sha, os.environ.get("GITHUB_TOKEN")),
                          datetime.now(timezone.utc).isoformat())
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "engineering-assurance.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown = render_markdown(report)
    (OUTPUT_DIR / "engineering-assurance.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    # Success means the evidence snapshot was collected, not that all checks passed.
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (HTTPError, URLError, ValueError, OSError, TypeError, KeyError) as exc:
        raise SystemExit("Engineering evidence incomplete: " + type(exc).__name__) from None
