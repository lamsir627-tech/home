"""Export an explicit public deployment bundle; never copy live runtime state."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import stat
import tempfile
import zipfile


BASE = Path(__file__).resolve().parent
DEFAULT_DESTINATION = Path("E:/rag test/test one/默认分级Agent_部署包")
ARCHIVE_NAME = "codex-group-pipeline.zip"

# Deliberately no glob, directory recursion, config, project adapter, or live evidence.
# Keep the Obsidian source_sync.py per-file allowlist in step with this list.
PUBLIC_FILES = (
    "controller.py", "codex_worker.py", "toolchain.py", "preflight.py",
    "manage_pipeline.ps1", "README.md", "test_controller.py",
    "test_codex_worker.py", "test_toolchain.py", "export_bundle.py",
    "test_export_bundle.py", "register_project.py", "test_register_project.py",
    "DEFAULT_WORKFLOW.md", "templates/project.example.json",
    "templates/job.example.json", "templates/config.example.json",
)


def validate_public_files(files):
    """Permit only reviewed relative files, rejecting traversal and duplicates."""
    selected = []
    seen = set()
    for relative in files:
        if not isinstance(relative, str) or "\\" in relative or ":" in relative:
            raise ValueError(f"Invalid public file: {relative!r}")
        path = PurePosixPath(relative)
        if (path.is_absolute() or not path.parts or any(
                part in ("", ".", "..") for part in relative.split("/"))):
            raise ValueError(f"Unsafe public file: {relative}")
        lowered = tuple(part.casefold() for part in path.parts)
        if (any(part in {".state", "logs", "evidence", "queue", "projects"}
                or part.endswith(".backups") for part in lowered)
                or any(word in lowered[-1] for word in ("lock", "credential", "signing", "secret"))
                or lowered[-1] in {"config.json", "local-config.json", "installation.json",
                                   "deployment-report.json", "yunsi_adapter.py", "setup_project.py"}
                or path.suffix.casefold() in {".key", ".pem", ".log", ".jsonl"}):
            raise ValueError(f"Private runtime file cannot be exported: {relative}")
        if relative not in PUBLIC_FILES:
            raise ValueError(f"File is not explicitly public: {relative}")
        key = relative.casefold()
        if key in seen:
            raise ValueError(f"Duplicate public file: {relative}")
        seen.add(key)
        selected.append(relative)
    return tuple(selected)


def _has_link(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        return True
    # Python 3.11 has no is_junction(); Windows junctions are reparse points.
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except FileNotFoundError:
        return False


def _reject_link_chain(root, path):
    if _has_link(root):
        raise ValueError(f"Linked directory is not an export boundary: {root}")
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if _has_link(current):
            raise ValueError(f"Linked file/directory is not exportable: {current}")


def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".export-tmp", delete=False) as output:
        temporary = Path(output.name)
        output.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def deployment_readme():
    return """# 默认分级 Agent 部署包

本包包含实际代码、测试、通用模板和来源 SHA-256 清单，可直接检查和复制。ZIP 与展开文件的字节相同；相同源文件与来源路径再次导出会生成相同清单和 ZIP。

部署主目录为 `D:/cd with ant/pipeline`。Obsidian 的 `Codex自动同步/工具/codex-group-pipeline` 是源代码镜像；此交付目录也是分发副本。请从主目录运行后台服务，避免从同步目录启动第二套监听器。

1. 将 `pipeline` 中的公开文件复制到目标电脑的部署主目录。已有部署升级前先停止服务，并按本机冻结清单保存旧版本。
2. 阅读 `pipeline/README.md` 及通用工作流说明；按通用模板在本机创建配置、登记项目并冻结实际依赖。使用本机正确的 Python、Codex CLI、已授权平台 CLI 和真实 Antigravity 桥接服务。
3. 先运行本包单元测试和 Preflight，确认通过后再启用隐藏后台服务。复制文件不会创建登录状态、启用自启或开始制作。

包内不含登录文件、签名密钥、运行状态、日志、证据、项目源稿、真实节点标识、项目专用适配器、当前 config、冻结备份或实际部署回执。新电脑须自行完成必要登录、服务连接、实际原件读取及项目登记；不能将“文件已复制”当成制作、图审或画布写入完成。

后台流程沿用真实 Antigravity 同版本审核、机器检查和工业写前门禁。新增媒体费用仍须已有明确授权，默认不生成视频。完整分镜与画布写入还依赖已部署的项目验证器、受控 writer、审核桥接及适用技能规则，这些运行依赖不会被本工具扫描打包。

`manifest.json` 逐项记录 `relativePath`、`sourcePath`、`sha256` 与 `sizeBytes`。其中本说明由导出器生成，标记 `generated:true`；清单本身不包含自身哈希，ZIP 包含本说明、全部公开文件和清单。修改源文件后须重新导出，旧包不会自动更新。
""".encode("utf-8")


def export_bundle(source_root=BASE, destination=DEFAULT_DESTINATION):
    """Read a fixed snapshot first, then write public files, manifest, and ZIP."""
    source_root = Path(source_root).absolute()
    destination = Path(destination).absolute()
    if _has_link(source_root) or _has_link(destination):
        raise ValueError("Source and delivery roots must be regular directories")
    source_root = source_root.resolve(strict=True)
    destination = destination.resolve()
    if (destination == source_root or destination.is_relative_to(source_root)
            or source_root.is_relative_to(destination)):
        raise ValueError("Delivery and runtime directories must be separate")
    files = validate_public_files(PUBLIC_FILES)
    snapshot = {}
    manifest_entries = []
    for relative in sorted(files):
        source = source_root / relative
        _reject_link_chain(source_root, source)
        if not source.is_file():
            raise FileNotFoundError(source)
        if not source.resolve(strict=True).is_relative_to(source_root):
            raise ValueError(f"Source escapes runtime: {source}")
        content = source.read_bytes()
        target_relative = "pipeline/" + relative
        snapshot[target_relative] = content
        manifest_entries.append({
            "relativePath": target_relative, "sourcePath": str(source.resolve()),
            "sha256": hashlib.sha256(content).hexdigest(), "sizeBytes": len(content),
        })
    readme = deployment_readme()
    snapshot["README_DEPLOYMENT.md"] = readme
    manifest_entries.append({
        "relativePath": "README_DEPLOYMENT.md",
        "sourcePath": str(source_root / "export_bundle.py"), "generated": True,
        "sha256": hashlib.sha256(readme).hexdigest(), "sizeBytes": len(readme),
    })
    manifest = {
        "schemaVersion": 1, "kind": "public-deployment-bundle",
        "generateVideo": False,
        "files": sorted(manifest_entries, key=lambda item: item["relativePath"]),
    }
    snapshot["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                             indent=2) + "\n").encode("utf-8")
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, mode="w", compression=zipfile.ZIP_STORED) as archive:
        for relative, content in sorted(snapshot.items()):
            info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, content)
    snapshot[ARCHIVE_NAME] = archive_bytes.getvalue()
    # Validate every target before any write; never follow existing output links.
    for relative in snapshot:
        _reject_link_chain(destination, destination / relative)
    for relative, content in sorted(snapshot.items()):
        _atomic_write(destination / relative, content)
    return {"destination": str(destination), "archive": str(destination / ARCHIVE_NAME),
            "sourceFiles": len(files), "sha256": hashlib.sha256(snapshot[ARCHIVE_NAME]).hexdigest(),
            "generateVideo": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=BASE)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    args = parser.parse_args()
    print(json.dumps(export_bundle(args.source, args.destination), ensure_ascii=False))


if __name__ == "__main__":
    main()
