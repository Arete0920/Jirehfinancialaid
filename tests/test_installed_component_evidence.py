"""Offline tests of installed-component evidence and notice identification."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

_PATH = Path(__file__).resolve().parents[1] / "scripts/inspect_installed_components.py"
_SPEC = importlib.util.spec_from_file_location("inspect_installed_components", _PATH)
inventory = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(inventory)

SOURCE = {"commit": "a" * 40, "archive_sha256": "b" * 64}
TEXT = ("Metadata-Version: 2.4\nName: Example_Pkg\nVersion: 1.0\n"
        "License-Expression: MIT\nLicense-File: LICENSE\n\nExample\n")
PIP = "Name: pip\nVersion: 25.0\n"


class InstalledComponentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def wheel(self, name="example.whl", text=TEXT, extra=None):
        path = self.root / name
        with ZipFile(path, "w") as archive:
            archive.writestr("example_pkg-1.0.dist-info/METADATA", text)
            archive.writestr("example_pkg-1.0.dist-info/licenses/LICENSE", "Fictional notice")
            if extra:
                archive.writestr(*extra)
        return path

    def test_matching_installed_metadata_and_notice(self):
        path = self.wheel()
        report = inventory.build_inventory([path], [TEXT, PIP], SOURCE)
        component, = report["components"]
        self.assertEqual(component["name"], "example-pkg")
        self.assertEqual(component["version"], "1.0")
        self.assertEqual(component["declared_license_expressions"], ["MIT"])
        self.assertEqual(component["declared_license_files"], ["LICENSE"])
        self.assertEqual(len(component["wheel_notice_files"]), 1)
        self.assertEqual(len(component["wheel_notice_files"][0]["sha256"]), 64)
        self.assertEqual(len(component["wheel_sha256"]), 64)
        self.assertEqual(report["environment_bootstrap_tools"][0]["name"], "pip")
        self.assertEqual(report["source_sha"], SOURCE["commit"])
        self.assertFalse(report["license_clearance_established"])
        self.assertFalse(report["authorizes_release"])

    def test_missing_changed_or_unexpected_installation_fails(self):
        path = self.wheel()
        for installed in ([], [TEXT.replace("1.0", "2.0")],
                          [TEXT.replace("MIT", "BSD-3-Clause")], [TEXT, TEXT],
                          [TEXT, "Name: untracked\nVersion: 1.0\n"]):
            with self.subTest(installed=installed), self.assertRaises(ValueError):
                inventory.build_inventory([path], installed, SOURCE)

    def test_duplicate_and_unsafe_wheel_members_fail(self):
        with self.assertRaises(ValueError):
            inventory.build_inventory([self.wheel(), self.wheel("other.whl")], [TEXT], SOURCE)
        with self.assertRaises(ValueError):
            inventory.inspect_wheel(self.wheel("unsafe.whl", extra=("../outside", "x")))

    def test_missing_license_is_not_clearance(self):
        text = "Name: example-pkg\nVersion: 1.0\n"
        report = inventory.build_inventory([self.wheel(text=text)], [text], SOURCE)
        self.assertEqual(report["components"][0]["declared_license_expressions"], [])
        self.assertFalse(report["license_clearance_established"])

    def test_source_identity_and_empty_wheelhouse_are_required(self):
        with self.assertRaises(ValueError):
            inventory.build_inventory([], [], SOURCE)
        with self.assertRaises(ValueError):
            inventory.build_inventory([self.wheel()], [TEXT], {"commit": "main"})
