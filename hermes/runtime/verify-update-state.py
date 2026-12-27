#!/usr/bin/env python3
"""Fail-closed state and backup checks for managed Hermes deployments."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from typing import Any
import zipfile


SNAPSHOT_SCHEMA_VERSION = 3
KANBAN_DB_NAME = "kanban.db"
BACKUP_MARKERS = {".env", "config.yaml", "state.db"}
EXCLUDED_DIRECTORIES = {
    "__pycache__",
    ".git",
    "node_modules",
    "backups",
    "state-snapshots",
    "checkpoints",
    "browser-profiles",
    "browser-profile",
    ".venv",
    "venv",
    "site-packages",
    ".cache",
    ".tox",
    ".nox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
# Match the pinned Hermes backup policy at HERMES_HOME and profiles/<name>/
# only. A skill's nested node/, models/ or cache/ can contain user data.
EXCLUDED_ROOT_DIRECTORIES = {"models", "runtimes", "node", "browser_profiles"}
PM_EXCLUDED_ROOT_ENTRIES = {"tools", "installs", "bws_cache.json", "bws_cache.enc.json",
                            "op_cache.json", "photon-sidecar.json"}
KEPT_CACHE_SUBDIRECTORIES = {"images", "audio", "videos", "documents", "screenshots", "citations"}
# Process locks can disappear between inventory and hashing as workers stop.
# They are not restorable user state; do not broadly ignore missing files or *.lock.
# Git worktrees use a .git file, not a directory; exclude Git metadata in both forms.
EXCLUDED_FILE_NAMES = {".git", ".backup.lock", "gateway.lock", "gateway.pid", "cron.pid"}
EXCLUDED_FILE_SUFFIXES = (".pyc", ".pyo", ".db-wal", ".db-shm", ".db-journal")
HOST_MANAGED_ROOT_DIRECTORIES = {"portal-recovery", "lost+found"}
BRIDGE_LOG_PATHS = {(*parent, name) for parent in (("platforms", "whatsapp"), ("whatsapp",))
                    for name in ("bridge.log", "bridge.log.1")}
BACKUP_STAGE_NAME = re.compile(r"\.hermes-backup-stage-[0-9a-f]{32}")
BACKUP_STAGE_LEASE = "owner.lock"
BACKUP_STAGE_FILES = {BACKUP_STAGE_LEASE, "archive.partial", "snapshot.db", "snapshot.db-journal",
                      "snapshot.db-wal", "snapshot.db-shm"}
# Hermes PM retains its 20 lexicographically newest generated receipts per home.
PM_RECEIPT_KEEP = 20
PM_RECEIPT_NAME = re.compile(r"pm_\d{8}T\d{6}Z-(?:sync|update|plugin-check)-\d+-[0-9a-f]{32}\.json")


class VerificationError(RuntimeError):
    """Raised when an update safety invariant is not satisfied."""


def _excluded_runtime_path(relative_path: Path, pm_runtime: bool = False,
                           current_backup: bool = False) -> bool:
    parts = relative_path.parts
    if parts and parts[0] == "hermes-agent":
        return True
    if current_backup and parts and parts[0] in HOST_MANAGED_ROOT_DIRECTORIES:
        return True
    if len(parts) >= 3 and parts[0] == "profiles":
        parts = parts[2:]
    if not parts:
        return False
    # hermes-agent is root-only upstream, not excluded inside a named profile.
    if parts[0] in EXCLUDED_ROOT_DIRECTORIES or (pm_runtime and parts[0] in PM_EXCLUDED_ROOT_ENTRIES):
        return True
    if current_backup and (parts in BRIDGE_LOG_PATHS or parts[:2] == ("runtime", "provider-plugins")):
        return True
    kept_cache = KEPT_CACHE_SUBDIRECTORIES | ({"generated"} if pm_runtime else set())
    return parts[0] == "cache" and len(parts) >= 2 and parts[1] not in kept_cache


def _archivable_file(root: Path, current: Path, name: str, pm_runtime: bool = False,
                     current_backup: bool = False) -> Path | None:
    """Return the file if it is archivable, or None if it must be skipped."""
    path = current / name
    if path.is_symlink():
        return None
    if name in EXCLUDED_FILE_NAMES or name.endswith(EXCLUDED_FILE_SUFFIXES):
        return None
    if not path.is_file():
        return None
    try:
        path.resolve().relative_to(root)
    except ValueError as exc:
        raise VerificationError(f"backup file escapes HERMES_HOME: {path}") from exc
    if _excluded_runtime_path(path.relative_to(root), pm_runtime, current_backup):
        return None
    return path


def _is_backup_stage(path: Path) -> bool:
    if not BACKUP_STAGE_NAME.fullmatch(path.name):
        return False
    try:
        for entry in path.iterdir():
            if entry.name not in BACKUP_STAGE_FILES or entry.is_symlink() or not entry.is_file():
                return False
            # The lease is re-validated through the open descriptor below.
            if entry.name != BACKUP_STAGE_LEASE and entry.stat().st_nlink != 1:
                return False
        lease = path / BACKUP_STAGE_LEASE
        with os.fdopen(
                os.open(lease, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                return False
            handle.seek(1)
            return handle.read(128) == f"hermes-backup-stage-v1:{path.name}\n".encode("ascii")
    except OSError:
        return False


def _excluded_profile_path(parts: tuple[str, ...], disk_reserve: bool) -> bool:
    # Only the proxy-token rule folds case in the native walker.
    if len(parts) >= 2 and parts[0] == "profiles" and parts[1].startswith(".") and ".staging-" in parts[1]:
        return True
    if disk_reserve:
        root_entry = parts[2] if len(parts) >= 3 and parts[0] == "profiles" else parts[0]
        if root_entry == ".disk_reserve":
            return True
    entry = parts[2] if len(parts) >= 3 and parts[0].casefold() == "profiles" else parts[0]
    name = entry.casefold()
    return name == "proxy_token" or (name.startswith(".proxy_token.") and name.endswith(".tmp"))


def _profile_exclusions(cli: Path) -> tuple[bool, bool]:
    """Detect staging/proxy and disk reserve rules without importing installed code."""
    # 1.0.0 already has backup_staging.py but still archives these paths.
    walker = cli / "backup.py"
    if walker.is_symlink() or not walker.is_file():
        return False, False
    source = walker.read_bytes()
    if b"is_proxy_token_path(parts)" not in source or b"is_profile_staging(parts)" not in source:
        return False, False
    # Older walkers also import LOCAL_RUNTIME_ROOT_DIRS, without the reserve.
    constants = cli.parent / "hermes_constants.py"
    if (b"_EXCLUDED_ROOT_DIRS = LOCAL_RUNTIME_ROOT_DIRS" not in source
            or constants.is_symlink() or not constants.is_file()):
        return True, False
    source = constants.read_bytes()
    disk_reserve = (b'DISK_RESERVE_NAME = ".disk_reserve"' in source
                    and any(line.startswith(b"LOCAL_RUNTIME_ROOT_DIRS") and b"DISK_RESERVE_NAME" in line
                            for line in source.splitlines()))
    return True, disk_reserve


def _inventory_directory(root: Path) -> list[Path]:
    """Walk HERMES_HOME and return every archivable file, fail-closed on escapes."""
    files: list[Path] = []
    pm_runtime = (root / "hermes-agent/pm/environments.py").is_file()
    # Pre-update inventory follows the installed backup walker, even if the
    # deployment bundle already targets a newer version.
    cli = root / "hermes-agent/hermes_cli"
    current_backup = (cli / "backup_staging.py").is_file()
    profile_exclusions, disk_reserve = _profile_exclusions(cli) if current_backup else (False, False)
    for directory, directory_names, file_names in os.walk(root, followlinks=False):
        current = Path(directory)
        parts = current.relative_to(root).parts
        directory_names[:] = [
            name
            for name in directory_names
            if name not in EXCLUDED_DIRECTORIES
            and not (current / name).is_symlink()
            and not (profile_exclusions and _excluded_profile_path((*parts, name), disk_reserve))
            and not _excluded_runtime_path((current / name).relative_to(root), pm_runtime, current_backup)
            and not (current_backup and _is_backup_stage(current / name))
        ]
        for name in file_names:
            if profile_exclusions and _excluded_profile_path((*parts, name), disk_reserve):
                continue
            path = _archivable_file(root, current, name, pm_runtime, current_backup)
            if path is not None:
                files.append(path)
    return files


def discover_backup_files(hermes_home: Path) -> list[Path]:
    """Return every live file the pinned Hermes full-backup walker must archive."""
    root = hermes_home.expanduser().resolve()
    try:
        files = _inventory_directory(root)
    except OSError as exc:
        raise VerificationError(f"cannot inventory HERMES_HOME for backup: {exc}") from exc
    return sorted(set(files), key=lambda item: item.relative_to(root).as_posix())


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_kanban_databases(hermes_home: Path) -> list[Path]:
    """Return every default, named, and archived Kanban database."""
    root = hermes_home.expanduser().resolve()
    candidates = [root / KANBAN_DB_NAME]
    boards_root = root / "kanban" / "boards"
    if boards_root.is_dir():
        candidates.extend(boards_root.rglob(KANBAN_DB_NAME))

    databases: list[Path] = []
    for path in candidates:
        if path.is_symlink():
            raise VerificationError(f"refusing symlinked Kanban database: {path}")
        if not path.exists():
            continue
        if not path.is_file():
            raise VerificationError(f"Kanban database path is not a file: {path}")
        try:
            path.resolve().relative_to(root)
        except ValueError as exc:
            raise VerificationError(f"Kanban database escapes HERMES_HOME: {path}") from exc
        databases.append(path)
    return sorted(set(databases), key=lambda item: item.relative_to(root).as_posix())


def inspect_kanban_database(path: Path) -> dict[str, Any]:
    """Run a read-only integrity check and return task counts by status."""
    try:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=5,
        )
    except sqlite3.Error as exc:
        raise VerificationError(f"cannot open Kanban database {path}: {exc}") from exc

    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        integrity = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            details = "; ".join(integrity) if integrity else "no result"
            raise VerificationError(f"Kanban integrity check failed for {path}: {details}")

        tasks_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
        ).fetchone()
        if tasks_table is None:
            raise VerificationError(f"Kanban tasks table is missing in {path}")

        rows = connection.execute(
            "SELECT status, COUNT(*) FROM tasks GROUP BY status ORDER BY status"
        ).fetchall()
    except sqlite3.Error as exc:
        raise VerificationError(f"cannot inspect Kanban database {path}: {exc}") from exc
    finally:
        connection.close()

    status_counts = {str(status): int(count) for status, count in rows}
    return {
        "integrity": "ok",
        "total_tasks": sum(status_counts.values()),
        "status_counts": status_counts,
    }


def create_snapshot(hermes_home: Path, *, previous_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    root = hermes_home.expanduser().resolve()
    if not root.is_dir():
        raise VerificationError(f"HERMES_HOME is not a directory: {root}")

    databases: dict[str, dict[str, Any]] = {}
    for path in discover_kanban_databases(root):
        relative_path = path.relative_to(root).as_posix()
        databases[relative_path] = inspect_kanban_database(path)

    backup_files = set(discover_backup_files(root))
    # A new runtime's backup exclusions must not masquerade as lost old files,
    # or hide their actual loss. Retain the pre-update inventory for comparison.
    for name in (previous_snapshot or {}).get("files", []):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise VerificationError("previous inventory path escapes HERMES_HOME")
        path = root / relative
        if path in backup_files:
            continue
        if any((root / parent).is_symlink() for parent in relative.parents):
            continue
        retained = _archivable_file(root, path.parent, path.name)
        if retained is not None:
            backup_files.add(retained)
    backup_files = sorted(backup_files)
    files = [path.relative_to(root).as_posix() for path in backup_files]
    file_hashes = {
        path.relative_to(root).as_posix(): _hash_file(path) for path in backup_files
    }

    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "databases": databases,
        "files": files,
        "file_hashes": file_hashes,
    }


def write_snapshot(snapshot: dict[str, Any], output: Path) -> None:
    destination = output.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".partial",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(snapshot, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def load_snapshot(path: Path) -> dict[str, Any]:
    path = path.expanduser().resolve()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VerificationError(f"cannot read Hermes state snapshot {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise VerificationError(f"unsupported Hermes state snapshot format: {path}")
    if not isinstance(value.get("databases"), dict):
        raise VerificationError(f"Hermes state snapshot has no database mapping: {path}")
    files = value.get("files")
    if (
        not isinstance(files, list)
        or any(not isinstance(item, str) or not item for item in files)
        or len(files) != len(set(files))
    ):
        raise VerificationError(f"Hermes state snapshot has an invalid file inventory: {path}")
    file_hashes = value.get("file_hashes")
    if (
        not isinstance(file_hashes, dict)
        or set(file_hashes) != set(files)
        or any(not isinstance(digest, str) or not digest for digest in file_hashes.values())
    ):
        raise VerificationError(f"Hermes state snapshot has an invalid file hash map: {path}")
    return value


def _is_kanban_archive_path(name: str) -> bool:
    return name == KANBAN_DB_NAME or (
        name.startswith("kanban/boards/") and name.endswith("/kanban.db")
    )


def compare_database_maps(
    expected: dict[str, Any],
    actual: dict[str, Any],
    *,
    actual_label: str,
) -> None:
    expected_paths = set(expected)
    actual_paths = set(actual)
    if expected_paths != actual_paths:
        missing = sorted(expected_paths - actual_paths)
        unexpected = sorted(actual_paths - expected_paths)
        raise VerificationError(
            f"Kanban database set changed in {actual_label}; "
            f"missing={missing}, unexpected={unexpected}"
        )

    for relative_path in sorted(expected_paths):
        expected_state = expected[relative_path]
        actual_state = actual[relative_path]
        if expected_state.get("total_tasks") != actual_state.get("total_tasks"):
            raise VerificationError(
                f"Kanban task total changed for {relative_path} in {actual_label}: "
                f"expected {expected_state.get('total_tasks')}, "
                f"got {actual_state.get('total_tasks')}"
            )
        if expected_state.get("status_counts") != actual_state.get("status_counts"):
            raise VerificationError(
                f"Kanban status counts changed for {relative_path} in {actual_label}: "
                f"expected {expected_state.get('status_counts')}, "
                f"got {actual_state.get('status_counts')}"
            )


def verify_backup(backup_path: Path, before_snapshot: dict[str, Any]) -> None:
    archive = backup_path.expanduser().resolve()
    if not archive.is_file() or archive.stat().st_size == 0:
        raise VerificationError(f"backup archive is missing or empty: {archive}")

    expected_databases = before_snapshot["databases"]
    try:
        with zipfile.ZipFile(archive, "r") as backup:
            bad_entry = backup.testzip()
            if bad_entry is not None:
                raise VerificationError(f"backup CRC check failed for {bad_entry}")

            file_names = [item.filename for item in backup.infolist() if not item.is_dir()]
            duplicates = sorted(name for name, count in Counter(file_names).items() if count > 1)
            if duplicates:
                raise VerificationError(f"backup contains duplicate entries: {duplicates}")
            if not any(Path(name).name in BACKUP_MARKERS for name in file_names):
                raise VerificationError("backup has no Hermes config, environment, or state marker")

            expected_files = set(before_snapshot["files"])
            missing_files = sorted(expected_files - set(file_names))
            if missing_files:
                raise VerificationError(
                    "backup is missing live Hermes files; "
                    f"missing_count={len(missing_files)}; missing_sample={missing_files[:20]}"
                )

            archived_kanban_paths = {name for name in file_names if _is_kanban_archive_path(name)}
            expected_paths = set(expected_databases)
            if archived_kanban_paths != expected_paths:
                missing = sorted(expected_paths - archived_kanban_paths)
                unexpected = sorted(archived_kanban_paths - expected_paths)
                raise VerificationError(
                    "backup Kanban database set does not match live state; "
                    f"missing={missing}, unexpected={unexpected}"
                )

            archived_databases: dict[str, dict[str, Any]] = {}
            with tempfile.TemporaryDirectory(prefix="hermes-kanban-backup-check-") as temp_dir:
                for index, relative_path in enumerate(sorted(expected_paths)):
                    extracted = Path(temp_dir) / f"kanban-{index}.db"
                    with backup.open(relative_path, "r") as source, extracted.open("wb") as target:
                        shutil.copyfileobj(source, target)
                    archived_databases[relative_path] = inspect_kanban_database(extracted)
    except (OSError, zipfile.BadZipFile) as exc:
        raise VerificationError(f"cannot validate backup archive {archive}: {exc}") from exc

    compare_database_maps(
        expected_databases,
        archived_databases,
        actual_label="backup archive",
    )


def installer_runtime_cleanup(path: str, after_files: set[str]) -> bool:
    relative = Path(path)
    parts = relative.parts
    if len(parts) >= 3 and parts[0] == "profiles":
        parts = parts[2:]
    # Catalog changes reset the next-check clock for each affected profile.
    if parts == ("plugin-update-checks", "last-run"):
        return True
    if parts[:-1] != ("logs", "update_receipts") or not PM_RECEIPT_NAME.fullmatch(relative.name):
        return False
    # Treat a missing receipt as rotated only if the resulting directory shows
    # the complete retention window ahead of it. Backups must still contain it.
    return sum(
        candidate.parent == relative.parent and candidate.name > relative.name
        and PM_RECEIPT_NAME.fullmatch(candidate.name) is not None
        for candidate in map(Path, after_files)
    ) >= PM_RECEIPT_KEEP


def compare_snapshots(before: dict[str, Any], after: dict[str, Any]) -> None:
    compare_database_maps(
        before["databases"],
        after["databases"],
        actual_label="post-update state",
    )
    # A file missing at its old path is only a real loss if its content is
    # gone too. Hermes's own bundled-skill sync renames/recategorizes
    # official skill files on every update (e.g. skills/github/foo/SKILL.md
    # -> skills/web/foo/SKILL.md) -- same bytes, new path, not data loss.
    after_hashes = after.get("file_hashes", {})
    before_hashes = before.get("file_hashes", {})
    before_files, after_files = set(before["files"]), set(after["files"])
    survivors = before_files & after_files
    # Only content at a path the pre-update snapshot did not already have can
    # be where a moved file landed, and each such copy accounts for exactly
    # one move. Counting them keeps a deleted duplicate visible: an identical
    # file surviving elsewhere must not absolve a file that really vanished.
    relocated = Counter(
        digest for path, digest in after_hashes.items() if path not in survivors
    )
    missing_files: list[str] = []
    for path in sorted(before_files - after_files):
        if installer_runtime_cleanup(path, after_files):
            continue
        digest = before_hashes.get(path)
        if digest is not None and relocated[digest] > 0:
            relocated[digest] -= 1
            continue
        missing_files.append(path)
    if missing_files:
        raise VerificationError(
            "live Hermes files disappeared during the update; "
            f"missing={missing_files}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    snapshot_parser = subparsers.add_parser("snapshot")
    snapshot_parser.add_argument("--hermes-home", type=Path, required=True)
    snapshot_parser.add_argument("--output", type=Path, required=True)
    snapshot_parser.add_argument("--before", type=Path, help="Preserve the pre-update file inventory when backup policy changes")

    backup_parser = subparsers.add_parser("verify-backup")
    backup_parser.add_argument("--backup", type=Path, required=True)
    backup_parser.add_argument("--snapshot", type=Path, required=True)

    compare_parser = subparsers.add_parser("compare")
    compare_parser.add_argument("--before", type=Path, required=True)
    compare_parser.add_argument("--after", type=Path, required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "snapshot":
            snapshot = create_snapshot(args.hermes_home,
                                       previous_snapshot=load_snapshot(args.before) if args.before else None)
            write_snapshot(snapshot, args.output)
            print(
                "Hermes state snapshot verified: "
                f"{len(snapshot['files'])} file(s), "
                f"{len(snapshot['databases'])} Kanban database(s)"
            )
        elif args.command == "verify-backup":
            verify_backup(args.backup, load_snapshot(args.snapshot))
            print("Backup archive, live file inventory, and Kanban snapshots verified")
        else:
            compare_snapshots(load_snapshot(args.before), load_snapshot(args.after))
            print("Post-update Kanban state matches the pre-update snapshot")
    except VerificationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
