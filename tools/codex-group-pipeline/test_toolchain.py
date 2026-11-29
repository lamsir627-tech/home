"""Behavioral tests for the standalone toolchain snapshot manager."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


MODULE_PATH = Path(__file__).with_name("toolchain.py")


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE_PATH.is_file(), "toolchain snapshot implementation is missing")
        spec = importlib.util.spec_from_file_location("toolchain_under_test", MODULE_PATH)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.temporary = tempfile.TemporaryDirectory(prefix="toolchain-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.manifest = self.root / "snapshots" / "release.json"

    def source(self, name="worker.py", content=b"original bytes\x00\xff"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def freeze(self, *files):
        result = self.module.freeze(self.manifest, list(files))
        self.assertTrue(result["eligible"], result)
        return json.loads(self.manifest.read_text(encoding="utf-8"))

    def rewrite_manifest(self, data):
        self.manifest.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.manifest.write_text(json.dumps(data), encoding="utf-8")

    def test_freeze_records_exact_bytes_and_verifies_unchanged_sources(self):
        source = self.source()
        data = self.freeze(source)
        self.assertEqual(data["schemaVersion"], 1)
        self.assertTrue(data["createdAt"].endswith("Z"))
        entry = data["files"][0]
        self.assertEqual(entry["path"], str(source.absolute()))
        self.assertEqual(entry["sha256"], hashlib.sha256(b"original bytes\x00\xff").hexdigest())
        self.assertEqual(entry["sizeBytes"], 16)
        self.assertEqual(Path(entry["backupPath"]).read_bytes(), source.read_bytes())
        self.assertTrue(self.module.verify(self.manifest)["eligible"])

    def test_verify_rejects_changed_source(self):
        source = self.source()
        self.freeze(source)
        source.write_bytes(b"changed")
        result = self.module.verify(self.manifest)
        self.assertFalse(result["eligible"])
        self.assertTrue(result["errors"])

    def test_verify_rejects_missing_source(self):
        source = self.source()
        self.freeze(source)
        source.unlink()
        self.assertFalse(self.module.verify(self.manifest)["eligible"])

    def test_tampered_backup_blocks_every_rollback_destination(self):
        first = self.source("first.py", b"first original")
        second = self.source("second.py", b"second original")
        data = self.freeze(first, second)
        first.write_bytes(b"first changed")
        second.write_bytes(b"second changed")
        backup = Path(data["files"][1]["backupPath"])
        backup.chmod(stat.S_IREAD | stat.S_IWRITE)
        backup.write_bytes(b"tampered")
        backup.chmod(stat.S_IREAD)
        result = self.module.rollback(self.manifest)
        self.assertFalse(result["eligible"])
        self.assertEqual(first.read_bytes(), b"first changed")
        self.assertEqual(second.read_bytes(), b"second changed")

    def test_backup_path_escape_is_rejected_before_restore(self):
        source = self.source()
        data = self.freeze(source)
        escaped = self.root / "unrelated.blob"
        escaped.write_bytes(source.read_bytes())
        data["files"][0]["backupPath"] = str(escaped)
        self.rewrite_manifest(data)
        source.write_bytes(b"changed")
        self.assertFalse(self.module.verify(self.manifest)["eligible"])
        self.assertFalse(self.module.rollback(self.manifest)["eligible"])
        self.assertEqual(source.read_bytes(), b"changed")

    def test_duplicate_input_paths_are_rejected(self):
        source = self.source()
        result = self.module.freeze(self.manifest, [source, source.parent / "." / source.name])
        self.assertFalse(result["eligible"])
        self.assertFalse(self.manifest.exists())

    def test_parent_traversal_input_is_rejected_before_normalization(self):
        source = self.source()
        directory = self.root / "subdirectory"
        directory.mkdir()
        result = self.module.freeze(self.manifest, [directory / ".." / source.name])
        self.assertFalse(result["eligible"])
        self.assertFalse(self.manifest.exists())

    def test_secret_file_names_are_refused_without_creating_snapshot(self):
        for index, name in enumerate(("auth.json", "worker-token.json", "credentials.json", "signing.key", ".env", "keys.json", "secrets/config.json", "workerToken.json", "authConfig.json")):
            with self.subTest(name=name):
                self.manifest = self.root / "snapshots" / f"release{index}.json"
                secret = self.source(name, b"DO NOT COPY")
                result = self.module.freeze(self.manifest, [secret])
                self.assertFalse(result["eligible"], name)
                self.assertFalse(self.manifest.exists())
                self.assertFalse(self.manifest.with_name(self.manifest.stem + ".backups").exists())

    def test_missing_input_is_rejected_before_backup_creation(self):
        source = self.source()
        result = self.module.freeze(self.manifest, [source, self.root / "missing.py"])
        self.assertFalse(result["eligible"])
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.manifest.with_name("release.backups").exists())

    def test_rollback_restores_changed_and_deleted_source_bytes(self):
        first = self.source("first.py", b"first original")
        second = self.source("second.exe", b"\x00\x01\xffbinary")
        self.freeze(first, second)
        first.write_bytes(b"first changed")
        second.unlink()
        result = self.module.rollback(self.manifest)
        self.assertTrue(result["eligible"], result)
        self.assertEqual(first.read_bytes(), b"first original")
        self.assertEqual(second.read_bytes(), b"\x00\x01\xffbinary")
        self.assertTrue(self.module.verify(self.manifest)["eligible"])

    def test_rollback_does_not_replace_matching_files(self):
        source = self.source("engine.exe")
        self.freeze(source)
        before = source.stat().st_mtime_ns
        result = self.module.rollback(self.manifest)
        self.assertTrue(result["eligible"], result)
        self.assertEqual(result["restoredCount"], 0)
        self.assertEqual(source.stat().st_mtime_ns, before)

    @unittest.skipUnless(os.name == "nt", "Windows read-only replacement behavior")
    def test_readonly_destination_blocks_rollback_before_first_replacement(self):
        first = self.source("first.py", b"first original")
        second = self.source("second.py", b"second original")
        self.freeze(first, second)
        first.write_bytes(b"first changed")
        second.write_bytes(b"second changed")
        second.chmod(stat.S_IREAD)
        result = self.module.rollback(self.manifest)
        self.assertFalse(result["eligible"])
        self.assertEqual(first.read_bytes(), b"first changed")
        self.assertEqual(second.read_bytes(), b"second changed")

    @unittest.skipUnless(os.name == "nt", "NTFS alternate stream behavior")
    def test_alternate_data_stream_paths_are_rejected(self):
        source = self.source()
        alternate = Path(str(source) + ":token")
        alternate.write_bytes(b"DO NOT COPY")
        result = self.module.freeze(self.manifest, [alternate])
        self.assertFalse(result["eligible"])
        self.assertFalse(self.manifest.exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction behavior")
    def test_junction_parent_is_rejected_without_symlink_privilege(self):
        target = self.root / "actual"
        target.mkdir()
        self.source("actual/worker.py")
        junction = self.root / "junction"
        process = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)], capture_output=True, check=False)
        if process.returncode:
            self.skipTest("junction creation unavailable")
        result = self.module.freeze(self.manifest, [junction / "worker.py"])
        self.assertFalse(result["eligible"])
        self.assertFalse(self.manifest.exists())

    def test_symlink_source_is_rejected(self):
        source = self.source()
        link = self.root / "worker-link.py"
        try:
            link.symlink_to(source)
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        self.assertFalse(self.module.freeze(self.manifest, [link])["eligible"])
        self.assertFalse(self.manifest.exists())

    def test_symlink_parent_is_rejected(self):
        directory = self.root / "real"
        directory.mkdir()
        source = self.source("real/worker.py")
        link = self.root / "linked"
        try:
            link.symlink_to(directory, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        self.assertFalse(self.module.freeze(self.manifest, [link / source.name])["eligible"])

    def test_manifest_cannot_redirect_rollback_to_secret_path(self):
        source = self.source()
        data = self.freeze(source)
        secret = self.source("auth.json", b"DO NOT CHANGE")
        data["files"][0]["path"] = str(secret)
        self.rewrite_manifest(data)
        self.assertFalse(self.module.rollback(self.manifest)["eligible"])
        self.assertEqual(secret.read_bytes(), b"DO NOT CHANGE")

    def test_bad_schema_is_reported_as_ineligible(self):
        self.manifest.parent.mkdir()
        self.manifest.write_text('{"schemaVersion":999,"files":[]}', encoding="utf-8")
        self.assertFalse(self.module.verify(self.manifest)["eligible"])
        self.assertFalse(self.module.rollback(self.manifest)["eligible"])

    def test_existing_manifest_is_never_overwritten(self):
        source = self.source()
        self.freeze(source)
        before = self.manifest.read_bytes()
        source.write_bytes(b"second version")
        self.assertFalse(self.module.freeze(self.manifest, [source])["eligible"])
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_duplicate_manifest_destinations_are_rejected(self):
        source = self.source()
        data = self.freeze(source)
        data["files"].append(dict(data["files"][0]))
        self.rewrite_manifest(data)
        source.write_bytes(b"changed")
        self.assertFalse(self.module.rollback(self.manifest)["eligible"])
        self.assertEqual(source.read_bytes(), b"changed")

    def test_relative_manifest_destination_is_rejected(self):
        source = self.source()
        data = self.freeze(source)
        data["files"][0]["path"] = "worker.py"
        self.rewrite_manifest(data)
        self.assertFalse(self.module.rollback(self.manifest)["eligible"])

    def test_chunked_binary_snapshot_is_byte_exact(self):
        content = bytes(range(256)) * 40000
        source = self.source("engine.exe", content)
        data = self.freeze(source)
        self.assertEqual(data["files"][0]["sizeBytes"], 10240000)
        source.write_bytes(b"changed executable")
        self.assertTrue(self.module.rollback(self.manifest)["eligible"])
        self.assertEqual(source.read_bytes(), content)

    def test_cli_reports_json_and_failure_exit_status(self):
        source = self.source()
        process = subprocess.run([sys.executable, "-B", str(MODULE_PATH), "freeze", "--manifest", str(self.manifest), "--file", str(source)], capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertTrue(json.loads(process.stdout)["eligible"])
        source.write_bytes(b"changed")
        process = subprocess.run([sys.executable, "-B", str(MODULE_PATH), "verify", "--manifest", str(self.manifest)], capture_output=True, text=True, check=False)
        self.assertNotEqual(process.returncode, 0)
        self.assertFalse(json.loads(process.stdout)["eligible"])
        process = subprocess.run([sys.executable, "-B", str(MODULE_PATH), "rollback", "--manifest", str(self.manifest)], capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertTrue(json.loads(process.stdout)["eligible"])
        self.assertEqual(source.read_bytes(), b"original bytes\x00\xff")


if __name__ == "__main__":
    unittest.main()
