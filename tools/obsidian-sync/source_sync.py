"""Mirror selected Codex source files into an Obsidian vault."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
import time


BASE = Path(__file__).resolve().parent
CODEX = Path("C:/Users/Administrator/.codex")
DESTINATION = Path("E:/Wl rag/WL rag/Codex自动同步")
SOURCES = {
    "项目标准/重生7-18/规则备份/20261122_agent验收执行优化_R4/项目_工业级定稿验收标准_R4.md": Path("E:/rag test/test one/重生7-18_分镜交付/规则备份/20261122_agent验收执行优化_R4/项目_工业级定稿验收标准_R4.md"),
    "全局规则.md": CODEX / "AGENTS.md",
    "项目标准/重生7-18/工业级定稿验收标准.md": Path("E:/rag test/test one/重生7-18_分镜交付/工业级定稿验收标准.md"),
    "项目标准/重生7-18/规则备份/20261121_返修图独立重出/项目_工业级定稿验收标准_R3.md": Path("E:/rag test/test one/重生7-18_分镜交付/规则备份/20261121_返修图独立重出/项目_工业级定稿验收标准_R3.md"),
    "项目标准/重生7-18/规则备份/20261121_agent验收执行优化/项目_工业级定稿验收标准_R2.md": Path("E:/rag test/test one/重生7-18_分镜交付/规则备份/20261121_agent验收执行优化/项目_工业级定稿验收标准_R2.md"),
}
for skill in ("资产提取2", "chaifen-fenjing-30s", "universal-storyboard-breakdown"):
    SOURCES[f"技能/{skill}"] = CODEX / "skills" / skill

# Keep E-drive dependencies separate from the current C-drive skill namespace.
for relative in (
    "scripts/build_blocking_maps.py", "scripts/verify_scene_state.py",
    "scripts/verify_emphasis_shots.py", "scripts/verify_timeline.py",
    "scripts/test_build_blocking_maps.py", "scripts/test_verify_scene_state.py",
    "scripts/test_verify_emphasis_shots.py", "scripts/test_verify_timeline.py",
    "references/blocking-map-prompts.md", "references/blocking-ledger.md",
):
    SOURCES[f"工具/standing-maps/{relative}"] = (
        Path("E:/Wl rag/project/universal-storyboard-breakdown") / relative)

# Public pipeline source only: never mirror the runtime directory recursively.
# Live config, project adapters/IDs, locks/backups, evidence, logs and keys stay local.
# Keep this explicit list aligned with pipeline/export_bundle.py PUBLIC_FILES.
for relative in (
    "controller.py", "codex_worker.py", "toolchain.py", "preflight.py",
    "manage_pipeline.ps1", "README.md", "test_controller.py",
    "test_codex_worker.py", "test_toolchain.py", "export_bundle.py",
    "test_export_bundle.py", "register_project.py", "test_register_project.py",
    "DEFAULT_WORKFLOW.md", "templates/project.example.json",
    "templates/job.example.json", "templates/config.example.json",
):
    SOURCES[f"工具/codex-group-pipeline/{relative}"] = (
        Path("D:/cd with ant/pipeline") / relative)

for filename in (
    "docs_validation.md", "docs_validation_checks.json", "compiler_validation.json",
    "independent_review.md", "admission_red.txt", "admission_green.txt",
    "admission_edge_red.txt", "independent_green.txt",
    "admission_full_independent_green.txt", "codex_scripts_tests.txt",
    "standing_scripts_tests.txt", "obsidian_sync_tests.txt",
):
    SOURCES[f"项目标准/重生7-18/规则优化/20261122_R5/{filename}"] = (
        Path("E:/rag test/test one/重生7-18_分镜交付/规则优化/20261122_R5") / filename)


def inside(root, relative):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError(f"Path outside managed directory: {relative}")
    return path


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".sync-tmp", delete=False) as output:
        temporary = Path(output.name)
        output.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_once(sources, destination, state_file, backup_root):
    destination = Path(destination).resolve()
    state_file = Path(state_file)
    snapshot = {}
    # Read every source before changing the mirror. Missing roots retain the last good copy.
    for relative, source in sources.items():
        source = Path(source).resolve(strict=True)
        files = [source] if source.is_file() else sorted(source.rglob("*"))
        for item in files:
            if not item.is_file():
                continue
            suffix = Path() if source.is_file() else item.relative_to(source)
            if {".git", "__pycache__", ".pytest_cache"}.intersection(suffix.parts):
                continue
            if not item.resolve().is_relative_to(source if source.is_dir() else source.parent):
                raise ValueError(f"Source link leaves selected skill: {item}")
            key = (Path(relative) / suffix).as_posix()
            inside(destination, key)
            snapshot[key] = item.read_bytes()

    previous = json.loads(state_file.read_text(encoding="utf-8"))["files"] if state_file.exists() else []
    removed = sorted(set(previous) - snapshot.keys())
    # Validate every removal, including paths read from persisted state, before any mutation.
    for relative in removed:
        inside(destination, relative)
    backup_batch = Path(backup_root) / datetime.now().strftime("%Y%m%d-%H%M%S-%f")

    def preserve(relative, target):
        archived = inside(backup_batch, relative)
        archived.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, archived)

    changed = 0
    for relative, content in snapshot.items():
        target = inside(destination, relative)
        if target.is_file() and target.read_bytes() == content:
            continue
        if target.exists():
            preserve(relative, target)
        atomic_write(target, content)
        changed += 1
    for relative in removed:
        target = inside(destination, relative)
        if target.exists():
            preserve(relative, target)
            target.unlink()

    atomic_write(state_file, json.dumps({"files": sorted(snapshot)}, ensure_ascii=False, indent=2).encode("utf-8"))
    return {"changed": changed, "removed": len(removed), "total": len(snapshot)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Keep syncing every five seconds")
    args = parser.parse_args()
    if args.watch:
        import msvcrt

        worker_lock = (BASE / "worker.lock").open("a+b")
        if worker_lock.tell() == 0:
            worker_lock.write(b"\0")
            worker_lock.flush()
        worker_lock.seek(0)
        try:
            msvcrt.locking(worker_lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 0
    while True:
        try:
            result = sync_once(SOURCES, DESTINATION, BASE / "state.json", BASE / "backups")
            status = {"status": "ok", "pid": os.getpid(), "last_success": datetime.now().astimezone().isoformat(), **result}
        except (OSError, ValueError, KeyError) as error:
            status = {"status": "error", "checked_at": datetime.now().astimezone().isoformat(), "error": str(error)}
        atomic_write(BASE / "status.json", json.dumps(status, ensure_ascii=False, indent=2).encode("utf-8"))
        if not args.watch:
            print(json.dumps(status, ensure_ascii=False))
            return 0 if status["status"] == "ok" else 1
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
