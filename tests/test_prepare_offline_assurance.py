"""Synthetic negative and positive tests for static package scan admission."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

SPEC = importlib.util.spec_from_file_location("prepare_offline_assurance", Path(__file__).resolve().parents[1] / "scripts/prepare_offline_assurance.py")
p = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(p)
SHA = "1" * 40


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    return output.getvalue()


def bundle(*, unsafe=False, wrong_identity=False, wrong_source=False, wrong_inventory=False, tamper=False, extra=False):
    wheel_name = "fictional-1.0-py3-none-any.whl"
    wheel_entries = [("fictional-1.0.dist-info/METADATA", b"Name: fictional\nVersion: 1.0\n\n"),
                     ("fictional/native.so", b"\x7fELFfixture")]
    if unsafe:
        wheel_entries.append(("../outside", b"unsafe"))
    if wrong_identity:
        wheel_entries[0] = (wheel_entries[0][0], b"Name: wrong\nVersion: 1.0\n\n")
    wheel = archive(wheel_entries)
    source = b"fictional source"
    evidence = {"commit": "2" * 40 if wrong_source else SHA, "archive_sha256": p.digest(source)}
    installed = {"source_sha": SHA, "source_archive_sha256": p.digest(source), "components": [
        {"name": "fictional", "version": "1.0", "wheel": wheel_name,
         "wheel_sha256": "f" * 64 if wrong_inventory else p.digest(wheel)}]}
    rows = [("jireh-source.tar", source), ("source-evidence.json", json.dumps(evidence).encode()),
            ("installed-python-components.json", json.dumps(installed).encode()), ("wheels/" + wheel_name, wheel)]
    if extra:
        rows.append(("unexpected.txt", b"extra"))
    checksums = "".join(f"{p.digest(data)}  {name}\n" for name, data in rows).encode()
    if tamper:
        rows[0] = (rows[0][0], b"changed")
    return archive(rows + [("SHA256SUMS", checksums)])


class PrepareTests(unittest.TestCase):
    def inspect(self, raw, sha=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "bundle.zip"
            path.write_bytes(raw)
            report = p.prepare(path, sha or p.digest(raw), SHA, root / "wheels")
            self.assertTrue((root / "wheels/fictional-1.0-py3-none-any.whl/fictional/native.so").is_file())
            return report

    def test_verified_fixture(self):
        result = self.inspect(bundle())
        self.assertEqual(result["verified_checksum_entries"], 4)
        self.assertEqual(result["components"][0]["native_elf_objects"], 1)
        self.assertFalse(result["commercial_release_authorized"])

    def test_invalid_evidence_rejected(self):
        for flag in ("unsafe", "wrong_identity", "wrong_source", "wrong_inventory", "tamper", "extra"):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                self.inspect(bundle(**{flag: True}))

    def test_wrong_outer_digest(self):
        with self.assertRaisesRegex(ValueError, "Artifact digest"):
            self.inspect(bundle(), "f" * 64)


if __name__ == "__main__":
    unittest.main()
