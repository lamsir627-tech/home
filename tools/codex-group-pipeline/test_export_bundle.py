"""Public bundle boundaries, byte integrity, and deterministic archive tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile


MODULE_PATH = Path(__file__).with_name("export_bundle.py")


class ExportBundleTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE_PATH.is_file(), "bundle exporter is missing")
        spec = importlib.util.spec_from_file_location("export_bundle_under_test", MODULE_PATH)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.temporary = tempfile.TemporaryDirectory(prefix="pipeline-export-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.source = self.root / "runtime"
        self.destination = self.root / "visible-delivery"
        for relative in self.module.PUBLIC_FILES:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("public fixture: " + relative + "\n").encode("utf-8"))

    def test_exports_only_explicit_public_files_and_real_bytes(self):
        private = (
            "config.json", "installation.json", "deployment-report.json",
            ".state/jobs/private.json", "logs/private.log", "evidence/raw.jsonl",
            "projects/yunsi-episode1.json", "yunsi_adapter.py", "setup_project.py",
            "toolchain-lock-r2.json", "toolchain-lock-r2.backups/private.py",
            "credentials.json", "signing-key.pem", "templates/local-config.json",
        )
        for relative in private:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"PRIVATE_SENTINEL_NOT_FOR_EXPORT")
        result = self.module.export_bundle(self.source, self.destination)
        manifest = json.loads((self.destination / "manifest.json").read_bytes())
        self.assertEqual(result["sourceFiles"], len(self.module.PUBLIC_FILES))
        self.assertEqual(len(manifest["files"]), len(self.module.PUBLIC_FILES) + 1)
        exported = set()
        for entry in manifest["files"]:
            relative = entry["relativePath"]
            exported.add(relative)
            content = (self.destination / relative).read_bytes()
            self.assertEqual(hashlib.sha256(content).hexdigest(), entry["sha256"])
            self.assertEqual(len(content), entry["sizeBytes"])
            if relative.startswith("pipeline/"):
                source = (self.source / relative.removeprefix("pipeline/")).resolve()
                self.assertEqual(entry["sourcePath"], str(source))
                self.assertEqual(content, source.read_bytes())
        self.assertEqual(exported, {"README_DEPLOYMENT.md"} | {
            "pipeline/" + relative for relative in self.module.PUBLIC_FILES})
        with zipfile.ZipFile(result["archive"]) as archive:
            self.assertEqual(set(archive.namelist()), exported | {"manifest.json"})
            for relative in archive.namelist():
                self.assertEqual(archive.read(relative), (self.destination / relative).read_bytes())
                self.assertNotIn(b"PRIVATE_SENTINEL_NOT_FOR_EXPORT", archive.read(relative))

    def test_repeated_export_has_identical_manifest_and_zip(self):
        first = self.module.export_bundle(self.source, self.destination)
        manifest_before = (self.destination / "manifest.json").read_bytes()
        zip_before = Path(first["archive"]).read_bytes()
        self.module.export_bundle(self.source, self.destination)
        self.assertEqual(manifest_before, (self.destination / "manifest.json").read_bytes())
        self.assertEqual(zip_before, Path(first["archive"]).read_bytes())

    def test_missing_public_source_fails_before_creating_delivery(self):
        (self.source / self.module.PUBLIC_FILES[-1]).unlink()
        with self.assertRaises(FileNotFoundError):
            self.module.export_bundle(self.source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_rejects_unsafe_or_private_allowlist_entries(self):
        bad_entries = (
            "../outside.py", "/absolute.py", "C:/absolute.py", "controller.py/../secret.py",
            "config.json", ".state/job.json", "logs/run.log", "evidence/token.txt",
            "projects/yunsi-episode1.json", "toolchain-lock-r2.json",
            "toolchain-lock-r2.backups/worker.py", "signing-key.pem",
            "templates/credentials.example.json", "templates/local-config.json",
            "new_unreviewed_file.py", "controller.py\\..\\secret.py",
        )
        for entry in bad_entries:
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.module.validate_public_files((entry,))
        with self.assertRaises(ValueError):
            self.module.validate_public_files(("controller.py", "controller.py"))

    def test_private_paths_stay_blocked_if_accidentally_added_to_allowlist(self):
        for relative in ("config.json", ".state/private.json", "toolchain-lock-r2.json",
                         "templates/credentials.example.json", "signing-key.pem"):
            with self.subTest(relative=relative), mock.patch.object(
                    self.module, "PUBLIC_FILES", self.module.PUBLIC_FILES + (relative,)):
                with self.assertRaises(ValueError):
                    self.module.validate_public_files((relative,))

    def test_rejects_symlink_source_even_when_target_is_in_runtime(self):
        selected = self.source / self.module.PUBLIC_FILES[0]
        target = self.source / "other-public.py"
        target.write_bytes(b"not the selected regular file")
        selected.unlink()
        try:
            selected.symlink_to(target)
        except OSError as error:
            self.skipTest(f"symlink unavailable: {error}")
        with self.assertRaises(ValueError):
            self.module.export_bundle(self.source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_rejects_destination_inside_runtime(self):
        with self.assertRaises(ValueError):
            self.module.export_bundle(self.source, self.source / "copied-runtime")

    def test_rejects_linked_output_without_writing_outside_delivery(self):
        self.destination.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        try:
            (self.destination / "pipeline").symlink_to(elsewhere, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink unavailable: {error}")
        with self.assertRaises(ValueError):
            self.module.export_bundle(self.source, self.destination)
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
