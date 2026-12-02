#!/usr/bin/env python3
"""Targeted static OpenSSL advisory checkpoint for Jireh's Linux wheel bundle.

No wheel installation, dynamic loading, extraction or deployment. A successful
result is NOT vulnerability, license, runtime, or commercial release clearance.
The reviewed policy is dated 2026-12-01; refresh it for later release decisions.
"""
import argparse
import hashlib
import io
import json
import re
import sys
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

POLICY_DATE = "2026-12-01"
FLOORS = {(3, 5): 10, (4, 0): 4, (4, 1): 1}
REFERENCES = [
    "https://openssl-library.org/news/vulnerabilities-3.5/",
    "https://openssl-library.org/news/vulnerabilities-4.0/",
    "https://www.openwall.com/lists/oss-security/2026/11/24/14",
]
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
BANNER = re.compile(rb"(?:^|(?<=\x00))OpenSSL ([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}) +[0-9]{1,2} [A-Za-z]{3} [0-9]{4}(?=\x00)")
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_MEMBER = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_ENTRIES = 20000


class Hold(ValueError):
    """An input or evidence condition prevented this limited checkpoint."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def archive_index(z):
    result = {}
    total = 0
    for item in z.infolist():
        name = item.filename
        p = PurePosixPath(name)
        mode = (item.external_attr >> 16) & 0o170000
        if (not name or name in result or "\\" in name or p.is_absolute()
                or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
                or mode not in (0, 0o100000, 0o040000)
                or item.flag_bits & 1 or item.file_size > MAX_MEMBER):
            raise Hold("unsafe, duplicate, encrypted or oversized archive entry")
        total += item.file_size
        if total > MAX_TOTAL or len(result) >= MAX_ENTRIES:
            raise Hold("archive exceeds inspection bounds")
        result[name] = item
    return result


def checkpoint_version(banners):
    if len(banners) != 1:
        return "HOLD_UNKNOWN_OR_AMBIGUOUS_VERSION"
    v = tuple(map(int, next(iter(banners)).split(".")))
    floor = FLOORS.get(v[:2])
    if floor is None:
        return "HOLD_UNREVIEWED_OPENSSL_SERIES"
    return "MEETS_2026_12_01_VERSION_FLOOR" if v[2] >= floor else "HOLD_BELOW_SECURITY_FIX_FLOOR"


def inspect_wheel(data, expected_name):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries = archive_index(z)
        meta = [n for n in entries if n.endswith(".dist-info/METADATA")]
        if len(meta) != 1:
            raise Hold("wheel metadata missing or ambiguous")
        m = BytesParser().parsebytes(z.read(meta[0]), headersonly=True)
        package = (m.get("Name") or "").lower().replace("_", "-")
        version = m.get("Version")
        if package != expected_name or not version:
            raise Hold("wheel identity mismatch")
        if package == "cryptography":
            candidates = [n for n in entries if n.startswith("cryptography/hazmat/bindings/_rust.") and n.endswith(".so")]
        else:
            candidates = [n for n in entries if n.startswith("psycopg_binary.libs/libcrypto") and re.search(r"\.so(?:\.[0-9]+)*\Z", n)]
        if len(candidates) != 1:
            raise Hold(f"{package}: expected native layout unavailable or ambiguous")
        binary = z.read(candidates[0])
        if not binary.startswith(b"\x7fELF"):
            raise Hold(f"{package}: expected ELF native component")
        banners = {x.decode("ascii") for x in BANNER.findall(binary)}
        return {
            "package": package, "package_version": version,
            "wheel_sha256": sha256(data), "native_member": candidates[0],
            "native_sha256": sha256(binary), "observed_openssl_versions": sorted(banners),
            "status": checkpoint_version(banners),
        }


def inspect_bundle(path, expected_hash, expected_commit):
    if not HEX64.fullmatch(expected_hash) or not HEX40.fullmatch(expected_commit):
        raise Hold("trusted lowercase GitHub ZIP SHA-256 and full source SHA required")
    with path.open("rb") as stream:
        raw = stream.read(MAX_ARCHIVE + 1)
    if len(raw) > MAX_ARCHIVE or sha256(raw) != expected_hash:
        raise Hold("bundle size or trusted outer SHA-256 mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        entries = archive_index(z)
        if not {"SHA256SUMS", "source-evidence.json", "jireh-source.tar"} <= entries.keys():
            raise Hold("required package provenance missing")
        listed = {}
        for line in z.read("SHA256SUMS").decode("utf-8").splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
            if not match or match[2] in listed:
                raise Hold("invalid or duplicate checksum entry")
            listed[match[2]] = match[1]
        if set(listed) != {n for n, i in entries.items() if not i.is_dir()} - {"SHA256SUMS"}:
            raise Hold("checksum inventory does not cover archive exactly")
        for name, digest in listed.items():
            if sha256(z.read(name)) != digest:
                raise Hold("internal package checksum mismatch")
        source = json.loads(z.read("source-evidence.json"))
        if source.get("commit") != expected_commit or source.get("archive_sha256") != listed.get("jireh-source.tar"):
            raise Hold("source commit or source archive digest mismatch")
        findings = []
        for package in ("cryptography", "psycopg-binary"):
            prefix = "wheels/" + package.replace("-", "_") + "-"
            candidates = [n for n in listed if n.startswith(prefix) and n.endswith(".whl")]
            if len(candidates) != 1:
                raise Hold(f"{package}: expected exactly one Linux wheel")
            finding = inspect_wheel(z.read(candidates[0]), package)
            finding["wheel"] = candidates[0]
            findings.append(finding)
    matches = all(x["status"] == "MEETS_2026_12_01_VERSION_FLOOR" for x in findings)
    return {
        "policy_as_of": POLICY_DATE, "bundle_sha256": expected_hash,
        "source_commit": expected_commit, "checksum_entries_verified": len(listed),
        "findings": findings, "result": "VERSION_FLOORS_MET_ONLY" if matches else "HOLD",
        "commercial_release_authorized": False,
        "limitations": [
            "Static binary version identifiers are not runtime or upstream build attestations.",
            "Only checks the known embedded OpenSSL versions in the expected Linux binary-wheel layout.",
            "Does not establish vulnerability reachability, absence of other vulnerabilities, native library support, or license clearance.",
            "Distro backports and alternate linked builds need a separate reviewed provenance policy.",
        ],
        "references": REFERENCES,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("bundle", type=Path)
    p.add_argument("--sha256", required=True, help="trusted GitHub artifact ZIP digest")
    p.add_argument("--commit", required=True, help="trusted full Git source SHA")
    args = p.parse_args()
    try:
        result = inspect_bundle(args.bundle, args.sha256, args.commit)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, zipfile.BadZipFile, RuntimeError) as exc:
        result = {"policy_as_of": POLICY_DATE, "result": "HOLD", "error": str(exc), "commercial_release_authorized": False}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["result"] == "VERSION_FLOORS_MET_ONLY" else 2


if __name__ == "__main__":
    sys.exit(main())
