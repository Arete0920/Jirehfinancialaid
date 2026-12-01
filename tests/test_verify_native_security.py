import importlib.util
import io
import json
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts/verify_native_security.py"
_SPEC = importlib.util.spec_from_file_location("verify_native_security", _PATH)
v = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(v)

COMMIT = "1" * 40


def zip_bytes(entries):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    return b.getvalue()


def wheel(package, openssl, *, meta_name=None, omit_binary=False):
    if package == "cryptography":
        native = "cryptography/hazmat/bindings/_rust.abi3.so"
    else:
        native = "psycopg_binary.libs/libcrypto-a.so.3"
    entries = [(package.replace("-", "_") + "-1.0.dist-info/METADATA", f"Name: {meta_name or package}\nVersion: 1.0\n\n".encode())]
    if not omit_binary:
        binary = b"\x7fELF\x00" + b"\x00".join(f"OpenSSL {ver} 1 Dec 2026".encode() for ver in openssl) + b"\x00"
        entries.append((native, binary))
    return zip_bytes(entries)


def bundle(crypto=("4.0.4",), psy=("3.5.10",), *, extra=(), omit=(), source_commit=COMMIT, tamper=False, no_source=False):
    source = b"fictional test tar placeholder"
    entries = [
        ("jireh-source.tar", source),
        ("source-evidence.json", json.dumps({"commit": source_commit, "archive_sha256": v.sha256(source)}).encode()),
        ("wheels/cryptography-1.0-test.whl", wheel("cryptography", crypto)),
        ("wheels/psycopg_binary-1.0-test.whl", wheel("psycopg-binary", psy)),
    ]
    if no_source:
        entries = [(n, d) for n, d in entries if n != "jireh-source.tar"]
    entries = [(n, d) for n, d in entries if n not in omit] + list(extra)
    sums = "".join(f"{v.sha256(d)}  {n}\n" for n, d in entries).encode()
    if tamper:
        entries[0] = (entries[0][0], b"changed")
    return zip_bytes(entries + [("SHA256SUMS", sums)])


class CheckpointTests(unittest.TestCase):
    def inspect(self, data, *, digest=None, commit=COMMIT):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.zip"
            path.write_bytes(data)
            return v.inspect_bundle(path, digest or v.sha256(data), commit)

    def test_reviewed_floors_not_release_clearance(self):
        result = self.inspect(bundle())
        self.assertEqual(result["result"], "VERSION_FLOORS_MET_ONLY")
        self.assertFalse(result["commercial_release_authorized"])

    def test_current_wheel_version_floors_block(self):
        result = self.inspect(bundle(("4.0.3",), ("3.5.8",)))
        self.assertEqual(result["result"], "HOLD")
        self.assertEqual([f["status"] for f in result["findings"]], ["HOLD_BELOW_SECURITY_FIX_FLOOR"] * 2)

    def test_one_affected_wheel_is_enough(self):
        self.assertEqual(self.inspect(bundle(("4.0.3",)))["result"], "HOLD")

    def test_new_reviewed_branch(self):
        self.assertEqual(self.inspect(bundle(("4.1.1",)))["result"], "VERSION_FLOORS_MET_ONLY")

    def test_unknown_series_is_held(self):
        result = self.inspect(bundle(("5.0.1",)))
        self.assertEqual(result["findings"][0]["status"], "HOLD_UNREVIEWED_OPENSSL_SERIES")

    def test_missing_banner_is_held(self):
        self.assertEqual(self.inspect(bundle(()))["findings"][0]["status"], "HOLD_UNKNOWN_OR_AMBIGUOUS_VERSION")

    def test_adjacent_conflicting_banners_held(self):
        result = self.inspect(bundle(("4.0.4", "4.0.3")))
        self.assertEqual(result["findings"][0]["observed_openssl_versions"], ["4.0.3", "4.0.4"])
        self.assertEqual(result["findings"][0]["status"], "HOLD_UNKNOWN_OR_AMBIGUOUS_VERSION")

    def test_repeated_identical_banner_not_conflicting(self):
        self.assertEqual(self.inspect(bundle(("4.0.4", "4.0.4")))["result"], "VERSION_FLOORS_MET_ONLY")

    def test_untrusted_outer_digest_fails(self):
        with self.assertRaisesRegex(v.Hold, "outer SHA-256"):
            self.inspect(bundle(), digest="f" * 64)

    def test_changed_internal_hash_fails(self):
        with self.assertRaisesRegex(v.Hold, "internal package checksum"):
            self.inspect(bundle(tamper=True))

    def test_wrong_commit_fails(self):
        with self.assertRaisesRegex(v.Hold, "source commit"):
            self.inspect(bundle(source_commit="2" * 40))

    def test_missing_source_tar_fails(self):
        with self.assertRaisesRegex(v.Hold, "required package provenance"):
            self.inspect(bundle(no_source=True))

    def test_missing_wheel_fails(self):
        with self.assertRaisesRegex(v.Hold, "exactly one Linux wheel"):
            self.inspect(bundle(omit=("wheels/cryptography-1.0-test.whl",)))

    def test_multiple_wheels_fail(self):
        with self.assertRaisesRegex(v.Hold, "exactly one Linux wheel"):
            self.inspect(bundle(extra=(("wheels/cryptography-2.0-test.whl", wheel("cryptography", ("4.0.4",))),)))

    def test_path_traversal_fails(self):
        with self.assertRaisesRegex(v.Hold, "unsafe"):
            self.inspect(bundle(extra=(("../outside", b"x"),)))

    def test_duplicate_entry_fails(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with self.assertRaisesRegex(v.Hold, "duplicate"):
                self.inspect(bundle(extra=(("jireh-source.tar", b"x"),)))

    def test_wrong_wheel_metadata_fails(self):
        with self.assertRaisesRegex(v.Hold, "identity mismatch"):
            v.inspect_wheel(wheel("cryptography", ("4.0.4",), meta_name="different"), "cryptography")

    def test_missing_native_layout_fails(self):
        with self.assertRaisesRegex(v.Hold, "native layout"):
            v.inspect_wheel(wheel("cryptography", ("4.0.4",), omit_binary=True), "cryptography")


if __name__ == "__main__":
    unittest.main()
