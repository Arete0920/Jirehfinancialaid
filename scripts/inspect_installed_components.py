"""Inventory the actual offline acceptance installation and wheel notices."""

from email.parser import Parser
import hashlib
from importlib import metadata
import json
from pathlib import Path, PurePosixPath
import platform
import re
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "artifacts" / "offline-bundle"


def digest_text(text):
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")).hexdigest()


def metadata_record(text):
    if not isinstance(text, str):
        raise ValueError("Missing distribution metadata")
    fields = Parser().parsestr(text)
    names, versions = fields.get_all("Name", []), fields.get_all("Version", [])
    if (len(names) != 1 or len(versions) != 1
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", names[0])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*", versions[0])):
        raise ValueError("Invalid distribution identity")
    return {
        "name": re.sub(r"[-_.]+", "-", names[0]).lower(),
        "version": versions[0],
        "metadata_sha256_normalized": digest_text(text),
        "declared_license_expressions": fields.get_all("License-Expression", []),
        "declared_legacy_licenses": fields.get_all("License", []),
        "license_classifiers": [value for value in fields.get_all("Classifier", [])
                                if value.startswith("License ::")],
        "declared_license_files": fields.get_all("License-File", []),
    }


def inspect_wheel(path):
    with path.open("rb") as stream:
        wheel_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate wheel members")
        if any(PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
               or "\\" in name for name in names):
            raise ValueError("Unsafe wheel member")
        matches = [name for name in names if len(PurePosixPath(name).parts) == 2
                   and name.endswith(".dist-info/METADATA")]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous wheel metadata")
        member = matches[0]
        if archive.getinfo(member).file_size > 8_000_000:
            raise ValueError("Oversized wheel metadata")
        record = metadata_record(archive.read(member).decode("utf-8"))
        prefix = member.rsplit("/", 1)[0] + "/"
        declared = set(record["declared_license_files"])
        notices = []
        for name in sorted(names):
            if not name.startswith(prefix) or name.endswith("/"):
                continue
            relative = name[len(prefix):]
            basename = PurePosixPath(relative).name.upper()
            if (not relative.startswith("licenses/") and relative not in declared
                    and not basename.startswith(("LICENSE", "LICENCE", "NOTICE", "COPYING", "COPYRIGHT"))):
                continue
            with archive.open(name) as stream:
                notice_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            notices.append({"member": name, "sha256": notice_digest})
        record.update(wheel=path.name, wheel_sha256=wheel_digest, wheel_notice_files=notices)
    return record


def build_inventory(wheels, installed_metadata, source):
    sha = source.get("commit")
    archive_sha = source.get("archive_sha256")
    if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not isinstance(archive_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", archive_sha)):
        raise ValueError("Invalid source evidence")
    declared_wheels = {}
    for wheel in sorted(wheels):
        record = inspect_wheel(wheel)
        if record["name"] in declared_wheels:
            raise ValueError("Ambiguous wheel identity")
        declared_wheels[record["name"]] = record
    if not declared_wheels:
        raise ValueError("Empty wheelhouse")

    installed = {}
    for text in installed_metadata:
        record = metadata_record(text)
        if record["name"] in installed:
            raise ValueError("Ambiguous installed distribution")
        installed[record["name"]] = record
    missing = set(declared_wheels) - set(installed)
    extras = set(installed) - set(declared_wheels)
    if missing or extras - {"pip", "setuptools", "wheel"}:
        raise ValueError("Installed environment differs from acceptance wheelhouse")
    for name, record in declared_wheels.items():
        actual = installed[name]
        if (actual["version"] != record["version"]
                or actual["metadata_sha256_normalized"] != record["metadata_sha256_normalized"]):
            raise ValueError("Installed metadata differs from downloaded wheel")

    return {
        "schema": 1,
        "source_sha": sha,
        "source_archive_sha256": archive_sha,
        "scope": "Python distributions installed from the offline acceptance wheelhouse",
        "python": platform.python_version(),
        "platform": sys.platform,
        "architecture": platform.machine(),
        "components": [declared_wheels[name] for name in sorted(declared_wheels)],
        "environment_bootstrap_tools": [installed[name] for name in sorted(extras)],
        "license_clearance_established": False,
        "authorizes_release": False,
        "limitations": [
            "License fields are package declarations, not legal conclusions.",
            "Notice digests identify files inside the downloaded wheels; original notices remain in those wheels.",
            "Missing or conflicting declarations and all applicable notice obligations require review.",
            "Installed metadata matching does not verify every installed file or native binary.",
            "Operating-system packages, bundled native-library licenses, browser tooling, workflow actions and source ownership are separate.",
            "This is a preproduction acceptance environment, not a complete customer distribution inventory.",
        ],
    }


def main():
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run inside the dedicated offline acceptance environment")
    source = json.loads((BUNDLE / "source-evidence.json").read_text(encoding="utf-8"))
    with (BUNDLE / "jireh-source.tar").open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != source.get("archive_sha256"):
            raise ValueError("Source archive digest mismatch")
    report = build_inventory(
        (BUNDLE / "wheels").glob("*.whl"),
        (dist.read_text("METADATA") for dist in metadata.distributions()),
        source,
    )
    with (BUNDLE / "installed-python-components.json").open("x", encoding="utf-8") as output:
        output.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print("Installed wheel metadata matched:", len(report["components"]))
    print("License clearance and target acceptance: not established")


if __name__ == "__main__":
    main()
