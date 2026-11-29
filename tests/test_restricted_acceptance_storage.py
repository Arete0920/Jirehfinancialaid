"""Adapter selection contracts, not evidence of a running malware scanner."""
from importlib import import_module
from pathlib import Path
import unittest
from unittest.mock import patch

import test_restricted_acceptance_config as fixtures
import test_restricted_acceptance_admission as admission_fixtures


class RestrictedAcceptanceStorageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RestrictedAcceptanceConfigTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def factory(self):
        try:
            return import_module("jireh.runtime.restricted_storage").build_restricted_document_backend
        except ImportError:
            self.fail("Restricted external document backend factory is missing")

    def test_real_clamd_adapter_fails_closed_and_never_creates_a_fallback_store(self):
        from jireh.financial_aid.local_encrypted_backend import PrivateDocumentStorageError

        config = self.fixture.read()
        backend = self.factory()(config)
        before = set(Path(self.fixture.directory.name).iterdir())
        with patch("jireh.financial_aid.clamav_instream.socket.create_connection",
                   side_effect=OSError("fixture unavailable")) as connect:
            with self.assertRaisesRegex(PrivateDocumentStorageError, "restricted_scanner_unavailable"):
                backend.inspect(b"%PDF-1.4\nFICTIONAL SAMPLE\n%%EOF\n")
        connect.assert_called_once()
        self.assertEqual(connect.call_args.args[0], ("127.0.0.1", 3310))
        self.assertEqual(set(Path(self.fixture.directory.name).iterdir()), before)
        self.assertEqual(list(self.fixture.storage.iterdir()), [])

    def test_operator_and_unconfigured_backend_are_rejected(self):
        from jireh.financial_aid.local_encrypted_backend import PrivateDocumentStorageError

        config = self.fixture.read("operator", {"JIREH_ALLOWED_HOSTS": "operations.example.invalid"})
        with self.assertRaisesRegex(PrivateDocumentStorageError, "restricted_storage_unavailable"):
            self.factory()(config)
        with self.assertRaises(PrivateDocumentStorageError):
            self.factory()(None)

    def test_profile_storage_stays_unavailable_before_reviewed_admission(self):
        case = admission_fixtures.RestrictedAcceptanceAdmissionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        result = case.run_profile("customer", """
import json, django
django.setup()
from unittest.mock import patch
from jireh.financial_aid.local_encrypted_backend import PrivateDocumentStorageError
from jireh.runtime.restricted_storage import restricted_document_backend
with patch('jireh.runtime.restricted_storage.build_restricted_document_backend') as build:
    try:
        restricted_document_backend()
        blocked = False
    except PrivateDocumentStorageError as error:
        blocked = str(error) == 'restricted_storage_unavailable'
    print(json.dumps({'blocked': blocked, 'construction_attempted': build.called}))
""")
        self.assertEqual(result, {"blocked": True, "construction_attempted": False})


if __name__ == "__main__":
    unittest.main()
