"""Synthetic archive and trust-boundary tests; no signing authority or network."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "verify_candidate_provenance", Path(__file__).resolve().parents[1] / "scripts/verify_candidate_provenance.py")
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)

SOURCE, TREE, WORKFLOW = "1" * 40, "2" * 40, "3" * 40
IDENTITY = "https://github.com/owner/private-build/.github/workflows/release.yml@refs/heads/main"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(path, *, source=SOURCE, tree=TREE, extras=(), corrupt=False, omit=(), claim=False,
            wheel_binding=None, native_binding=None):
    records = {"jireh-source.tar": b"source fixture", "requirements-candidate.txt": b"fixture lock",
               "ACCEPTANCE-HOLD.txt": b"fictional only",
               "native/libpq.so.5": b"pq", "native/libssl.so.3": b"ssl", "native/libcrypto.so.3": b"crypto",
               "wheels/psycopg_c-1.whl": b"driver", "wheels/cryptography-1.whl": b"crypto wheel"}
    native = {n.split("/")[1]: sha(data) for n, data in records.items() if n.startswith("native/")}
    if native_binding is not None:
        native["libpq.so.5"] = native_binding
    wheels = [{"name": n, "file": f, "sha256": sha(records["wheels/" + f])}
              for n, f in (("psycopg-c", "psycopg_c-1.whl"), ("cryptography", "cryptography-1.whl"))]
    if wheel_binding is not None:
        wheels[0]["sha256"] = wheel_binding
    records["source-evidence.json"] = json.dumps({"schema": 1, "commit": source, "tree": tree,
        "archive_sha256": sha(records["jireh-source.tar"]), "authorizes_deployment": False}).encode()
    records["candidate-manifest.json"] = json.dumps({"schema": 1, "source_commit": source,
        "source_archive_sha256": sha(records["jireh-source.tar"]),
        "candidate_lock_sha256": sha(records["requirements-candidate.txt"]),
        "native_sha256": native, "wheel_components": wheels,
        "commercial_release_authorized": claim}).encode()
    records = {n: data for n, data in records.items() if n not in omit}
    records["SHA256SUMS"] = "".join(sha(data) + "  ./" + n + "\n" for n, data in records.items()).encode()
    if corrupt:
        records["jireh-source.tar"] = b"changed"
    with tarfile.open(path, "w:gz") as archive:
        for name, data in list(records.items()) + list(extras):
            item = tarfile.TarInfo("./" + name)
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = self.root / "candidate.tar.gz"
        self.bundle = self.root / "bundle.json"
        self.bundle.write_text("{}")
        self.cosign = self.root / "cosign"
        self.cosign.write_bytes(b"synthetic executable")
        self.addCleanup(patch.stopall)
        patch.object(v, "COSIGN_SHA256", v.digest(self.cosign)).start()

    def check(self, **overrides):
        args = dict(path=self.archive, bundle=self.bundle, cosign=self.cosign,
                    expected_hash=v.digest(self.archive), source=SOURCE, tree=TREE,
                    identity=IDENTITY, workflow_sha=WORKFLOW)
        return v.verify(**(args | overrides))

    def test_signature_binds_actual_archive_and_exact_workflow(self):
        fixture(self.archive)
        with patch.object(v.subprocess, "run") as run:
            result = self.check()
        command = run.call_args.args[0]
        self.assertEqual(command[-1], str(self.archive))
        self.assertIn("--certificate-identity=" + IDENTITY, command)
        self.assertIn("--certificate-github-workflow-sha=" + WORKFLOW, command)
        self.assertIn("--certificate-oidc-issuer=" + v.ISSUER, command)
        self.assertEqual(command[-2], "--")
        self.assertTrue(run.call_args.kwargs["check"])
        self.assertEqual(result["result"], "AUTHENTICATED_PACKAGE_ONLY")
        self.assertFalse(result["commercial_release_authorized"])

    def test_tampered_archive_rejected_before_cosign(self):
        fixture(self.archive)
        trusted = v.digest(self.archive)
        self.archive.write_bytes(self.archive.read_bytes() + b"changed")
        with patch.object(v.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "outer archive"):
            self.check(expected_hash=trusted)
        run.assert_not_called()

    def test_signature_failure_rejected(self):
        fixture(self.archive)
        with patch.object(v.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "cosign")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.check()

    def test_wrong_cosign_binary_rejected(self):
        fixture(self.archive)
        self.cosign.write_bytes(b"changed")
        with patch.object(v.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "Cosign"):
            self.check()
        run.assert_not_called()

    def test_reject_workflow_sha_option_injection(self):
        fixture(self.archive)
        for value in ("--insecure-ignore-tlog", "-" + "a" * 39, "a" * 39, "a" * 40 + "\n"):
            with self.subTest(value=value), patch.object(v.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "workflow SHA"):
                    self.check(workflow_sha=value)
                run.assert_not_called()

    def test_reject_untrusted_identity_patterns(self):
        fixture(self.archive)
        for identity in (".*", IDENTITY.replace("/main", "/other"), "https://example.com"):
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, "workflow identity"):
                self.check(identity=identity)

    def test_reject_missing_or_wrong_source_records(self):
        for options in ({"source": "4" * 40}, {"tree": "5" * 40}, {"omit": ("source-evidence.json",)},
                        {"claim": True}, {"corrupt": True}, {"native_binding": "0" * 64},
                        {"wheel_binding": "0" * 64}):
            with self.subTest(options=options), patch.object(v.subprocess, "run"):
                fixture(self.archive, **options)
                with self.assertRaises(ValueError):
                    self.check()

    def test_reject_unlisted_duplicate_and_traversal(self):
        for name in ("unexpected", "jireh-source.tar", "../escape"):
            with self.subTest(name=name), patch.object(v.subprocess, "run"):
                fixture(self.archive, extras=((name, b"extra"),))
                with self.assertRaises(ValueError):
                    self.check()


if __name__ == "__main__":
    unittest.main()
