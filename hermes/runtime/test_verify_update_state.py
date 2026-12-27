"""Tests for fail-closed Hermes update-state verification."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import zipfile


MODULE_PATH = Path(__file__).with_name("verify-update-state.py")
SPEC = importlib.util.spec_from_file_location("verify_update_state", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
verify_update_state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify_update_state)


def create_kanban_db(path: Path, statuses: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO tasks (id, status) VALUES (?, ?)",
            [(f"task-{index}", status) for index, status in enumerate(statuses)],
        )
        connection.commit()
    finally:
        connection.close()


def create_backup(
    home: Path,
    backup_path: Path,
    *,
    omit: str | None = None,
    replacements: dict[str, bytes] | None = None,
) -> None:
    replacements = replacements or {}
    resolved_home = home.resolve()
    with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in verify_update_state.discover_backup_files(home):
            relative_path = path.relative_to(resolved_home).as_posix()
            if relative_path == omit:
                continue
            if relative_path in replacements:
                archive.writestr(relative_path, replacements[relative_path])
            else:
                archive.write(path, relative_path)


class VerifyUpdateStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.home = self.root / ".hermes"
        self.home.mkdir()
        (self.home / "config.yaml").write_text("model: test\n", encoding="utf-8")
        (self.home / "SOUL.md").write_text("personal identity\n", encoding="utf-8")
        custom_skill = self.home / "skills" / "custom-review" / "SKILL.md"
        custom_skill.parent.mkdir(parents=True)
        custom_skill.write_text("custom skill\n", encoding="utf-8")
        generated_dependency = self.home / "skills" / "custom-review" / "venv" / "dependency.py"
        generated_dependency.parent.mkdir(parents=True)
        generated_dependency.write_text("generated\n", encoding="utf-8")
        installed_source = self.home / "hermes-agent" / "gateway" / "run.py"
        installed_source.parent.mkdir(parents=True)
        installed_source.write_text("replaceable source\n", encoding="utf-8")
        session = self.home / "sessions" / "telegram" / "session.json"
        session.parent.mkdir(parents=True)
        session.write_text("{}\n", encoding="utf-8")
        quick_snapshot = self.home / "state-snapshots" / "scheduled" / "state.db"
        quick_snapshot.parent.mkdir(parents=True)
        quick_snapshot.write_bytes(b"backup artifact\n")
        create_kanban_db(self.home / "kanban.db", ["todo", "done", "done"])
        create_kanban_db(
            self.home / "kanban" / "boards" / "project-a" / "kanban.db",
            ["ready", "blocked"],
        )
        create_kanban_db(
            self.home / "kanban" / "boards" / "_archived" / "old" / "kanban.db",
            ["archived"],
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_snapshot_records_every_board_and_status_count(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)

        self.assertEqual(
            set(snapshot["databases"]),
            {
                "kanban.db",
                "kanban/boards/project-a/kanban.db",
                "kanban/boards/_archived/old/kanban.db",
            },
        )
        self.assertEqual(
            snapshot["databases"]["kanban.db"]["status_counts"],
            {"done": 2, "todo": 1},
        )
        self.assertIn("SOUL.md", snapshot["files"])
        self.assertIn("skills/custom-review/SKILL.md", snapshot["files"])
        self.assertIn("sessions/telegram/session.json", snapshot["files"])
        self.assertNotIn("skills/custom-review/venv/dependency.py", snapshot["files"])
        self.assertNotIn("hermes-agent/gateway/run.py", snapshot["files"])
        self.assertNotIn("state-snapshots/scheduled/state.db", snapshot["files"])

    def test_verified_backup_matches_live_snapshot(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)
        backup_path = self.root / "backup.zip"
        create_backup(self.home, backup_path)

        with zipfile.ZipFile(backup_path) as archive:
            self.assertNotIn("state-snapshots/scheduled/state.db", archive.namelist())

        verify_update_state.verify_backup(backup_path, snapshot)

    def test_runtime_exclusions_preserve_durable_cache_and_nested_user_data(self) -> None:
        excluded = []
        retained = []
        # Profile names are not runtime path components after profiles/<name>/.
        profile_names = ("builder", "researcher", "cache", "models", "runtimes", "node",
                         "browser_profiles", "images", "audio", "videos", "documents",
                         "screenshots", "citations")
        for prefix in ("", *(f"profiles/{name}/" for name in profile_names)):
            excluded.extend(prefix + path for path in (
                "node/bin/node", "models/download.bin", "runtimes/tool/bin",
                "cache/model_catalog.json", "cache/delegation/live/task.log",
                "browser_profiles/default/Cookies", "browser-profile/Login Data",
                "browser-profiles/default/state.db",
            ))
            retained.extend(prefix + f"cache/{kind}/user-file" for kind in (
                "images", "audio", "videos", "documents", "screenshots", "citations",
            ))
        retained.extend(("skills/hermes-agent/SKILL.md", "skills/custom/models/user.bin",
                         "skills/custom/node/user.js", "skills/custom/cache/notes.md",
                         "skills/custom/browser_profiles/user.txt"))
        for relative in excluded + retained:
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        snapshot = verify_update_state.create_snapshot(self.home)
        for relative in excluded:
            self.assertNotIn(relative, snapshot["files"])
        for relative in retained:
            self.assertIn(relative, snapshot["files"])

        # Build independently of the verifier's walker: native backup skips the
        # disposable trees, but must contain every durable file in this fixture.
        backup_path = self.root / "native-backup.zip"
        with zipfile.ZipFile(backup_path, "w") as archive:
            for path in self.home.rglob("*"):
                relative = path.relative_to(self.home).as_posix()
                if path.is_file() and relative not in excluded:
                    archive.write(path, relative)
        verify_update_state.verify_backup(backup_path, snapshot)
        for relative in retained:
            with self.subTest(missing=relative):
                create_backup(self.home, backup_path, omit=relative)
                with self.assertRaisesRegex(verify_update_state.VerificationError, "missing live Hermes"):
                    verify_update_state.verify_backup(backup_path, snapshot)

    def test_pm_policy_preserves_generated_media_and_nested_user_data(self):
        paths = ('tools/python/runtime', 'installs/gen/dependencies', 'bws_cache.json',
                 'bws_cache.enc.json', 'op_cache.json', 'photon-sidecar.json')
        for prefix in ('', 'profiles/builder/', 'skills/custom/'):
            for name in (*paths, 'cache/generated/picture.png'):
                path = self.home / (prefix + name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('fixture')
        legacy = verify_update_state.create_snapshot(self.home)['files']
        self.assertIn('tools/python/runtime', legacy)
        self.assertNotIn('cache/generated/picture.png', legacy)
        marker = self.home / 'hermes-agent/pm/environments.py'
        marker.parent.mkdir(parents=True)
        marker.touch()
        files = verify_update_state.create_snapshot(self.home)['files']
        for prefix in ('', 'profiles/builder/'):
            for name in paths:
                self.assertNotIn(prefix + name, files)
            self.assertIn(prefix + 'cache/generated/picture.png', files)
        for name in paths:
            self.assertIn('skills/custom/' + name, files)

    def test_policy_transition_checks_old_files_even_when_new_backup_excludes_them(self):
        old_file = self.home / 'tools/personal-note.txt'
        old_file.parent.mkdir()
        old_file.write_text('keep this data')
        before = verify_update_state.create_snapshot(self.home)
        marker = self.home / 'hermes-agent/pm/environments.py'
        marker.parent.mkdir(parents=True)
        marker.touch()
        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)
        verify_update_state.compare_snapshots(before, after)
        old_file.unlink()
        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)
        with self.assertRaisesRegex(verify_update_state.VerificationError, 'disappeared'):
            verify_update_state.compare_snapshots(before, after)

    def test_runtime_exclusions_keep_home_and_profile_container_paths(self) -> None:
        for relative in (".", "profiles", "profiles/builder", "profiles/builder/cache",
                         "profiles/cache", "profiles/cache/cache", "profiles/browser_profiles/cache"):
            with self.subTest(path=relative):
                self.assertFalse(verify_update_state._excluded_runtime_path(Path(relative)))

    def test_missing_file_diagnostic_is_bounded_without_accepting_incomplete_backup(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)
        snapshot["files"] += [f"node/include/header-{index:05}.h" for index in range(10000)]
        archive = self.root / "incomplete.zip"
        create_backup(self.home, archive)
        with self.assertRaises(verify_update_state.VerificationError) as error:
            verify_update_state.verify_backup(archive, snapshot)
        self.assertIn("missing_count=10000;", str(error.exception)[:100])
        self.assertLess(len(str(error.exception)), 3000)

    def test_gateway_lock_disappearing_after_inventory_does_not_abort_snapshot(self) -> None:
        for relative in ("gateway.lock", "profiles/custom/gateway.lock"):
            with self.subTest(path=relative):
                lock = self.home / relative
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.write_text("temporary process lock")
                discover = verify_update_state.discover_backup_files

                def discover_then_release(home):
                    paths = discover(home)
                    lock.unlink()
                    return paths

                with mock.patch.object(verify_update_state, "discover_backup_files",
                                       side_effect=discover_then_release):
                    snapshot = verify_update_state.create_snapshot(self.home)

                self.assertNotIn(relative, snapshot["files"])
                self.assertNotIn(relative, snapshot["file_hashes"])
                self.assertIn("SOUL.md", snapshot["files"])
                backup_path = self.root / "backup.zip"
                create_backup(self.home, backup_path)
                verify_update_state.verify_backup(backup_path, snapshot)

    def test_disappearing_personal_file_still_aborts_snapshot(self) -> None:
        personal = self.home / "SOUL.md"
        discover = verify_update_state.discover_backup_files

        def discover_then_remove(home):
            paths = discover(home)
            personal.unlink()
            return paths

        with mock.patch.object(verify_update_state, "discover_backup_files",
                               side_effect=discover_then_remove):
            with self.assertRaises(FileNotFoundError):
                verify_update_state.create_snapshot(self.home)

    def test_unrelated_lock_files_remain_in_backup_inventory(self) -> None:
        dependency_lock = self.home / "skills/custom-review/package.lock"
        dependency_lock.write_text("persistent dependency state")
        snapshot = verify_update_state.create_snapshot(self.home)
        self.assertIn("skills/custom-review/package.lock", snapshot["files"])

    def test_worktree_git_files_are_not_required_but_working_files_are(self) -> None:
        worktrees = ["swarm/worktrees/builder", "swarm/worktrees/researcher",
                     "swarm/worktrees/reviewer", "skills/custom-worktree"]
        for relative in worktrees:
            directory = self.home / relative
            directory.mkdir(parents=True)
            (directory / ".git").write_text("gitdir: /external/repo/.git/worktrees/worker\n")
            (directory / "uncommitted.py").write_text("# preserve local changes\n")
            (directory / ".gitignore").write_text("*.pyc\n")

        snapshot = verify_update_state.create_snapshot(self.home)
        archive = self.root / "worktree-backup.zip"
        # Model the native archive independently: .git files are omitted even
        # when our verifier mistakenly expects them (the reported regression).
        with zipfile.ZipFile(archive, "w") as backup:
            for path in verify_update_state.discover_backup_files(self.home):
                if path.name != ".git":
                    backup.write(path, path.relative_to(self.home).as_posix())
        verify_update_state.verify_backup(archive, snapshot)
        for relative in worktrees:
            self.assertNotIn(f"{relative}/.git", snapshot["files"])
            self.assertNotIn(f"{relative}/.git", snapshot["file_hashes"])
            self.assertIn(f"{relative}/uncommitted.py", snapshot["files"])
            self.assertIn(f"{relative}/.gitignore", snapshot["files"])

        create_backup(self.home, archive, omit="swarm/worktrees/builder/uncommitted.py")
        with self.assertRaisesRegex(verify_update_state.VerificationError, "missing"):
            verify_update_state.verify_backup(archive, snapshot)

    def test_backup_missing_a_board_fails_closed(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)
        backup_path = self.root / "backup.zip"
        create_backup(
            self.home,
            backup_path,
            omit="kanban/boards/project-a/kanban.db",
        )

        with self.assertRaisesRegex(verify_update_state.VerificationError, "missing"):
            verify_update_state.verify_backup(backup_path, snapshot)

    def test_backup_missing_a_custom_skill_fails_closed(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)
        backup_path = self.root / "backup.zip"
        create_backup(
            self.home,
            backup_path,
            omit="skills/custom-review/SKILL.md",
        )

        with self.assertRaisesRegex(verify_update_state.VerificationError, "live Hermes files"):
            verify_update_state.verify_backup(backup_path, snapshot)

    def test_full_deployment_backup_verifies_profile_memory_and_workspace_manifest(self) -> None:
        required = ["profiles/custom/SOUL.md", "profiles/custom/memories/MEMORY.md",
                    "swarm/swarm.yaml", "operator-state/workspace-instructions.json"]
        for name in required:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("personal state")
        snapshot = verify_update_state.create_snapshot(self.home)
        backup_path = self.root / "backup.zip"
        for missing in required:
            with self.subTest(missing=missing):
                create_backup(self.home, backup_path, omit=missing)
                with self.assertRaisesRegex(verify_update_state.VerificationError, "missing"):
                    verify_update_state.verify_backup(backup_path, snapshot)

    def test_corrupt_database_inside_backup_fails_closed(self) -> None:
        snapshot = verify_update_state.create_snapshot(self.home)
        backup_path = self.root / "backup.zip"
        create_backup(
            self.home,
            backup_path,
            replacements={"kanban.db": b"not a SQLite database"},
        )

        with self.assertRaisesRegex(verify_update_state.VerificationError, "Kanban database"):
            verify_update_state.verify_backup(backup_path, snapshot)

    def test_corrupt_live_database_fails_closed(self) -> None:
        (self.home / "kanban.db").write_bytes(b"not a SQLite database")

        with self.assertRaisesRegex(verify_update_state.VerificationError, "Kanban database"):
            verify_update_state.create_snapshot(self.home)

    def test_post_update_status_change_fails_closed(self) -> None:
        before = verify_update_state.create_snapshot(self.home)
        connection = sqlite3.connect(self.home / "kanban.db")
        try:
            connection.execute("UPDATE tasks SET status = 'archived' WHERE id = 'task-0'")
            connection.commit()
        finally:
            connection.close()
        after = verify_update_state.create_snapshot(self.home)

        with self.assertRaisesRegex(verify_update_state.VerificationError, "status counts"):
            verify_update_state.compare_snapshots(before, after)

    def test_post_update_custom_skill_loss_fails_closed(self) -> None:
        before = verify_update_state.create_snapshot(self.home)
        (self.home / "skills" / "custom-review" / "SKILL.md").unlink()
        after = verify_update_state.create_snapshot(self.home)

        with self.assertRaisesRegex(verify_update_state.VerificationError, "files disappeared"):
            verify_update_state.compare_snapshots(before, after)

    def test_post_update_allows_proven_pm_rotation_and_plugin_check_reset(self):
        receipt_dir = self.home / "logs/update_receipts"
        receipt_dir.mkdir(parents=True)
        old_receipt = receipt_dir / "pm_20261130T124600Z-plugin-check-42-00000000000000000000000000000001.json"
        old_receipt.write_text("old receipt")
        for day in range(1, 21):
            receipt = receipt_dir / f"pm_202612{day:02d}T010203Z-sync-42-00000000000000000000000000000002.json"
            receipt.write_text(f"receipt {day}")
        markers = [self.home / prefix / "plugin-update-checks/last-run"
                   for prefix in ("", "profiles/builder")]
        for marker in markers:
            marker.parent.mkdir(parents=True)
            marker.write_text("check timestamp")
        unrelated = self.home / "skills/custom-review/plugin-update-checks/last-run"
        unrelated.parent.mkdir()
        unrelated.write_text("user file")
        before = verify_update_state.create_snapshot(self.home)
        for path in [old_receipt, *markers]:
            path.unlink()
        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)
        verify_update_state.compare_snapshots(before, after)

        unrelated.unlink()
        missing_skill = verify_update_state.create_snapshot(self.home)
        with self.assertRaisesRegex(verify_update_state.VerificationError, "skills/custom-review/"):
            verify_update_state.compare_snapshots(before, missing_skill)
        unrelated.write_text("user file")
        for receipt in list(receipt_dir.iterdir())[:2]:
            receipt.unlink()
        rotated_receipts = verify_update_state.create_snapshot(self.home)
        with self.assertRaisesRegex(verify_update_state.VerificationError, old_receipt.name):
            verify_update_state.compare_snapshots(before, rotated_receipts)

    def test_post_update_bundled_skill_rename_is_not_a_loss(self) -> None:
        # Hermes's own skill-sync renames/recategorizes bundled skills on
        # every update (e.g. skills/github/foo -> skills/web/foo). Same
        # content at a new path must not trip the missing-files guard.
        before = verify_update_state.create_snapshot(self.home)
        old_path = self.home / "skills" / "custom-review" / "SKILL.md"
        new_path = self.home / "skills" / "renamed-category" / "custom-review" / "SKILL.md"
        new_path.parent.mkdir(parents=True)
        new_path.write_bytes(old_path.read_bytes())
        old_path.unlink()
        after = verify_update_state.create_snapshot(self.home)

        verify_update_state.compare_snapshots(before, after)  # must not raise

    def test_deleting_one_of_two_identical_files_still_fails_closed(self) -> None:
        # Matching content alone must not excuse a deletion: every surviving
        # copy accounts for at most one moved file.
        duplicate = self.home / "skills" / "custom-review" / "SKILL.copy.md"
        duplicate.write_bytes((self.home / "skills" / "custom-review" / "SKILL.md").read_bytes())
        before = verify_update_state.create_snapshot(self.home)
        duplicate.unlink()
        after = verify_update_state.create_snapshot(self.home)

        with self.assertRaisesRegex(verify_update_state.VerificationError, "files disappeared"):
            verify_update_state.compare_snapshots(before, after)

    def test_snapshot_file_round_trip(self) -> None:
        snapshot_path = self.root / "snapshot.json"
        snapshot = verify_update_state.create_snapshot(self.home)

        verify_update_state.write_snapshot(snapshot, snapshot_path)

        self.assertEqual(verify_update_state.load_snapshot(snapshot_path), snapshot)
        self.assertEqual(json.loads(snapshot_path.read_text()), snapshot)

    def test_cli_parser_accepts_all_update_guard_commands(self) -> None:
        parser = verify_update_state.build_parser()

        snapshot_args = parser.parse_args(
            ["snapshot", "--hermes-home", str(self.home), "--output", "snapshot.json"]
        )
        backup_args = parser.parse_args(
            ["verify-backup", "--backup", "backup.zip", "--snapshot", "before.json"]
        )
        compare_args = parser.parse_args(
            ["compare", "--before", "before.json", "--after", "after.json"]
        )

        self.assertEqual(snapshot_args.command, "snapshot")
        self.assertEqual(backup_args.command, "verify-backup")
        self.assertEqual(compare_args.command, "compare")

    def test_archivable_file_skips_symlinks_excluded_names_and_directories(self) -> None:
        # symlink file
        link = self.home / "config-link.yaml"
        link.symlink_to(self.home / "config.yaml")
        self.assertIsNone(
            verify_update_state._archivable_file(self.home, self.home, "config-link.yaml")
        )
        # excluded file name
        (self.home / ".backup.lock").write_text("lock", encoding="utf-8")
        self.assertIsNone(
            verify_update_state._archivable_file(self.home, self.home, ".backup.lock")
        )
        # excluded file suffix
        (self.home / "data.db-wal").write_text("wal", encoding="utf-8")
        self.assertIsNone(
            verify_update_state._archivable_file(self.home, self.home, "data.db-wal")
        )
        # a directory, not a file
        subdir = self.home / "subdir"
        subdir.mkdir()
        self.assertIsNone(
            verify_update_state._archivable_file(self.home, self.home, "subdir")
        )
        # a file that resolves outside the inventory root
        outside = self.root / "outside.txt"
        outside.write_text("escape", encoding="utf-8")
        with self.assertRaisesRegex(verify_update_state.VerificationError, "escapes HERMES_HOME"):
            verify_update_state._archivable_file(self.home, self.root, "outside.txt")

    def _stage(self, name: str = ".hermes-backup-stage-" + "a" * 32) -> Path:
        stage = self.home / name
        stage.mkdir()
        marker = f"hermes-backup-stage-v1:{stage.name}\n".encode("ascii")
        (stage / "owner.lock").write_bytes(b"\x00" + marker)
        return stage

    def test_backup_stage_detection_requires_an_intact_lease(self) -> None:
        self.assertTrue(verify_update_state._is_backup_stage(self._stage()))

        not_a_stage = self.home / "hermes-agent" / "staging"
        not_a_stage.mkdir()
        self.assertFalse(verify_update_state._is_backup_stage(not_a_stage))

        unexpected = self._stage(".hermes-backup-stage-" + "b" * 32)
        (unexpected / "notes.txt").write_text("stray", encoding="utf-8")
        self.assertFalse(verify_update_state._is_backup_stage(unexpected))

        symlinked = self._stage(".hermes-backup-stage-" + "c" * 32)
        (symlinked / "snapshot.db").symlink_to(self.home / "config.yaml")
        self.assertFalse(verify_update_state._is_backup_stage(symlinked))

        nested = self._stage(".hermes-backup-stage-" + "d" * 32)
        (nested / "snapshot.db").mkdir()
        self.assertFalse(verify_update_state._is_backup_stage(nested))

        hardlinked = self._stage(".hermes-backup-stage-" + "e" * 32)
        payload = self.home / "shared.db"
        payload.write_text("shared", encoding="utf-8")
        os.link(payload, hardlinked / "snapshot.db")
        self.assertFalse(verify_update_state._is_backup_stage(hardlinked))

        aliased_lease = self._stage(".hermes-backup-stage-" + "f" * 32)
        os.link(aliased_lease / "owner.lock", self.home / "lease-alias")
        self.assertFalse(verify_update_state._is_backup_stage(aliased_lease))

        missing_lease = self._stage(".hermes-backup-stage-" + "1" * 32)
        (missing_lease / "owner.lock").unlink()
        self.assertFalse(verify_update_state._is_backup_stage(missing_lease))

        wrong_marker = self._stage(".hermes-backup-stage-" + "2" * 32)
        (wrong_marker / "owner.lock").write_bytes(b"\x00tampered\n")
        self.assertFalse(verify_update_state._is_backup_stage(wrong_marker))

    def test_current_backup_excludes_host_managed_and_bridge_transients(self) -> None:
        staging_source = self.home / "hermes-agent" / "hermes_cli" / "backup_staging.py"
        staging_source.parent.mkdir(parents=True)
        staging_source.write_text("installed staging walker\n", encoding="utf-8")
        excluded = [
            "portal-recovery/restore.json",
            "lost+found/orphaned-entry",
            "platforms/whatsapp/bridge.log",
            "whatsapp/bridge.log.1",
            "runtime/provider-plugins/stamp",
        ]
        for relative in excluded:
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("host managed", encoding="utf-8")
            with self.subTest(relative=relative):
                self.assertTrue(verify_update_state._excluded_runtime_path(
                    Path(relative), current_backup=True))
                self.assertFalse(verify_update_state._excluded_runtime_path(Path(relative)))
        stage = self._stage()
        files = {path.relative_to(self.home).as_posix()
                 for path in verify_update_state.discover_backup_files(self.home)}
        for relative in excluded:
            self.assertNotIn(relative, files)
        self.assertFalse(any(relative.startswith(stage.name) for relative in files))

    def test_profile_exclusions_follow_installed_backup_walker(self) -> None:
        cli = self.home / "hermes-agent/hermes_cli"
        cli.mkdir(parents=True)
        (cli / "backup_staging.py").touch()
        walker = cli / "backup.py"
        walker.write_text("return profile_root_entry(parts)\n")
        excluded = {"proxy_token", "profiles/a/PROXY_TOKEN", "profiles/b/.proxy_token.123.tmp",
                    "profiles/.new.staging-123/config.yaml", ".proxy_token.123.tmp"}
        kept = {"skills/a/proxy_token", "profiles/a/skills/proxy_token", "profiles/proxy_token/config.yaml",
                "profiles/new.staging-123/config.yaml", "profiles/a/.other.tmp", ".proxy_token.123"}
        for name in excluded | kept:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        before = verify_update_state.create_snapshot(self.home)
        self.assertTrue((excluded | kept).issubset(before["files"]))

        walker.write_text("return is_proxy_token_path(parts) or is_profile_staging(parts)\n")
        current = verify_update_state.create_snapshot(self.home)
        self.assertEqual(set(before["files"]) - set(current["files"]), excluded)
        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)
        self.assertEqual(after["files"], before["files"])

    def test_reserve_exclusion_follows_installed_runtime_and_preserves_old_inventory(self) -> None:
        agent = self.home / "hermes-agent"
        cli = agent / "hermes_cli"
        cli.mkdir(parents=True)
        (cli / "backup_staging.py").touch()
        (cli / "backup.py").write_text("_EXCLUDED_ROOT_DIRS = LOCAL_RUNTIME_ROOT_DIRS | other\n"
                                      "return is_proxy_token_path(parts) or is_profile_staging(parts)\n")
        constants = agent / "hermes_constants.py"
        constants.write_text('LOCAL_RUNTIME_ROOT_DIRS = frozenset({"node"})\n')
        excluded = {".disk_reserve", "profiles/a/.disk_reserve"}
        kept = {"skills/x/.disk_reserve", "profiles/a/skills/.disk_reserve", ".disk_reserve.bak"}
        for name in excluded | kept:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        before = verify_update_state.create_snapshot(self.home)
        self.assertTrue((excluded | kept).issubset(before["files"]))
        constants.unlink()
        self.assertEqual(verify_update_state.create_snapshot(self.home)["files"], before["files"])
        constants.write_text('DISK_RESERVE_NAME = ".disk_reserve"\n'
                             'LOCAL_RUNTIME_ROOT_DIRS = frozenset({"node", DISK_RESERVE_NAME})\n')
        current = verify_update_state.create_snapshot(self.home)
        self.assertEqual(set(before["files"]) - set(current["files"]), excluded)
        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)
        self.assertEqual(after["files"], before["files"])

    def test_previous_inventory_paths_must_stay_inside_home(self) -> None:
        for escape in ("../outside.txt", "/etc/passwd"):
            with self.subTest(path=escape):
                with self.assertRaisesRegex(
                        verify_update_state.VerificationError,
                        "previous inventory path escapes HERMES_HOME"):
                    verify_update_state.create_snapshot(self.home, previous_snapshot={"files": [escape]})

    def test_previous_inventory_keeps_live_files_listed_once(self) -> None:
        before = verify_update_state.create_snapshot(self.home)
        self.assertIn("skills/custom-review/SKILL.md", before["files"])

        after = verify_update_state.create_snapshot(self.home, previous_snapshot=before)

        self.assertEqual(after["files"].count("skills/custom-review/SKILL.md"), 1)

    def test_cli_snapshot_preserves_the_previous_inventory(self) -> None:
        before_path = self.root / "before.json"
        output_path = self.root / "after.json"
        verify_update_state.write_snapshot(verify_update_state.create_snapshot(self.home), before_path)
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["verify-update-state.py", "snapshot", "--hermes-home",
                                             str(self.home), "--output", str(output_path),
                                             "--before", str(before_path)]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(verify_update_state.main(), 0)
        self.assertIn("Hermes state snapshot verified", output.getvalue())
        self.assertEqual(verify_update_state.load_snapshot(output_path)["files"],
                         verify_update_state.load_snapshot(before_path)["files"])

    def test_previous_inventory_through_a_symlinked_parent_is_skipped(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside home\n", encoding="utf-8")
        (self.home / "linked").symlink_to(outside)

        snapshot = verify_update_state.create_snapshot(
            self.home, previous_snapshot={"files": ["linked/secret.txt"]})

        self.assertNotIn("linked/secret.txt", snapshot["files"])


if __name__ == "__main__":
    unittest.main()
