"""Independently authenticate a retained Jireh native candidate archive.

Run from a trusted checkout, not from the archive being authenticated.
Expected identities and the archive digest must come from trusted records.
A successful result establishes authentication only, not release permission.
"""
import argparse
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

COSIGN_SHA256 = "318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6"
ISSUER = "https://token.actions.githubusercontent.com"
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_METADATA = 4 * 1024 * 1024
MAX_ENTRIES = 20000
METADATA = {"SHA256SUMS", "candidate-manifest.json", "source-evidence.json"}
REQUIRED = METADATA | {"jireh-source.tar", "requirements-candidate.txt", "ACCEPTANCE-HOLD.txt"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def hex_digest(value, size):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % size, value) is not None


def safe_name(value):
    require(isinstance(value, str), "invalid archive name")
    if value.startswith("./"):
        value = value[2:]
    require(re.fullmatch(r"[A-Za-z0-9_.+/-]+", value) is not None
            and all(p not in ("", ".", "..") for p in value.split("/")),
            "unsafe archive name")
    return value


def inspect_archive(path, source, tree):
    hashes, meta, seen = {}, {}, set()
    total = 0
    with tarfile.open(path, "r|gz") as archive:
        for item in archive:
            if item.name == "." and item.isdir():
                require("." not in seen, "duplicate root")
                seen.add(".")
                continue
            name = safe_name(item.name)
            require(name not in seen and len(seen) < MAX_ENTRIES, "duplicate or excessive entries")
            seen.add(name)
            if item.isdir():
                continue
            require(item.isfile() and 0 <= item.size <= MAX_ARCHIVE, "nonregular or oversized member")
            total += item.size
            require(total <= MAX_TOTAL, "archive exceeds uncompressed bound")
            with archive.extractfile(item) as stream:
                if name in METADATA:
                    require(item.size <= MAX_METADATA, "oversized metadata")
                    data = stream.read()
                    require(len(data) == item.size, "truncated metadata")
                    meta[name] = data
                    hashes[name] = hashlib.sha256(data).hexdigest()
                else:
                    hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    require(REQUIRED <= hashes.keys(), "required package records missing")
    listed = {}
    for line in meta["SHA256SUMS"].decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        require(match is not None, "invalid checksum entry")
        name = safe_name(match[2])
        require(name not in listed, "duplicate checksum entry")
        listed[name] = match[1]
    require(listed == {n: h for n, h in hashes.items() if n != "SHA256SUMS"},
            "checksum inventory or digest mismatch")
    evidence = json.loads(meta["source-evidence.json"])
    manifest = json.loads(meta["candidate-manifest.json"])
    require(evidence["schema"] == manifest["schema"] == 1, "unsupported metadata schema")
    require(evidence["commit"] == manifest["source_commit"] == source
            and evidence["tree"] == tree, "source identity mismatch")
    require(evidence["archive_sha256"] == manifest["source_archive_sha256"] == listed["jireh-source.tar"],
            "source archive binding mismatch")
    require(evidence["authorizes_deployment"] is False
            and manifest["commercial_release_authorized"] is False, "unexpected authorization claim")
    require(manifest["candidate_lock_sha256"] == listed["requirements-candidate.txt"],
            "candidate lock binding mismatch")
    native = manifest["native_sha256"]
    require(set(native) == {"libpq.so.5", "libssl.so.3", "libcrypto.so.3"},
            "unexpected native manifest inventory")
    require({"native/" + n: h for n, h in native.items()} ==
            {n: h for n, h in listed.items() if n.startswith("native/")}, "native inventory mismatch")
    wheels = manifest["wheel_components"]
    expected_wheels = {}
    names = set()
    for component in wheels:
        name = component["name"].lower().replace("_", "-")
        filename = safe_name(component["file"])
        require("/" not in filename and filename.endswith(".whl")
                and filename not in expected_wheels and name not in names,
                "invalid or duplicate wheel identity")
        expected_wheels["wheels/" + filename] = component["sha256"]
        names.add(name)
    require(len(expected_wheels) == len(wheels) and "psycopg-c" in names
            and "psycopg-binary" not in names and "cryptography" in names,
            "unexpected alternate native wheel inventory")
    require(expected_wheels == {n: h for n, h in listed.items() if n.startswith("wheels/")},
            "wheel inventory mismatch")
    return len(listed)


def verify(path, bundle, cosign, expected_hash, source, tree, identity, workflow_sha):
    path, bundle, cosign = (Path(p).resolve(strict=True) for p in (path, bundle, cosign))
    require(hex_digest(expected_hash, 64) and hex_digest(source, 40) and hex_digest(tree, 40),
            "trusted full digest, source commit and tree required")
    if re.fullmatch(r"[0-9a-f]{40}", workflow_sha) is None:
        raise ValueError("trusted full workflow SHA required")
    require(isinstance(identity, str) and re.fullmatch(
        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@refs/heads/main",
        identity) is not None, "exact protected workflow identity required")
    require(path.is_file() and 0 < path.stat().st_size <= MAX_ARCHIVE and digest(path) == expected_hash,
            "outer archive digest or size mismatch")
    require(cosign.is_file() and digest(cosign) == COSIGN_SHA256, "unapproved Cosign executable")
    subprocess.run([str(cosign), "verify-blob", "--bundle=" + str(bundle),
                    "--certificate-identity=" + identity, "--certificate-oidc-issuer=" + ISSUER,
                    "--certificate-github-workflow-sha=" + workflow_sha, "--", str(path)],
                   check=True, timeout=180, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    count = inspect_archive(path, source, tree)
    require(digest(path) == expected_hash, "archive changed during verification")
    return {"result": "AUTHENTICATED_PACKAGE_ONLY", "archive_sha256": expected_hash,
            "source_commit": source, "source_tree": tree, "workflow_identity": identity,
            "workflow_sha": workflow_sha, "checksum_entries_verified": count,
            "commercial_release_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--cosign", type=Path, required=True)
    for arg in ("sha256", "source", "tree", "identity", "workflow-sha"):
        parser.add_argument("--" + arg, required=True)
    args = parser.parse_args()
    try:
        result = verify(args.archive, args.bundle, args.cosign, args.sha256,
                        args.source, args.tree, args.identity, args.workflow_sha)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, tarfile.TarError,
            subprocess.SubprocessError):
        print(json.dumps({"result": "HOLD", "commercial_release_authorized": False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
