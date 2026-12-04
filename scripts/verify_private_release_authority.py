"""Authorize an exact private release caller using protected source approval.

Run this from trusted source, independently of private workflow outputs.
An approval is not commercial authorization or a signature verification.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess

SOURCE = "Arete0920/Jirehfinancialaid"
OWNER = "Arete0920"
WORKFLOW = ".github/workflows/jireh-private-release.yml"
APPROVAL = "docs/PRIVATE_NATIVE_CALLER_APPROVAL.sha256"
REQUIRED = {
    "Python 3.12 contracts and repository hygiene",
    "Django 5.2 school and household database tests",
    "PostgreSQL 16 migrations and integrity evidence",
    "SonarCloud Code Analysis",
    "Synthetic localhost Chromium browser E2E",
    "Repository presentation and attribution",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def approval_digest(repo, repo_id, sha):
    require(isinstance(repo, str) and re.fullmatch(r"Arete0920/[A-Za-z0-9_.-]+", repo)
            and repo.lower() != SOURCE.lower(), "invalid private caller name")
    require(type(repo_id) is int and repo_id > 0 and exact_sha(sha), "invalid caller identity")
    value = f"jireh-private-caller-v1\n{repo_id}\n{repo}\n{sha}\n{WORKFLOW}\n"
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def require_main(branch, sha, protected=False):
    require(branch["name"] == "main" and branch["commit"]["sha"] == sha,
            "main changed or wrong commit")
    if protected:
        require(branch["protected"] is True, "source main is not protected")


def authorize(api, repo, caller_sha, source_sha):
    require(exact_sha(caller_sha) and exact_sha(source_sha), "exact commit SHAs required")
    require(isinstance(repo, str) and re.fullmatch(r"Arete0920/[A-Za-z0-9_.-]+", repo)
            and repo.lower() != SOURCE.lower(), "invalid caller repository")
    require_main(api(f"repos/{SOURCE}/branches/main"), source_sha, protected=True)
    private = api(f"repos/{repo}")
    require(private["full_name"] == repo and private["owner"]["login"] == OWNER
            and private["private"] is True and private["default_branch"] == "main",
            "caller must be the private owner-controlled repository")
    require_main(api(f"repos/{repo}/branches/main"), caller_sha)
    record = api(f"repos/{SOURCE}/contents/{APPROVAL}?ref={source_sha}")
    require(record["type"] == "file" and record["encoding"] == "base64", "invalid approval record")
    raw = base64.b64decode("".join(record["content"].splitlines()), validate=True)
    require(re.fullmatch(rb"[0-9a-f]{64}\n", raw) is not None, "invalid approval digest")
    require(raw.decode("ascii").strip() == approval_digest(repo, private["id"], caller_sha),
            "caller commit has no protected-source approval")
    checks = api(f"repos/{SOURCE}/commits/{source_sha}/check-runs?per_page=100")
    runs = checks["check_runs"]
    require(checks["total_count"] == len(runs), "incomplete source check inventory")
    for name in REQUIRED:
        matched = [run for run in runs if run["name"] == name]
        require(len(matched) == 1 and matched[0]["head_sha"] == source_sha
                and matched[0]["status"] == "completed" and matched[0]["conclusion"] == "success",
                "source check not passed: " + name)
    # A second read denies moves or visibility changes during authorization.
    require_main(api(f"repos/{SOURCE}/branches/main"), source_sha, protected=True)
    latest = api(f"repos/{repo}")
    require(all(latest[key] == private[key] for key in ("id", "full_name", "private", "default_branch"))
            and latest["owner"]["login"] == OWNER, "private repository identity changed")
    require_main(api(f"repos/{repo}/branches/main"), caller_sha)
    return {"result": "AUTHORIZED_CALLER_ONLY", "source_commit": source_sha,
            "workflow_sha": caller_sha,
            "workflow_identity": f"https://github.com/{repo}/{WORKFLOW}@refs/heads/main",
            "commercial_release_authorized": False}


def github_api(path):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "GET", path],
                            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--caller-repo", required=True)
    parser.add_argument("--caller-sha", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--runner", action="store_true", help="also require exact dispatch context")
    args = parser.parse_args()
    try:
        if args.runner:
            expected = {"GITHUB_REPOSITORY": args.caller_repo,
                        "GITHUB_SHA": args.caller_sha, "GITHUB_WORKFLOW_SHA": args.caller_sha,
                        "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
                        "GITHUB_WORKFLOW_REF": f"{args.caller_repo}/{WORKFLOW}@refs/heads/main"}
            require(all(os.environ.get(k) == v for k, v in expected.items()), "wrong dispatch context")
        receipt = authorize(github_api, args.caller_repo, args.caller_sha, args.source_sha)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print(json.dumps({"result": "HOLD", "commercial_release_authorized": False}))
        return 2
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
