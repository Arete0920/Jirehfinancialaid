"""Prepare verified offline wheel contents for isolated software assurance scans."""
import argparse
from email.parser import BytesParser
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

MAX_ARCHIVE = 256 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_MEMBER = 128 * 1024 * 1024
MAX_ENTRIES = 20000


def digest(data):
    return hashlib.sha256(data).hexdigest()


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def indexed_files(archive):
    result = {}
    seen = set()
    total = 0
    for entry in archive.infolist():
        name = entry.filename
        kind = (entry.external_attr >> 16) & 0o170000
        if (name in seen or not name or "\\" in name or ":" in name or "\x00" in name
                or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
                or kind not in (0, 0o100000, 0o040000) or entry.flag_bits & 1
                or entry.file_size > MAX_MEMBER):
            raise ValueError("Unsafe or duplicate archive entry")
        seen.add(name)
        total += entry.file_size
        if total > MAX_TOTAL or len(seen) > MAX_ENTRIES:
            raise ValueError("Archive exceeds inspection bounds")
        if not entry.is_dir():
            if kind == 0o040000:
                raise ValueError("Archive entry type mismatch")
            result[name] = entry
    return result


def prepare(bundle, expected_digest, expected_commit, output):
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest) or not re.fullmatch(r"[0-9a-f]{40}", expected_commit):
        raise ValueError("Trusted full artifact digest and source SHA required")
    with Path(bundle).open("rb") as stream:
        raw = stream.read(MAX_ARCHIVE + 1)
    if len(raw) > MAX_ARCHIVE or digest(raw) != expected_digest:
        raise ValueError("Artifact digest or size mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = indexed_files(archive)
        required = {"SHA256SUMS", "source-evidence.json", "jireh-source.tar", "installed-python-components.json"}
        if not required <= files.keys():
            raise ValueError("Required artifact evidence missing")
        sums = {}
        for line in archive.read("SHA256SUMS").decode("utf-8").splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
            if not match or match[2] in sums:
                raise ValueError("Invalid checksum inventory")
            sums[match[2]] = match[1]
        if set(sums) != set(files) - {"SHA256SUMS"}:
            raise ValueError("Incomplete checksum inventory")
        for name, sha in sums.items():
            if digest(archive.read(name)) != sha:
                raise ValueError("Internal checksum mismatch")
        source = json.loads(archive.read("source-evidence.json"))
        installed = json.loads(archive.read("installed-python-components.json"))
        if (source["commit"] != expected_commit or installed["source_sha"] != expected_commit
                or source["archive_sha256"] != sums["jireh-source.tar"]
                or installed["source_archive_sha256"] != sums["jireh-source.tar"]):
            raise ValueError("Source provenance mismatch")
        wheels = {name for name in sums if re.fullmatch(r"wheels/[^/]+\.whl", name)}
        if not wheels or set(sums) != (required - {"SHA256SUMS"}) | wheels:
            raise ValueError("Unexpected artifact contents")
        inventory = {"wheels/" + c["wheel"]: c for c in installed["components"]}
        if set(inventory) != wheels or len(inventory) != len(installed["components"]):
            raise ValueError("Wheel inventory mismatch")
        output = Path(output)
        output.mkdir(parents=True, exist_ok=False)
        records = []
        expanded = 0
        for name in sorted(wheels):
            item = inventory[name]
            if item["wheel_sha256"] != sums[name]:
                raise ValueError("Installed inventory digest mismatch")
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as wheel:
                members = indexed_files(wheel)
                metadata = [n for n in members if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
                if len(metadata) != 1:
                    raise ValueError("Missing or ambiguous wheel identity")
                meta = BytesParser().parsebytes(wheel.read(metadata[0]), headersonly=True)
                if normalize(meta["Name"]) != normalize(item["name"]) or meta["Version"] != item["version"]:
                    raise ValueError("Wheel identity mismatch")
                expanded += sum(entry.file_size for entry in members.values())
                if expanded > MAX_TOTAL:
                    raise ValueError("Combined wheel expansion limit exceeded")
                native = 0
                for member in sorted(members):
                    data = wheel.read(member)
                    native += data.startswith(b"\x7fELF")
                    dest = output / Path(name).name / member
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("xb") as stream:
                        stream.write(data)
                records.append({"name": normalize(item["name"]), "version": item["version"],
                                "wheel_sha256": sums[name], "native_elf_objects": native})
    if len({record["name"] for record in records}) != len(records):
        raise ValueError("Duplicate distribution identity")
    return {"source_commit": expected_commit, "bundle_sha256": expected_digest,
            "verified_checksum_entries": len(sums), "components": records,
            "scope": "expanded wheel contents only; no application installation or runtime scan",
            "commercial_release_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.bundle, args.sha256, args.commit, args.output), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
