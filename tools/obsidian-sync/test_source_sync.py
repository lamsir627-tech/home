import os
from pathlib import Path
import tempfile
import unittest

from source_sync import sync_once


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-obsidian-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "codex"
        self.destination = self.root / "vault" / "Codex自动同步"
        self.state = self.root / "runtime" / "state.json"
        self.backups = self.root / "backups"
        (self.source / "skill" / "references").mkdir(parents=True)
        (self.source / "AGENTS.md").write_text("全局规则", encoding="utf-8")
        (self.source / "skill" / "SKILL.md").write_text("技能规则 v1", encoding="utf-8")
        (self.source / "skill" / "references" / "说明.md").write_text("参考原文", encoding="utf-8")
        self.sources = {"全局规则.md": self.source / "AGENTS.md", "技能/示例": self.source / "skill"}

    def sync(self):
        return sync_once(self.sources, self.destination, self.state, self.backups)

    def test_mirrors_rules_and_nested_skill(self):
        self.sync()
        self.assertTrue((self.destination / "全局规则.md").is_file())
        self.assertEqual((self.destination / "全局规则.md").read_text(encoding="utf-8"), "全局规则")
        self.assertEqual((self.destination / "技能/示例/references/说明.md").read_text(encoding="utf-8"), "参考原文")
        self.assertEqual((self.source / "AGENTS.md").read_text(encoding="utf-8"), "全局规则")

    def test_detects_content_change_and_leaves_idle_files_untouched(self):
        self.sync()
        source = self.source / "skill/SKILL.md"
        target = self.destination / "技能/示例/SKILL.md"
        original_stat = source.stat()
        source.write_text("技能规则 v2", encoding="utf-8")
        os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.sync()
        self.assertEqual(target.read_text(encoding="utf-8"), "技能规则 v2")
        unchanged_mtime = target.stat().st_mtime_ns
        self.sync()
        self.assertEqual(target.stat().st_mtime_ns, unchanged_mtime)
        self.assertTrue(any(p.read_text(encoding="utf-8") == "技能规则 v1" for p in self.backups.rglob("SKILL.md")))

    def test_archives_removed_source_and_preserves_unmanaged_note(self):
        self.sync()
        (self.destination / "我的笔记.md").write_text("保留", encoding="utf-8")
        (self.source / "skill/references/说明.md").unlink()
        self.sync()
        self.assertFalse((self.destination / "技能/示例/references/说明.md").exists())
        self.assertEqual((self.destination / "我的笔记.md").read_text(encoding="utf-8"), "保留")
        self.assertTrue(any(p.read_text(encoding="utf-8") == "参考原文" for p in self.backups.rglob("说明.md")))

    def test_missing_source_does_not_erase_existing_mirror(self):
        self.sync()
        (self.source / "AGENTS.md").unlink()
        with self.assertRaises(FileNotFoundError):
            self.sync()
        self.assertEqual((self.destination / "全局规则.md").read_text(encoding="utf-8"), "全局规则")
        self.assertTrue((self.destination / "技能/示例/SKILL.md").is_file())

    def test_rejects_destination_outside_mirror(self):
        with self.assertRaises(ValueError):
            sync_once({"../越界.md": self.source / "AGENTS.md"}, self.destination, self.state, self.backups)
        self.assertFalse((self.destination.parent / "越界.md").exists())


if __name__ == "__main__":
    unittest.main()
