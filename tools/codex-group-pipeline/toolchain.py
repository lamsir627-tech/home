"""Content-addressed, fail-closed snapshots for an explicitly selected toolchain.

Only Python's standard library is used. Secret-bearing paths are rejected by
name before any file is opened. The operator supplies an allowlist of files;
this module never enumerates a tree or discovers configuration automatically.
Read-only content-addressed backups are an integrity check, not a substitute
for OS permissions protecting the snapshot directory from hostile writers.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


_CHUNK_SIZE = 1024 * 1024
_MANIFEST_LIMIT = 8 * 1024 * 1024
_HASH = re.compile(r"^[0-9a-f]{64}$")
_SECRET_WORDS = {
    "auth", "authentication", "authorization", "oauth", "secret", "secrets",
    "credential", "credentials", "token", "tokens", "password", "passwords",
    "passwd", "apikey", "key", "keys", "keyring", "keystore",
}
_SECRET_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".kdbx"}


class ToolchainError(ValueError):
    """An unsafe path, invalid snapshot, or failed integrity check."""


def _absolute(path: Path | str) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _secret_path(path: Path) -> bool:
    for part in path.parts:
        lower = part.lower()
        split_case = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", part)
        split_case = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", split_case)
        words = set(re.split(r"[-_.\s:]+", split_case.lower()))
        if lower.startswith(".env") or words & _SECRET_WORDS:
            return True
        if lower in {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}:
            return True
        if Path(lower).suffix in _SECRET_SUFFIXES:
            return True
    return False


def _safe_path(path: Path, *, missing: bool = False) -> None:
    """Inspect every component without resolving away links or junctions."""
    if not path.is_absolute() or ".." in path.parts:
        raise ToolchainError(f"Path must be absolute without traversal: {path}")
    if os.name == "nt" and (str(path).startswith(("\\\\?\\", "\\\\.\\")) or any(
            ":" in part or part.endswith((".", " ")) for part in path.parts[1:])):
        raise ToolchainError(f"Windows alternate streams and path aliases are excluded: {path}")
    if _secret_path(path):
        raise ToolchainError(f"Secret-bearing path is excluded: {path}")
    for component in [*reversed(path.parents), path]:
        try:
            info = component.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise ToolchainError(f"Missing path: {component}") from None
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise ToolchainError(f"Symlink or reparse point is excluded: {component}")
        if component != path and not stat.S_ISDIR(info.st_mode):
            raise ToolchainError(f"Parent is not a directory: {component}")


def _regular_file(path: Path) -> os.stat_result:
    _safe_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ToolchainError(f"Not a regular file: {path}")
    return info


def _identity(info: os.stat_result) -> tuple:
    # Windows lstat and CRT fstat can disagree on ctime for the same open file
    # (creation time versus change time). lstat also infers executable bits
    # from an .exe suffix, while fstat cannot. Identity, size and mtime agree;
    # the streamed SHA-256 supplies the content check.
    changed = info.st_ctime_ns if os.name != "nt" else None
    mode = info.st_mode if os.name != "nt" else info.st_mode & ~0o111
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed, mode)


def _stream(path: Path, output=None) -> tuple[str, int]:
    """Hash and optionally copy a file in bounded memory; detect mid-read edits."""
    before = _regular_file(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()
    count = 0
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if _identity(os.fstat(handle.fileno())) != _identity(before):
            raise ToolchainError(f"File changed before it could be read: {path}")
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
            count += len(chunk)
            if output is not None:
                output.write(chunk)
        after = os.fstat(handle.fileno())
    if _identity(before) != _identity(after) or _identity(before) != _identity(_regular_file(path)):
        raise ToolchainError(f"File changed while being read: {path}")
    return digest.hexdigest(), count


def _backup_root(manifest_path: Path) -> Path:
    return manifest_path.with_name(manifest_path.stem + ".backups")


def _inside(path: Path, directory: Path) -> bool:
    try:
        return os.path.commonpath([_path_key(path), _path_key(directory)]) == _path_key(directory)
    except ValueError:
        return False


def _ensure_directory(path: Path) -> None:
    _safe_path(path, missing=True)
    for component in [*reversed(path.parents), path]:
        try:
            component.lstat()
        except FileNotFoundError:
            try:
                component.mkdir()
            except FileExistsError:
                pass
        _safe_path(component)
        if not component.is_dir():
            raise ToolchainError(f"Not a directory: {component}")


def _new_temp(directory: Path, prefix: str):
    _safe_path(directory)
    descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    return os.fdopen(descriptor, "wb"), Path(name)


def _remove_temp(path: Path | None) -> None:
    if path is not None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except PermissionError:
            # Only private tempfile names reach this helper. A staged restore
            # may intentionally carry the original read-only file attribute.
            try:
                _regular_file(path)
                path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                path.unlink()
            except (OSError, ValueError):
                pass  # Preserve the operation's original result if cleanup fails.


def _install_exclusive(temporary: Path, destination: Path) -> None:
    """An atomic hard-link publication cannot overwrite an existing snapshot."""
    _safe_path(destination, missing=True)
    os.link(temporary, destination)
    # Read-only is an inode attribute on NTFS: unlink the writable staging
    # name before making its published hard link read-only.
    temporary.unlink()
    destination.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def _result(manifest: Path, errors=None, **extra) -> dict:
    failures = list(errors or [])
    return {"eligible": not failures, "errors": failures, "manifest": str(manifest), **extra}


def freeze(manifest_path: Path, files: list[Path]) -> dict:
    """Freeze exact bytes of explicitly selected non-secret, regular files.

    An existing manifest is never replaced. All input paths are preflighted
    before a backup is created; existing content-addressed backups are checked
    before reuse. Failed freezes may leave valid unreferenced backup blobs.
    """
    manifest = _absolute(manifest_path)
    temporary = None
    try:
        _safe_path(manifest, missing=True)
        if manifest.exists():
            raise ToolchainError(f"Manifest already exists: {manifest}")
        if not isinstance(files, list) or not files:
            raise ToolchainError("files must be a nonempty explicit list")
        backup_root = _backup_root(manifest)
        _safe_path(backup_root, missing=True)
        sources = []
        seen_paths = set()
        seen_objects = set()
        for supplied in files:
            if ".." in Path(supplied).parts:
                raise ToolchainError(f"Source traversal is excluded before normalization: {supplied}")
            source = _absolute(supplied)
            info = _regular_file(source)
            if _path_key(source) == _path_key(manifest) or _inside(source, backup_root):
                raise ToolchainError(f"Snapshot cannot include its own manifest or backups: {source}")
            key = _path_key(source)
            object_key = (info.st_dev, info.st_ino)
            if key in seen_paths or (info.st_ino and object_key in seen_objects):
                raise ToolchainError(f"Duplicate source: {source}")
            seen_paths.add(key)
            seen_objects.add(object_key)
            sources.append((source, info))
        _ensure_directory(manifest.parent)
        _ensure_directory(backup_root)
        entries = []
        for source, info in sources:
            output, temporary = _new_temp(backup_root, ".snapshot-")
            with output:
                digest, size = _stream(source, output)
                output.flush()
                os.fsync(output.fileno())
            backup = backup_root / (digest + ".blob")
            try:
                _install_exclusive(temporary, backup)
            except FileExistsError:
                if _stream(backup) != (digest, size):
                    raise ToolchainError(f"Existing backup has been tampered with: {backup}")
                if backup.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                    raise ToolchainError(f"Existing backup is not read-only: {backup}")
            finally:
                _remove_temp(temporary)
                temporary = None
            entries.append({"path": str(source), "sha256": digest, "sizeBytes": size,
                            "backupPath": str(backup), "mode": stat.S_IMODE(info.st_mode)})
        data = {"schemaVersion": 1, "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "backupDirectory": str(backup_root), "files": entries}
        output, temporary = _new_temp(manifest.parent, ".manifest-")
        with output:
            output.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        _install_exclusive(temporary, manifest)
        return _result(manifest, fileCount=len(entries))
    except (OSError, ValueError, TypeError) as error:
        return _result(manifest, [str(error)], fileCount=0)
    finally:
        _remove_temp(temporary)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ToolchainError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _manifest_path_value(value, label: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ToolchainError(f"Invalid {label}")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or _path_key(path) != _path_key(_absolute(path)):
        raise ToolchainError(f"{label} must be an exact absolute path without traversal: {value}")
    _safe_path(path, missing=True)
    return path


def _load(manifest: Path) -> list[dict]:
    info = _regular_file(manifest)
    if info.st_size > _MANIFEST_LIMIT:
        raise ToolchainError("Manifest exceeds the size limit")
    with manifest.open("r", encoding="utf-8") as handle:
        data = json.load(handle, object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or type(data.get("schemaVersion")) is not int or data["schemaVersion"] != 1:
        raise ToolchainError("Unsupported manifest schemaVersion")
    if not isinstance(data.get("createdAt"), str) or not data["createdAt"].endswith("Z"):
        raise ToolchainError("Manifest createdAt is missing or invalid")
    backup_root = _backup_root(manifest)
    recorded_root = _manifest_path_value(data.get("backupDirectory"), "backupDirectory")
    if _path_key(recorded_root) != _path_key(backup_root):
        raise ToolchainError("backupDirectory is not the manifest-adjacent backup directory")
    entries = data.get("files")
    if not isinstance(entries, list) or not entries:
        raise ToolchainError("Manifest must contain a nonempty files list")
    validated = []
    seen = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ToolchainError("Invalid manifest file entry")
        source = _manifest_path_value(item.get("path"), "source path")
        key = _path_key(source)
        if key in seen:
            raise ToolchainError(f"Duplicate manifest destination: {source}")
        seen.add(key)
        if key == _path_key(manifest) or _inside(source, backup_root):
            raise ToolchainError(f"Source overlaps snapshot metadata: {source}")
        digest = item.get("sha256")
        size = item.get("sizeBytes")
        mode = item.get("mode")
        if not isinstance(digest, str) or not _HASH.fullmatch(digest):
            raise ToolchainError(f"Invalid SHA-256 for: {source}")
        if type(size) is not int or size < 0 or type(mode) is not int or not 0 <= mode <= 0o777:
            raise ToolchainError(f"Invalid file size or mode for: {source}")
        backup = _manifest_path_value(item.get("backupPath"), "backup path")
        expected = backup_root / (digest + ".blob")
        if _path_key(backup) != _path_key(expected):
            raise ToolchainError(f"Backup path escapes its exact content-addressed location: {backup}")
        validated.append({"path": source, "backupPath": backup, "sha256": digest, "sizeBytes": size, "mode": mode})
    return validated


def _check_backup(entry: dict) -> None:
    backup = entry["backupPath"]
    info = _regular_file(backup)
    if info.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise ToolchainError(f"Backup is not read-only: {backup}")
    if _stream(backup) != (entry["sha256"], entry["sizeBytes"]):
        raise ToolchainError(f"Backup integrity mismatch: {backup}")


def verify(manifest_path: Path) -> dict:
    """Fail closed if any recorded source or backup disappeared or changed."""
    manifest = _absolute(manifest_path)
    errors = []
    try:
        entries = _load(manifest)
    except (OSError, ValueError, TypeError) as error:
        return _result(manifest, [str(error)], fileCount=0)
    for entry in entries:
        for operation in (lambda: _check_backup(entry), lambda: _check_source(entry)):
            try:
                operation()
            except (OSError, ValueError, TypeError) as error:
                errors.append(str(error))
    return _result(manifest, errors, fileCount=len(entries))


def _check_source(entry: dict) -> None:
    if _stream(entry["path"]) != (entry["sha256"], entry["sizeBytes"]):
        raise ToolchainError(f"Source integrity mismatch: {entry['path']}")


def _destination_state(path: Path):
    _safe_path(path, missing=True)
    _safe_path(path.parent)
    if not path.parent.is_dir():
        raise ToolchainError(f"Destination parent is not a directory: {path.parent}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ToolchainError(f"Destination is not a regular file: {path}")
    return _identity(info)


def rollback(manifest_path: Path) -> dict:
    """Restore only exact recorded destinations after a complete preflight.

    All backups are verified and all replacement files staged before the first
    destination is changed. Each replace is atomic. A later OS failure can
    still leave a partial multi-file restore, which is explicitly reported.
    """
    manifest = _absolute(manifest_path)
    staged = []
    restored = []
    unchanged = []
    try:
        entries = _load(manifest)
        # No writes to source files are permitted until every backup and every
        # exact destination has passed preflight.
        states = []
        pending = []
        for entry in entries:
            _check_backup(entry)
            state = _destination_state(entry["path"])
            states.append(state)
            if state is not None and _stream(entry["path"]) == (entry["sha256"], entry["sizeBytes"]):
                unchanged.append(str(entry["path"]))
                continue
            if os.name == "nt" and state is not None and not state[-1] & stat.S_IWUSR:
                raise ToolchainError(f"Changed destination is read-only: {entry['path']}")
            pending.append(entry)
        for entry in pending:
            output, temporary = _new_temp(entry["path"].parent, ".restore-")
            staged.append((entry, temporary))
            with output:
                actual = _stream(entry["backupPath"], output)
                output.flush()
                os.fsync(output.fileno())
            if actual != (entry["sha256"], entry["sizeBytes"]):
                raise ToolchainError(f"Backup changed during restore staging: {entry['backupPath']}")
            temporary.chmod(entry["mode"])
        # Recheck every destination before the first replacement, so an edit
        # observed during staging cannot produce a partial restore.
        for entry, state in zip(entries, states):
            if _destination_state(entry["path"]) != state:
                raise ToolchainError(f"Destination changed during restore staging: {entry['path']}")
        for entry, temporary in staged:
            _safe_path(entry["path"], missing=True)
            os.replace(temporary, entry["path"])
            restored.append(str(entry["path"]))
        result = verify(manifest)
        return {**result, "restored": restored, "restoredCount": len(restored), "unchangedCount": len(unchanged)}
    except (OSError, ValueError, TypeError) as error:
        return _result(manifest, [str(error)], restored=restored, restoredCount=len(restored))
    finally:
        for _, temporary in staged:
            _remove_temp(temporary)


class _JsonParser(argparse.ArgumentParser):
    def error(self, message):
        raise ToolchainError(message)


def main(argv=None) -> int:
    parser = _JsonParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_JsonParser)
    for name in ("freeze", "verify", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--manifest", type=Path, required=True)
        if name == "freeze":
            command.add_argument("--file", type=Path, action="append", required=True, dest="files")
    try:
        args = parser.parse_args(argv)
        if args.command == "freeze":
            result = freeze(args.manifest, args.files)
        elif args.command == "verify":
            result = verify(args.manifest)
        else:
            result = rollback(args.manifest)
    except (OSError, ValueError, TypeError) as error:
        result = {"eligible": False, "errors": [str(error)]}
    # ASCII JSON is valid UTF-8 and remains decodable under Windows legacy
    # redirected-console encodings, including localized OS error messages.
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["eligible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
