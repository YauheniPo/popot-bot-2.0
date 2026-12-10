"""Regression tests for local Hermes gateway patch migrations."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import runpy
import sys
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock
from typing import Optional


MODULE_PATH = Path(__file__).with_name("apply-hermes-patches.py")
SPEC = importlib.util.spec_from_file_location("apply_hermes_patches", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
apply_hermes_patches = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(apply_hermes_patches)


class FileMutationStopGateTests(unittest.TestCase):
    # Exact function from the pinned Hermes source. Execute the registered patch
    # against it, so missing patching reproduces the original premature stop.
    upstream = '''def _verify_on_stop_nudge(agent) -> Optional[str]:
    try:
        from agent.verification_stop import (
            build_verify_on_stop_nudge, verify_on_stop_enabled
        )

        if verify_on_stop_enabled():
            return build_verify_on_stop_nudge(
                session_id=getattr(agent, "session_id", None),
                changed_paths=getattr(agent, "_turn_file_mutation_paths", set()),
                attempts=getattr(agent, "_verification_stop_nudges", 0),
            )
    except Exception:
        logger.debug("verification stop-loop check failed", exc_info=True)
    return None
'''

    def setUp(self):
        self.verification = SimpleNamespace(
            verify_on_stop_enabled=mock.Mock(return_value=True),
            build_verify_on_stop_nudge=mock.Mock(return_value=None),
        )
        self.verify_hooks = SimpleNamespace(max_verify_nudges=mock.Mock(return_value=3))
        self.agent = SimpleNamespace(
            session_id="test-session",
            _turn_file_mutation_paths=set(),
            _turn_failed_file_mutations={"/workspace/test.py": {"tool": "write_file"}},
            _verification_stop_nudges=0,
            _file_mutations_still_failed=mock.Mock(side_effect=lambda failed: failed),
            _format_file_mutation_failure_footer=mock.Mock(return_value="Failed: /workspace/test.py"),
        )
        source = self.upstream
        for path, _marker, old, new in apply_hermes_patches._PATCHES:
            if path == "agent/turn_stop_gates.py":
                self.assertIn(old, source)
                source = source.replace(old, new, 1)
        namespace = {"Optional": Optional, "logger": mock.Mock()}
        exec(source, namespace)
        self.nudge = namespace["_verify_on_stop_nudge"]

    def call_nudge(self):
        with mock.patch.dict(sys.modules, {
            "agent.verification_stop": self.verification,
            "agent.verify_hooks": self.verify_hooks,
        }):
            return self.nudge(self.agent)

    def test_failed_write_without_successful_edits_requires_recovery(self):
        result = self.call_nudge()
        self.assertIsNotNone(result)
        self.assertIn("read_file", result)
        self.assertIn("Failed: /workspace/test.py", result)
        self.verification.build_verify_on_stop_nudge.assert_not_called()

    def test_failed_write_is_not_cleared_by_passing_verification_of_other_edits(self):
        self.agent._turn_file_mutation_paths = {"/workspace/other.py"}
        self.assertIsNotNone(self.call_nudge())
        self.verification.build_verify_on_stop_nudge.assert_not_called()

    def test_terminal_repair_is_rechecked_before_requesting_recovery(self):
        self.agent._file_mutations_still_failed.return_value = {}
        self.agent._file_mutations_still_failed.side_effect = None
        self.assertIsNone(self.call_nudge())
        self.agent._file_mutations_still_failed.assert_called_once_with(
            self.agent._turn_failed_file_mutations)
        self.verification.build_verify_on_stop_nudge.assert_called_once()
        self.agent._format_file_mutation_failure_footer.assert_not_called()

    def test_successful_retry_keeps_native_verification(self):
        self.agent._turn_failed_file_mutations = {}
        self.agent._turn_file_mutation_paths = {"/workspace/test.py"}
        self.verification.build_verify_on_stop_nudge.return_value = "Run tests"
        self.assertEqual(self.call_nudge(), "Run tests")
        self.verification.build_verify_on_stop_nudge.assert_called_once_with(
            session_id="test-session", changed_paths={"/workspace/test.py"}, attempts=0)

    def test_failure_recovery_uses_the_existing_bounded_nudge_budget(self):
        for attempt in range(self.verify_hooks.max_verify_nudges.return_value):
            self.agent._verification_stop_nudges = attempt
            self.assertIsNotNone(self.call_nudge())
        self.agent._verification_stop_nudges = self.verify_hooks.max_verify_nudges.return_value
        self.assertIsNone(self.call_nudge())
        self.verification.build_verify_on_stop_nudge.assert_called_once()

    def test_configured_recovery_limit_is_respected(self):
        self.verify_hooks.max_verify_nudges.return_value = 1
        self.assertIsNotNone(self.call_nudge())
        self.agent._verification_stop_nudges = 1
        self.assertIsNone(self.call_nudge())

    def test_disabled_stop_verification_does_not_force_recovery(self):
        self.verification.verify_on_stop_enabled.return_value = False
        self.assertIsNone(self.call_nudge())
        self.agent._file_mutations_still_failed.assert_not_called()
        self.verification.build_verify_on_stop_nudge.assert_not_called()

    def test_patch_is_idempotent_and_rejects_unknown_upstream(self):
        patch = next(patch for patch in apply_hermes_patches._PATCHES
                     if patch[0] == "agent/turn_stop_gates.py")
        state = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / patch[0]
            target.parent.mkdir()
            target.write_text(self.upstream, encoding="utf-8")
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", root), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(apply_hermes_patches._apply_one_patch(*patch, state),
                                 (1, None, True))
                first = target.read_text(encoding="utf-8")
                self.assertEqual(apply_hermes_patches._apply_one_patch(*patch, state),
                                 (0, None, False))
                self.assertEqual(target.read_text(encoding="utf-8"), first)
                target.write_text("# unknown upstream implementation\n", encoding="utf-8")
                self.assertEqual(apply_hermes_patches._apply_one_patch(*patch, {}),
                                 (0, patch[0], False))
                self.assertEqual(target.read_text(encoding="utf-8"),
                                 "# unknown upstream implementation\n")


class ApplyHermesPatchesTests(unittest.TestCase):
    def test_cron_activity_uses_the_shared_fire_claim_instead_of_process_local_state(self):
        patch = next(p for p in apply_hermes_patches._PATCHES
                     if p[1] == "# Local Hermes: shared cron activity")
        source = 'def annotate(job, profile, home, heartbeat_age=None):\n' + patch[2] + '\n    }\n'
        namespace = {}
        exec(source.replace(patch[2], patch[3], 1), namespace)
        claim_check = mock.Mock(return_value=True)
        native = SimpleNamespace(_claim_is_live=claim_check, FIRE_CLAIM_TTL_SECONDS=123)
        with mock.patch.dict(sys.modules, {"cron.jobs": native}):
            result = namespace["annotate"]({"id": "same-id", "fire_claim": {"by": "cli"}},
                                           "default", Path("/home/default"))
            self.assertTrue(result["is_running"])
            self.assertEqual(result["profile"], "default")
            self.assertEqual(claim_check.call_args.args[0], {"by": "cli"})
            self.assertIsNotNone(claim_check.call_args.args[1].tzinfo)
            self.assertEqual(claim_check.call_args.args[2], 123)
            claim_check.return_value = False
            other = namespace["annotate"]({"id": "same-id"}, "other", Path("/home/other"))
            self.assertFalse(other["is_running"])
            self.assertIsNone(claim_check.call_args.args[0])

    def test_backup_only_patch_selection_contains_only_the_mandatory_backup(self):
        patches = [
            ("gateway/run.py", "gateway", "old", "new"),
            (apply_hermes_patches._BACKUP_PATH, "backup", "old", "new"),
        ]
        with mock.patch.object(apply_hermes_patches, "_PATCHES", patches):
            selected = apply_hermes_patches._patches_for_run(backup_only=True)
        self.assertEqual([patch[0] for patch in selected], [apply_hermes_patches._BACKUP_PATH])

    def test_digest_cards_are_confirmed_before_summary_and_failure_stops_summary(self):
        from hermes.skills.ai_digest.scripts import feedback

        patch = next(p for p in apply_hermes_patches._PATCHES
                     if p[1] == "# Local Hermes: digest card delivery")
        for failure in (False, True):
            with self.subTest(failure=failure):
                events = []

                def send_cards(*args):
                    events.append("cards")
                    if failure:
                        raise RuntimeError("failed")

                ns = {"digest_target_ok": True,
                      "digest_feedback": SimpleNamespace(
                          deliver_cards_to_telegram=send_cards,
                          delivery_error_detail=feedback.delivery_error_detail),
                      "digest_cards_path": Path("raw.json"), "state_dir": Path("."),
                      "job": {"origin": {"user_id": "owner"}},
                      "targets": [{"platform": "telegram"}],
                      "t": SimpleNamespace(where="telegram", live_adapter_ready=True),
                      "cleaned_delivery_content": "summary", "media_files": [],
                      "delivery_errors": [], "unverified_targets": [], "reached": 0,
                      "_deliver_standalone": mock.Mock(),
                      "_deliver_via_live_adapter": lambda *a, **kw: events.append("summary") or True}
                code = "for target in targets:\n" + patch[3]
                with mock.patch.dict(sys.modules, {"gateway.platforms._shared": SimpleNamespace(
                        get_scoped_secret=lambda name: "test-token")}):
                    exec(code, ns)
                self.assertEqual(events, ["cards"] if failure else ["cards", "summary"])
                self.assertEqual(bool(ns["delivery_errors"]), failure)
                self.assertEqual(ns["reached"], 0 if failure else 1)
                ns["_deliver_standalone"].assert_not_called()

    def test_digest_card_failure_retains_safe_reason_in_cron_delivery_status(self):
        from hermes.skills.ai_digest.scripts import feedback
        from urllib.error import HTTPError

        patch = next(p for p in apply_hermes_patches._PATCHES
                     if p[1] == "# Local Hermes: digest card delivery")
        body = io.BytesIO(b'{"ok":false,"description":"Bad Request: message thread not found"}')
        error = HTTPError("https://api.telegram.org/botsecret/sendMessage", 400,
                          "Bad Request", {}, body)
        with mock.patch.object(feedback, "urlopen", side_effect=error):
            try:
                feedback.telegram_send("secret", "sendMessage", {"chat_id": 1})
            except RuntimeError as caught:
                failure = caught
        namespace = {"digest_target_ok": True, "digest_feedback": feedback,
                     "digest_cards_path": Path("raw.json"), "state_dir": Path("."),
                     "job": {"origin": {"user_id": "owner"}},
                     "targets": [{"platform": "telegram"}],
                     "t": SimpleNamespace(where="telegram", live_adapter_ready=True),
                     "cleaned_delivery_content": "summary", "media_files": [],
                     "delivery_errors": [], "unverified_targets": [],
                     "_deliver_standalone": mock.Mock(),
                     "_deliver_via_live_adapter": mock.Mock()}
        with mock.patch.object(feedback, "deliver_cards_to_telegram", side_effect=failure), \
                mock.patch.dict(sys.modules, {"gateway.platforms._shared": SimpleNamespace(
                    get_scoped_secret=lambda name: "secret")}):
            exec("for target in targets:\n" + patch[3], namespace)
        detail = namespace["delivery_errors"][0]
        self.assertIn("HTTP 400", detail)
        self.assertIn("message thread not found", detail)
        self.assertNotIn("secret", detail)
        namespace["_deliver_via_live_adapter"].assert_not_called()
        namespace["_deliver_standalone"].assert_not_called()

    def test_digest_summary_without_artifacts_cannot_reach_transport(self):
        patch = next(p for p in apply_hermes_patches._PATCHES
                     if p[1] == "# Local Hermes: digest feedback loader")
        loader = patch[3].split("    from gateway.config import load_gateway_config")[0]
        namespace = {"os": os}
        exec("def prepare(job, content, for_failure=False):\n" + loader
             + "\n    return 'transport reached'\n", namespace)
        with mock.patch.dict(os.environ, {"AI_DIGEST_SKILL_DIR": ""}):
            error = namespace["prepare"]({"skill": "ai_digest"}, "Все карточки готовы")
        self.assertNotEqual(error, "transport reached")
        self.assertIn("digest", error)
        self.assertEqual(namespace["prepare"]({"skill": "ai_digest"}, "failed", True),
                         "transport reached")
        self.assertEqual(namespace["prepare"]({"skill": "ai_digest"}, "failed: NEWS_CARDS:", True),
                         "transport reached")
        self.assertEqual(namespace["prepare"]({"skill": "other"}, "normal result"),
                         "transport reached")
        self.assertEqual(namespace["prepare"]({"skill": "other"}, "Documented marker: NEWS_CARDS:"),
                         "transport reached")

    def test_digest_feedback_is_wired_into_cron_delivery_and_telegram_callbacks(self):
        patches = {marker: (path, old, new)
                   for path, marker, old, new in apply_hermes_patches._PATCHES}
        self.assertIn("# Local Hermes: digest feedback loader", patches)
        self.assertIn("# Local Hermes: digest card prerequisites", patches)
        self.assertIn("# Local Hermes: digest card delivery", patches)
        self.assertIn("# Local Hermes: digest feedback callback", patches)
        self.assertEqual(patches["# Local Hermes: digest card delivery"][0],
                         "cron/scheduler_delivery.py")
        self.assertEqual(patches["# Local Hermes: digest feedback callback"][0],
                         "plugins/platforms/telegram/adapter.py")

    def test_filtered_marker_cannot_publish_a_misleading_summary(self):
        patch = next(p for p in apply_hermes_patches._PATCHES
                     if p[1] == "# Local Hermes: digest feedback loader")
        loader = patch[3].split("    from gateway.config import load_gateway_config")[0]
        namespace = {"os": os}
        exec("def prepare(job, content, for_failure=False):\n" + loader
             + "\n    return 'transport reached'\n", namespace)
        with tempfile.TemporaryDirectory() as directory:
            filtered = Path(directory) / "filtered-20261014-070202-e7d3e121.json"
            filtered.write_text("{}")
            env = {"AI_DIGEST_STATE_DIR": directory,
                   "AI_DIGEST_SKILL_DIR": str(MODULE_PATH.parents[1] / "skills/ai_digest")}
            with mock.patch.dict(os.environ, env):
                result = namespace["prepare"]({"skills": ["ai_digest"]},
                                              f"Все карточки готовы\nNEWS_CARDS:{filtered}")
            self.assertIn("invalid or unavailable", result)
            self.assertNotEqual(result, "transport reached")

    def test_cron_helper_install_is_idempotent_and_rejects_symlink_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_dir = root / "source"
            source_dir.mkdir()
            script = source_dir / "apply-hermes-patches.py"
            source = source_dir / "cron_shared_model.py"
            source.write_bytes(MODULE_PATH.with_name("cron_shared_model.py").read_bytes())
            install = root / "install"
            target = install / "cron/shared_model.py"
            target.parent.mkdir(parents=True)
            with mock.patch.object(apply_hermes_patches, "__file__", str(script)), \
                    mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", install):
                self.assertTrue(apply_hermes_patches._install_cron_helper("cron_shared_model.py", "shared_model.py"))
                self.assertEqual(target.read_bytes(), source.read_bytes())
                self.assertFalse(apply_hermes_patches._install_cron_helper("cron_shared_model.py", "shared_model.py"))

                outside = root / "outside.py"
                outside.write_text("keep")
                target.unlink()
                target.symlink_to(outside)
                with self.assertRaisesRegex(apply_hermes_patches.PatchMigrationError, "must not be a symlink"):
                    apply_hermes_patches._install_cron_helper("cron_shared_model.py", "shared_model.py")
                self.assertEqual(outside.read_text(), "keep")

    def test_main_reports_cron_helper_installation_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            migrations = {
                name: mock.Mock(return_value=0)
                for name in ("_migrate_installed_model_global", "_migrate_installed_gw_restart",
                             "_migrate_installed_doctor_handler", "_migrate_installed_telegram_usage_ranking",
                             "_migrate_installed_portal_info")
            }
            install = mock.Mock()

            def install_with_one_failure(*_arguments):
                if install.call_count == 2:
                    raise OSError("disk full")
                return False

            install.side_effect = install_with_one_failure
            output, errors = io.StringIO(), io.StringIO()
            with mock.patch.multiple(
                apply_hermes_patches,
                HERMES_AGENT_DIR=Path(directory), _PATCHES=(),
                _load_patch_state=mock.Mock(return_value={}), _save_patch_state=mock.Mock(),
                _install_cron_helper=install, **migrations,
            ), mock.patch("sys.stdout", output), mock.patch("sys.stderr", errors):
                self.assertEqual(apply_hermes_patches.main(), 1)
            self.assertIn("cannot install cron helper: disk full", errors.getvalue())
            self.assertIn("cron/shared_model.py", errors.getvalue())

    def test_backup_only_cli_dispatch_and_repeat(self):
        script_path = str(MODULE_PATH)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "hermes_cli/backup.py"
            target.parent.mkdir()
            target.write_text('_EXCLUDED_NAMES = {".backup.lock", "gateway.pid", "cron.pid"}\n')
            with mock.patch.dict(os.environ, {"HERMES_INSTALL_DIR": directory}), \
                    mock.patch.object(sys, "argv", [script_path, "--backup-only"]):
                for _ in range(2):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path(script_path, run_name="__main__")
                    self.assertEqual(result.exception.code, 0)
                    self.assertEqual(target.read_text().count('"gateway.lock"'), 1)

    def test_allow_unmatched_backup_requires_backup_only_cli(self):
        script_path = str(MODULE_PATH)
        with mock.patch.object(sys, "argv", [script_path, "--allow-unmatched-backup"]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(script_path, run_name="__main__")
        self.assertEqual(result.exception.code, 2)
        self.assertIn("requires --backup-only", stderr.getvalue())

    def test_backup_only_patches_without_gateway_files_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hermes_cli/backup.py"
            target.parent.mkdir()
            target.write_text('_EXCLUDED_NAMES = {".backup.lock", "gateway.pid", "cron.pid"}\n')
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", root), \
                    mock.patch.object(apply_hermes_patches, "_migrate_installed_model_global") as migrate:
                self.assertEqual(apply_hermes_patches.main(backup_only=True), 0)
                first = target.read_text()
                self.assertIn('"gateway.lock"', first)
                self.assertEqual(apply_hermes_patches.main(backup_only=True), 0)
                self.assertEqual(target.read_text(), first)
                migrate.assert_not_called()

    def test_backup_only_rejects_unknown_archiver_without_source_update(self):
        source = '# unknown backup implementation\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hermes_cli/backup.py"
            target.parent.mkdir()
            target.write_text(source)
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", root), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(apply_hermes_patches.main(backup_only=True), 1)
                self.assertEqual(target.read_text(), source)
                self.assertIn("ERROR", stderr.getvalue())
                self.assertFalse((root / apply_hermes_patches._STATE_FILE).exists())

    def test_backup_only_warns_on_older_installed_archiver_without_writing(self):
        # Hermes 0.21.0 spells the set over several lines; the pre-update backup
        # of that install must not abort the upgrade to a pin with the new anchor.
        source = ('_EXCLUDED_NAMES = {\n    ".backup.lock",\n    "gateway.pid",\n'
                  '    "cron.pid",\n}\n')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hermes_cli/backup.py"
            target.parent.mkdir()
            target.write_text(source)
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", root), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(apply_hermes_patches.main(
                    backup_only=True, allow_unmatched_backup=True), 0)
                self.assertEqual(target.read_text(), source)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn("does not match the pinned", stderr.getvalue())

    def test_full_run_still_rejects_unknown_backup_source(self):
        source = "# unknown backup implementation\n"
        state = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "hermes_cli/backup.py"
            target.parent.mkdir()
            target.write_text(source)
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", root), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                _path, marker, old, new = next(
                    patch for patch in apply_hermes_patches._PATCHES
                    if patch[0] == apply_hermes_patches._BACKUP_PATH)
                self.assertEqual(_path, apply_hermes_patches._BACKUP_PATH)
                delta, failure, changed = apply_hermes_patches._apply_one_patch(
                    _path, marker, old, new, state)
                self.assertEqual((delta, failure, changed), (0, _path, False))
                self.assertEqual(target.read_text(), source)

    def test_registry_migration_makes_underscore_name_canonical(self) -> None:
        retired = apply_hermes_patches._RETIRED_MODEL_GLOBAL
        source = f'''    # Local Hermes: {retired} CommandDef
    CommandDef("{retired}", "Set the global default model for all topics/sessions", "Configuration",
               aliases=("model_global",),
               args_hint="[model] [--provider name]",
               busy_policy="reject", busy_handler="{retired}"),
'''

        migrated, changed = apply_hermes_patches._migrate_model_global_source(
            "hermes_cli/commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn('CommandDef("model_global"', migrated)
        self.assertIn('busy_handler="model"', migrated)
        self.assertNotIn('aliases=("model_global",)', migrated)
        self.assertNotIn(retired, migrated)

    def test_old_usage_handler_migrates_to_global_picker(self) -> None:
        retired = apply_hermes_patches._RETIRED_MODEL_GLOBAL
        source = f'''    async def _handle_model_global_command(self, event: MessageEvent) -> Optional[str]:
        """Handle /{retired} — switch model persistently for ALL topics/sessions.
        """
        raw_args = event.get_command_args().strip()
        if not raw_args:
            return (
                "Usage: /{retired} <model> [--provider <provider>]\\n"
                "Sets the global default model in config.yaml — applies to every "
                "topic/session, not just this one."
            )
        # Local Hermes: {retired} handler
'''

        migrated, changed = apply_hermes_patches._migrate_model_global_source(
            "gateway/slash_commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn('event.text = "/model --global"', migrated)
        self.assertIn("# Local Hermes: model_global handler", migrated)
        self.assertNotIn("Usage:", migrated)
        self.assertNotIn(retired, migrated)

        second_pass, second_changed = apply_hermes_patches._migrate_model_global_source(
            "gateway/slash_commands.py", migrated
        )
        self.assertFalse(second_changed)
        self.assertEqual(second_pass, migrated)

    def test_route_migration_removes_retired_alias(self) -> None:
        retired = apply_hermes_patches._RETIRED_MODEL_GLOBAL
        source = f'''        if canonical in ("{retired}", "model_global"):
            # Local Hermes: {retired} route
            return await self._handle_model_global_command(event)
'''

        migrated, changed = apply_hermes_patches._migrate_model_global_source(
            "gateway/run.py", source
        )

        self.assertTrue(changed)
        self.assertIn('if canonical == "model_global":', migrated)
        self.assertNotIn(retired, migrated)

    def test_route_migration_ignores_unrelated_retired_text(self) -> None:
        retired = apply_hermes_patches._RETIRED_MODEL_GLOBAL
        source = f'''        # Upstream migration note: /{retired} was renamed.
        if canonical in ("{retired}", "model_global"):
            # Local Hermes: {retired} route
            return await self._handle_model_global_command(event)
'''

        migrated, changed = apply_hermes_patches._migrate_model_global_source(
            "gateway/run.py", source
        )

        self.assertTrue(changed)
        self.assertIn(f"/{retired} was renamed", migrated)
        self.assertNotIn(f"# Local Hermes: {retired} route", migrated)
        self.assertIn('if canonical == "model_global":', migrated)

    def test_gw_restart_registry_migration_makes_it_canonical(self) -> None:
        source = '''    CommandDef("restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("gw-restart",)),
'''

        migrated, changed = apply_hermes_patches._migrate_gw_restart_source(
            "hermes_cli/commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn("# Local Hermes: gw-restart canonical", migrated)
        self.assertIn('CommandDef("gw-restart"', migrated)
        self.assertIn('aliases=("restart", "gw_restart")', migrated)

    def test_gw_restart_route_migration_makes_it_canonical(self) -> None:
        source = '''        if canonical in ("restart", "gw-restart"):
            # /gw-restart is the user-facing alias; /restart is kept for
            # backward compatibility with scripts that already use it.
            return await self._handle_restart_command(event)
'''

        migrated, changed = apply_hermes_patches._migrate_gw_restart_source(
            "gateway/run.py", source
        )

        self.assertTrue(changed)
        self.assertIn("# Local Hermes: gw-restart route", migrated)
        self.assertIn('if canonical in ("restart", "gw-restart"):', migrated)

    def test_gw_restart_migration_accepts_legacy_underscore_aliases(self) -> None:
        registry = '''    CommandDef("restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("gw-restart", "gw_restart")),
'''
        route = '''        if canonical in ("restart", "gw-restart", "gw_restart"):
            # Earlier local route comment.
            return await self._handle_restart_command(event)
'''

        migrated_registry, registry_changed = apply_hermes_patches._migrate_gw_restart_source(
            "hermes_cli/commands.py", registry
        )
        migrated_route, route_changed = apply_hermes_patches._migrate_gw_restart_source(
            "gateway/run.py", route
        )

        self.assertTrue(registry_changed)
        self.assertTrue(route_changed)
        self.assertIn("# Local Hermes: gw-restart canonical", migrated_registry)
        self.assertIn("# Local Hermes: gw-restart route", migrated_route)

    def test_gw_restart_registry_migration_accepts_underscore_only_alias(self) -> None:
        source = '''    CommandDef("restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("gw_restart",)),
'''

        migrated, changed = apply_hermes_patches._migrate_gw_restart_source(
            "hermes_cli/commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn('CommandDef("gw-restart"', migrated)

    def test_gw_restart_registry_migration_adds_missing_marker_to_canonical_form(self) -> None:
        source = '''    CommandDef("gw-restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("restart", "gw_restart")),
'''

        migrated, changed = apply_hermes_patches._migrate_gw_restart_source(
            "hermes_cli/commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn("# Local Hermes: gw-restart canonical", migrated)
        self.assertIn('aliases=("restart", "gw_restart")', migrated)

    def test_main_recovers_from_partially_migrated_legacy_patch_set(self) -> None:
        # Look patches up by marker: index-based lookups silently rot whenever
        # an upstream refactor adds, drops, or reorders a patch.
        replacements = {
            marker: new for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }
        legacy_markers = [
            "# Local Hermes: model_global CommandDef",
            "# Local Hermes: gw-restart canonical",
            "# Local Hermes: model_global handler",
            "# Local Hermes: model_global route",
            "# Local Hermes: gw-restart route",
            "# Local Hermes: status reasoning",
        ]
        legacy_paths = dict.fromkeys(legacy_markers, "gateway/slash_commands.py")
        for marker in ("# Local Hermes: model_global CommandDef", "# Local Hermes: gw-restart canonical"):
            legacy_paths[marker] = "hermes_cli/commands.py"
        for marker in ("# Local Hermes: model_global route", "# Local Hermes: gw-restart route"):
            legacy_paths[marker] = "gateway/run.py"
        legacy_patches = [
            # This fixture represents the old monolithic layout, even when
            # the current release's registry targets split upstream modules.
            (legacy_paths[marker], marker, old, new)
            for _path, marker, old, new in apply_hermes_patches._PATCHES
            if marker in legacy_markers
        ]
        self.assertEqual(len(legacy_patches), len(legacy_markers))

        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            commands = install_dir / "hermes_cli" / "commands.py"
            slash_commands = install_dir / "gateway" / "slash_commands.py"
            run = install_dir / "gateway" / "run.py"
            commands.parent.mkdir(parents=True)
            slash_commands.parent.mkdir(parents=True)
            commands.write_text(
                replacements["# Local Hermes: model_global CommandDef"]
                + '''    CommandDef("restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("gw-restart",)),
''',
                encoding="utf-8",
            )
            slash_commands.write_text(
                replacements["# Local Hermes: model_global handler"]
                + replacements["# Local Hermes: status reasoning"],
                encoding="utf-8",
            )
            run.write_text(
                replacements["# Local Hermes: model_global route"]
                + '''        if canonical in ("restart", "gw-restart"):
            # /gw-restart is the user-facing alias; /restart is kept for
            # backward compatibility with scripts that already use it.
            return await self._handle_restart_command(event)
''',
                encoding="utf-8",
            )

            with (
                mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", install_dir),
                mock.patch.object(apply_hermes_patches, "_PATCHES", legacy_patches),
            ):
                (install_dir / "cron").mkdir()
                self.assertEqual(apply_hermes_patches.main(), 0)

            self.assertIn(
                "# Local Hermes: gw-restart canonical",
                commands.read_text(encoding="utf-8"),
            )
            self.assertIn(
                "# Local Hermes: gw-restart route",
                run.read_text(encoding="utf-8"),
            )

    def test_new_patch_definitions_contain_only_underscore_command(self) -> None:
        retired = apply_hermes_patches._RETIRED_MODEL_GLOBAL
        patch_payload = "\n".join(
            part
            for _relative_path, marker, old, new in apply_hermes_patches._PATCHES
            for part in (marker, old, new)
        )

        self.assertIn("model_global", patch_payload)
        self.assertNotIn(retired, patch_payload)

    def test_qualified_model_target_selects_the_named_provider(self) -> None:
        patches = {
            marker: new for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }
        helper = patches["# Local Hermes: qualified provider/model target"].split(
            "\ndef parse_model_switch_args", 1)[0]
        namespace = {}
        aliases = {"nim": "nvidia"}

        def normalize(name):
            return aliases.get(name, name)

        known_providers = {"nous", "nvidia", "ollama-cloud", "openrouter", "anthropic", "openai"}
        provider_module = SimpleNamespace(
            get_provider=lambda name, **_kwargs: object() if normalize(name) in known_providers else None,
            normalize_provider=normalize,
        )
        with mock.patch.dict(sys.modules, {
            "hermes_cli": mock.Mock(), "hermes_cli.providers": provider_module,
        }):
            exec(helper, namespace)
            parse = namespace["_local_qualified_model_target"]
            self.assertEqual(parse("nous/meituan/longcat-2.0:free", ""),
                             ("meituan/longcat-2.0:free", "nous"))
            self.assertEqual(parse("nvidia/nvidia/nemotron-3-super", ""),
                             ("nvidia/nemotron-3-super", "nvidia"))
            self.assertEqual(parse("nim/nvidia/nemotron-3-super", ""),
                             ("nvidia/nemotron-3-super", "nvidia"))
            self.assertEqual(parse("ollama-cloud/deepseek-ai/deepseek-v4.1-flash", ""),
                             ("deepseek-ai/deepseek-v4.1-flash", "ollama-cloud"))
            self.assertEqual(parse("openrouter/anthropic/claude-sonnet-4", ""),
                             ("anthropic/claude-sonnet-4", "openrouter"))
            self.assertEqual(parse("anthropic/claude-sonnet-4", ""),
                             ("claude-sonnet-4", "anthropic"))
            self.assertEqual(parse("inclusionai/ling-3.0:free", ""),
                             ("inclusionai/ling-3.0:free", ""))
            self.assertEqual(parse("nous/model", "openrouter"),
                             ("nous/model", "openrouter"))
        self.assertIn("_local_qualified_model_target", patches[
            "# Local Hermes: parse qualified provider/model target"
        ])

    def test_model_parser_keeps_global_scope_with_qualified_provider(self) -> None:
        patches = {
            marker: (old, new)
            for _path, marker, old, new in apply_hermes_patches._PATCHES
        }
        source = '''def parse_model_switch_args(raw: str) -> ModelSwitchRequest:
    parsed = parse_model_flags_detailed(raw)
    errors = []
    scope = "global" if parsed.is_global else "default"
    return ModelSwitchRequest(
        raw=raw, target=parsed.model_input, scope=scope, errors=tuple(errors),
        **{f: getattr(parsed, f)
           for f in ("explicit_provider", "reasoning_effort", "is_global", "is_session", "is_once", "force_refresh")})
'''
        for marker in (
            "# Local Hermes: qualified provider/model target",
            "# Local Hermes: parse qualified provider/model target",
        ):
            old, new = patches[marker]
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new, 1)

        def parse_flags(raw):
            return SimpleNamespace(
                model_input=raw.replace("--global", "").strip(),
                explicit_provider="", reasoning_effort="", is_global="--global" in raw,
                is_session=False, is_once=False, force_refresh=False,
            )

        provider_module = SimpleNamespace(
            get_provider=lambda name, **_kwargs: object() if name in {"nous", "ollama-cloud"} else None,
            normalize_provider=lambda name: name,
        )
        namespace = {
            "ModelSwitchRequest": lambda **values: SimpleNamespace(**values),
            "parse_model_flags_detailed": parse_flags,
        }
        with mock.patch.dict(sys.modules, {
            "hermes_cli": mock.Mock(), "hermes_cli.providers": provider_module,
        }):
            exec(source, namespace)
            request = namespace["parse_model_switch_args"](
                "ollama-cloud/deepseek-ai/deepseek-v4.1-flash --global")
        self.assertEqual(request.target, "deepseek-ai/deepseek-v4.1-flash")
        self.assertEqual(request.explicit_provider, "ollama-cloud")
        self.assertEqual(request.scope, "global")
        global_handler = next(new for _path, marker, _old, new in apply_hermes_patches._PATCHES
                              if marker == "# Local Hermes: model_global handler")
        self.assertIn('event.text = f"/model {raw_args} --global"', global_handler)

    def test_telegram_final_model_route_is_copyable_and_uses_result_provider(self) -> None:
        patches = {
            marker: new for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }
        namespace = {}
        helper = patches["# Local Hermes: copyable Telegram model route"].split(
            "\nclass GatewayTurnPersistenceMixin", 1)[0]
        exec(helper, namespace)
        footer = namespace["_local_telegram_model_route"]
        self.assertEqual(
            footer({"provider": "nous", "model": "meituan/longcat-2.0:free"}),
            "🤖 **Model:**\n```\nnous/meituan/longcat-2.0:free\n```",
        )
        self.assertEqual(footer({"provider": "", "model": "model"}), "")
        self.assertEqual(footer({"provider": "nous", "model": "bad```model"}), "")
        self.assertEqual(footer({"provider": "nous", "model": "bad\nmodel"}), "")
        self.assertNotIn("secret", footer({"provider": "nous", "model": "model",
                                                "api_key": "secret"}))
        self.assertIn('"provider": getattr(agent, "provider", None)', patches[
            "# Local Hermes: return actual turn provider"
        ])
        self.assertIn("source.platform == Platform.TELEGRAM", patches[
            "# Local Hermes: deliver Telegram model route"
        ])
        self.assertIn("await adapter.send(source.chat_id, model_route", patches[
            "# Local Hermes: streamed Telegram model route"
        ])
        self.assertIn('return f"{response}\\n\\n{model_route}"', patches[
            "# Local Hermes: append Telegram model route"
        ])

    def test_telegram_model_route_follows_normal_and_streamed_final_delivery(self) -> None:
        patches = {
            marker: (old, new)
            for _path, marker, old, new in apply_hermes_patches._PATCHES
        }
        source = '''async def deliver(self, source, event, agent_result, response, _intentional_silence, streamed):
        adapter = self._delivery_adapter_for(source)
        # Auto voice reply (TTS audio before the text) unless streaming TTS already delivered audio.
        if streamed:
            # Return None so the body isn't sent twice; stash the delivered text on the event for the
            return None
        return response

    # Chat-side next steps keyed by HTTP status; Hermes commands only'''
        for marker in (
            "# Local Hermes: deliver Telegram model route",
            "# Local Hermes: streamed Telegram model route",
            "# Local Hermes: append Telegram model route",
        ):
            old, new = patches[marker]
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new, 1)
        footer = patches["# Local Hermes: copyable Telegram model route"][1].split(
            "\nclass GatewayTurnPersistenceMixin", 1)[0]
        namespace = {
            "Platform": SimpleNamespace(TELEGRAM="telegram"),
            "logger": mock.Mock(),
        }
        exec(footer + "\n" + source, namespace)
        send = mock.AsyncMock()
        runner = SimpleNamespace(
            _delivery_adapter_for=lambda _source: SimpleNamespace(send=send),
            _event_thread_metadata=lambda *_args: {},
        )
        result = {"provider": "nous", "model": "meituan/longcat-2.0:free"}
        event = object()
        telegram = SimpleNamespace(platform="telegram", chat_id="chat")
        other = SimpleNamespace(platform="discord", chat_id="chat")

        normal = asyncio.run(namespace["deliver"](
            runner, telegram, event, result, "Answer", False, False))
        self.assertEqual(normal, "Answer\n\n🤖 **Model:**\n```\nnous/meituan/longcat-2.0:free\n```")
        self.assertIsNone(asyncio.run(namespace["deliver"](
            runner, telegram, event, result, "Answer", False, True)))
        send.assert_awaited_once_with("chat", "🤖 **Model:**\n```\nnous/meituan/longcat-2.0:free\n```", metadata={})
        self.assertEqual(asyncio.run(namespace["deliver"](
            runner, other, event, result, "Answer", False, False)), "Answer")
        self.assertEqual(asyncio.run(namespace["deliver"](
            runner, telegram, event, result, "", True, False)), "")

    def test_doctor_patch_is_a_gateway_only_fixed_argument_diagnostic(self) -> None:
        patches = {
            marker: new
            for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }

        self.assertIn(
            'CommandDef("doctor", "Run read-only Hermes diagnostics", "Info"',
            patches["# Local Hermes: doctor CommandDef"],
        )
        self.assertIn(
            "gateway_only=True", patches["# Local Hermes: doctor CommandDef"]
        )
        self.assertIn('"doctor",', patches["# Local Hermes: doctor handler"])
        self.assertIn(
            "asyncio.create_subprocess_exec", patches["# Local Hermes: doctor handler"]
        )
        self.assertIn(
            "*command,", patches["# Local Hermes: doctor handler"]
        )
        self.assertNotIn(
            "str(_resolve_hermes_bin())", patches["# Local Hermes: doctor handler"]
        )
        self.assertNotIn("shell=True", patches["# Local Hermes: doctor handler"])
        # The split upstream dispatcher derives handler names from this tuple.
        self.assertIn(
            '"doctor",',
            patches["# Local Hermes: doctor route"],
        )

    def run_doctor_handler(self, script, deadline):
        handler = next(new for _, marker, _, new in apply_hermes_patches._PATCHES
                       if marker == "# Local Hermes: doctor handler")
        namespace = {"asyncio": asyncio, "MessageEvent": object, "os": os}
        exec(textwrap.dedent(handler), namespace)
        gateway = SimpleNamespace(_resolve_hermes_bin=lambda: [sys.executable, "-c", script])
        with mock.patch.dict(sys.modules, {"gateway.run": gateway}), mock.patch.object(
                asyncio, "wait_for", deadline):
            return asyncio.run(namespace["_handle_doctor_command"](None, None))

    def test_doctor_returns_final_findings_when_cli_needs_more_than_thirty_seconds(self):
        real_wait_for = asyncio.wait_for
        async def simulated_duration(awaitable, timeout):
            # Model a 35-second CLI without delaying the suite.
            return await real_wait_for(awaitable, timeout=0 if timeout < 35 else 5)
        script = "print('x' * 5000); print('Found 2 issue(s) to address:'); raise SystemExit(1)"
        reply = self.run_doctor_handler(script, simulated_duration)
        self.assertIn("Found 2 issue(s) to address:", reply)
        self.assertLess(len(reply), 4096)

    def test_doctor_reaps_the_cli_after_timeout_or_cancellation(self):
        for exception in (asyncio.TimeoutError, asyncio.CancelledError):
            with self.subTest(exception=exception), tempfile.TemporaryDirectory() as directory:
                ready = Path(directory) / "pid"

                async def interrupt(awaitable, timeout):
                    awaitable.close()
                    for _ in range(500):
                        if ready.exists() and ready.read_text().isdigit():
                            raise exception()
                        await asyncio.sleep(0.01)
                    self.fail("diagnostic subprocess did not start")

                script = ("from pathlib import Path; import os, time; "
                          "print('Completed configuration checks', flush=True); "
                          f"Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(20)")
                if exception is asyncio.TimeoutError:
                    reply = self.run_doctor_handler(script, interrupt)
                    self.assertIn("timed out", reply)
                    self.assertIn("Completed configuration checks", reply)
                else:
                    with self.assertRaises(asyncio.CancelledError):
                        self.run_doctor_handler(script, interrupt)
                pid = int(ready.read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_doctor_migrates_both_installed_handlers_without_patch_metadata(self):
        path, _, anchor, new = next(entry for entry in apply_hermes_patches._PATCHES
                                    if entry[1] == "# Local Hermes: doctor handler")
        previous = apply_hermes_patches._LEGACY_DOCTOR_HANDLER
        migrate = apply_hermes_patches._migrate_doctor_handler_source
        for legacy in (previous, previous.replace("*_resolve_hermes_bin()", "str(_resolve_hermes_bin())")):
            self.assertEqual(migrate(path, anchor + legacy), (new, True))
        self.assertEqual(migrate(path, new), (new, False))
        modified_handler = anchor + previous.replace("timeout=30", "timeout=31")
        with self.assertRaises(apply_hermes_patches.PatchMigrationError):
            migrate(path, modified_handler)

    def test_telegram_usage_ranking_preserves_pins_and_refreshes_the_menu(self) -> None:
        patches = {
            marker: new
            for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }

        ranking = patches["# Local Hermes: telegram usage ranking"]
        state = patches["# Local Hermes: telegram usage state"]
        refresh = patches["# Local Hermes: telegram usage refresh"]
        record = patches["# Local Hermes: telegram usage record"]

        # Usage ordering applies only to the last-resort tier: upstream's
        # configured-priority and default tiers stay above it, so a pinned
        # command can never be pushed below an unpinned one by usage counts.
        self.assertIn("return (len(tiers),", ranking)
        self.assertIn("-_telegram_command_usage_count(final_name)", ranking)
        self.assertIn("def _telegram_command_usage_count", state)
        self.assertIn("telegram-command-usage.json", state)
        self.assertIn("record_telegram_command_usage", state)
        self.assertIn("refresh_every", state)
        self.assertIn("set_my_commands", refresh)
        self.assertIn("_record_telegram_command_usage(event.text)", record)

    def test_status_topic_model_never_renders_the_override_credentials(self) -> None:
        status = next(
            new
            for _path, marker, _old, new in apply_hermes_patches._PATCHES
            if marker == "# Local Hermes: status reasoning"
        )

        # _session_model_overrides[key] is a provider config mapping holding
        # api_key/base_url. /status must render only the model name from it.
        self.assertIn('session_override.get("model")', status)
        self.assertIn("isinstance(session_override, dict)", status)
        self.assertNotIn(
            'session_model = (getattr(self, "_session_model_overrides"', status
        )

    def test_status_reports_live_subagents_for_the_current_chat(self) -> None:
        status = next(
            new
            for _path, marker, _old, new in apply_hermes_patches._PATCHES
            if marker == "# Local Hermes: status reasoning"
        )

        self.assertIn("list_async_delegations", status)
        self.assertIn('d.get("session_key")', status)
        self.assertIn('d.get("parent_session_id")', status)
        self.assertIn("**Subagents:**", status)

    def test_status_model_display_resolves_split_module_dependencies(self):
        status = next(new for _, marker, _, new in apply_hermes_patches._PATCHES
                      if marker == "# Local Hermes: status reasoning")
        block = status.split("        # Local Hermes: model info (global + topic)\n", 1)[1]
        override = {"model": "session-model", "api_key": "private-key"}
        runner = SimpleNamespace(_session_model_override=mock.Mock(return_value=override))
        config = {"model": {"default": "global-model"}}
        gateway_run = SimpleNamespace(_load_gateway_config=lambda: config,
                                      _resolve_gateway_model=lambda value: value["model"]["default"])
        namespace = {"self": runner, "session_key": "chat-a", "status_agent": None,
                     "_AGENT_PENDING_SENTINEL": object(), "_clean_str": str.strip, "lines": []}
        with mock.patch.dict(sys.modules, {"gateway": mock.Mock(), "gateway.run": gateway_run}):
            exec(textwrap.dedent(block), namespace)
        self.assertEqual(namespace["lines"], ["**Global model:** global-model", "**Topic model:** session-model *(override)*"])
        runner._session_model_override.assert_called_once_with("chat-a")
        self.assertNotIn("private-key", "\n".join(namespace["lines"]))

    def render_activity(self, processes=(), delegations=(), session_key="chat-a", **values):
        """Execute the actual injected block, using the pinned registry's API shape."""
        status = next(new for _, marker, _, new in apply_hermes_patches._PATCHES
                      if marker == "# Local Hermes: status reasoning")
        block = status.split("        # Local Hermes: status subagent activity\n", 1)[1].split(
            "        # Local Hermes: status reasoning\n", 1
        )[0]
        registry = mock.Mock()
        registry.list_sessions.side_effect = lambda *, session_key: [
            p for p in processes if p.get("session_key") == session_key
        ]
        registry.get.side_effect = lambda pid: next(
            (SimpleNamespace(**p) for p in processes if p["session_id"] == pid), None
        )
        ns = dict(lines=["Agent Running: No"], is_running=False, agent=None,
                  _AGENT_PENDING_SENTINEL=object(), session_key=session_key,
                  session_entry=SimpleNamespace(session_id="session-a"),
                  t=lambda key, **kw: f"{key}: {kw}")
        ns.update(values)
        def list_delegations():
            if isinstance(delegations, Exception):
                raise delegations
            return delegations

        modules = {
            "tools": mock.Mock(),
            "tools.process_registry": SimpleNamespace(process_registry=registry),
            "tools.async_delegation": SimpleNamespace(list_async_delegations=list_delegations),
        }
        with mock.patch.dict(sys.modules, modules):
            exec(textwrap.dedent(block), ns)
        return "\n".join(ns["lines"]), registry

    @staticmethod
    def process(pid="proc_123abc", **kwargs):
        return dict(session_id=pid, session_key="chat-a", parent_session_id="session-a",
                    status="running", exited=False, uptime_seconds=463,
                    notify_on_complete=True, pid=123, command="TOKEN=secret",
                    output_preview="private output", **kwargs)

    def test_status_background_work_is_distinct_from_foreground_agent(self):
        output, registry = self.render_activity([self.process()])
        self.assertIn("Agent Running: No", output)
        self.assertIn("**Work:** background active", output)
        self.assertIn("**Subagents:** 0 active", output)
        self.assertIn("**Background processes:** 1 running", output)
        self.assertIn("proc_123abc", output)
        self.assertIn("7m 43s", output)
        self.assertIn("agent notification on exit: enabled", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("private output", output)
        registry.list_sessions.assert_called_once_with(session_key="chat-a")
        registry.read_log.assert_not_called()
        registry.wait.assert_not_called()

    def test_status_excludes_foreign_finished_and_previous_session_processes(self):
        active = self.process()
        foreign = dict(self.process("proc_abcdef"), session_key="chat-b")
        previous = dict(self.process("proc_123def"), parent_session_id="old-session")
        finished = dict(self.process("proc_123aaa"), status="exited", exited=True)
        output, _ = self.render_activity([active, foreign, previous, finished])
        self.assertIn("**Background processes:** 1 running", output)
        for process in (foreign, previous, finished):
            self.assertNotIn(process["session_id"], output)

    def test_status_no_session_key_never_lists_all_processes(self):
        output, registry = self.render_activity([self.process()], session_key="")
        registry.list_sessions.assert_not_called()
        self.assertIn("**Background processes:** unavailable", output)
        self.assertNotIn("proc_123abc", output)

    def test_status_registry_error_reports_unknown_not_idle(self):
        class BrokenProcesses:
            def __iter__(self):
                raise RuntimeError("sensitive details")
        output, _ = self.render_activity(BrokenProcesses())
        self.assertIn("**Background processes:** unavailable", output)
        self.assertIn("**Work:** unknown", output)
        self.assertNotIn("sensitive details", output)

    def test_status_idle_and_disabled_notification(self):
        output, _ = self.render_activity()
        self.assertIn("**Work:** idle", output)
        process = dict(self.process(), notify_on_complete=False)
        output, _ = self.render_activity([process])
        self.assertIn("agent notification on exit: disabled", output)

    def test_status_subagents_are_scoped_and_do_not_claim_foreground_running(self):
        delegations = [
            dict(status="running", session_key="chat-a", parent_session_id="session-a"),
            dict(status="stalling", session_key="chat-b", parent_session_id="session-b"),
            dict(status="completed", session_key="chat-a", parent_session_id="session-a"),
            dict(status="running", session_key="chat-a", parent_session_id="old-session"),
        ]
        output, _ = self.render_activity(delegations=delegations)
        self.assertIn("Agent Running: No", output)
        self.assertIn("**Subagents:** 1 active", output)
        self.assertIn("**Work:** background active", output)

    def test_status_limits_process_details_without_hiding_total(self):
        processes = [self.process(f"proc_{n:012x}") for n in range(12)]
        output, _ = self.render_activity(processes)
        self.assertIn("**Background processes:** 12 running", output)
        self.assertEqual(output.count("agent notification on exit:"), 5)
        self.assertIn("7 more", output)

    def test_status_foreground_work_has_priority(self):
        output, _ = self.render_activity([self.process()], is_running=True)
        self.assertIn("**Work:** agent responding", output)

    def test_status_pending_agent_is_not_idle(self):
        sentinel = object()
        output, _ = self.render_activity(agent=sentinel, _AGENT_PENDING_SENTINEL=sentinel)
        self.assertIn("**Work:** agent starting", output)

    def test_status_subagent_failure_does_not_hide_running_process(self):
        output, _ = self.render_activity([self.process()], delegations=RuntimeError("secret"))
        self.assertIn("**Subagents:** unavailable", output)
        self.assertIn("**Background processes:** 1 running", output)
        self.assertIn("**Work:** background active", output)
        self.assertNotIn("secret", output)

    def test_status_handles_invalid_age_and_untrusted_id_without_leaking(self):
        process = dict(self.process("TOKEN=secret\n**injected**"), uptime_seconds=float("nan"))
        output, _ = self.render_activity([process])
        self.assertIn("• process — age unknown", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("injected", output)

    def test_status_rechecks_process_that_exited_during_listing(self):
        process = dict(self.process(), status="running", exited=True)
        output, _ = self.render_activity([process])
        self.assertIn("**Background processes:** 0 running", output)
        self.assertIn("**Work:** idle", output)

    def test_status_accepts_legacy_chat_owned_process_and_parent_only_delegation(self):
        process = dict(self.process(), parent_session_id="", uptime_seconds=3661)
        delegations = [dict(status="finalizing", parent_session_id="session-a"),
                       dict(status="running", parent_session_id="", session_key="")]
        output, _ = self.render_activity([process], delegations)
        self.assertIn("**Subagents:** 1 active", output)
        self.assertIn("**Background processes:** 1 running", output)
        self.assertIn("1h 1m 1s", output)

    def test_status_includes_portal_provider_and_tool_info(self) -> None:
        patches = {
            marker: new
            for _path, marker, _old, new in apply_hermes_patches._PATCHES
        }
        portal = patches["# Local Hermes: portal info"]
        self.assertIn('"portal",', portal)
        self.assertIn('"info",', portal)
        self.assertIn("Provider and tools", portal)
        self.assertIn("asyncio.wait_for", portal)
        self.assertIn("portal_process.kill()", portal)
        self.assertIn("await portal_process.communicate()", portal)

    def test_portal_migration_preserves_status_handler_tail(self) -> None:
        legacy = '''class StatusMixin:
    async def status(self):
        lines = []
        # Local Hermes: portal info
        try:
            portal_info = "configured"
            if portal_info:
                lines.append("**Provider and tools:**
```
" + portal_info + "
```")
        except Exception:
            lines.append("**Provider and tools:** unavailable")
        lines.append("Connected Platforms: telegram")
        return "\\n".join(lines)

    async def next_handler(self):
        return "ok"
'''
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            target = install_dir / "gateway" / "slash_commands.py"
            target.parent.mkdir(parents=True)
            target.write_text(legacy, encoding="utf-8")
            with mock.patch.object(
                apply_hermes_patches, "HERMES_AGENT_DIR", install_dir
            ):
                self.assertEqual(
                    apply_hermes_patches._migrate_installed_portal_info(), 1
                )

            migrated = target.read_text(encoding="utf-8")
            self.assertIn('lines.append("Connected Platforms: telegram")', migrated)
            self.assertIn("async def next_handler", migrated)
            compile(migrated, str(target), "exec")

    def test_telegram_usage_ranking_migration_adds_missing_marker(self) -> None:
        marker = "# Local Hermes: telegram usage ranking"
        source = """def _prioritize_telegram_menu_commands(\n    commands: list[tuple[str, str]],\n) -> list[tuple[str, str]]:\n    menu_cfg = _telegram_command_menu_config()\n    configured_priority = _dedupe_sanitized_names(menu_cfg[\"priority\"])\n"""

        migrated, changed = apply_hermes_patches._migrate_telegram_usage_ranking_source(
            "hermes_cli/commands.py", source
        )

        self.assertTrue(changed)
        self.assertIn(marker, migrated)
        second_pass, second_changed = apply_hermes_patches._migrate_telegram_usage_ranking_source(
            "hermes_cli/commands.py", migrated
        )
        self.assertFalse(second_changed)
        self.assertEqual(second_pass, migrated)

    def test_missing_required_target_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            with (
                mock.patch.object(
                    apply_hermes_patches,
                    "HERMES_AGENT_DIR",
                    Path(temp_directory),
                ),
                mock.patch.object(
                    apply_hermes_patches,
                    "_PATCHES",
                    [("missing.py", "marker", "old", "new")],
                ),
            ):
                self.assertEqual(apply_hermes_patches.main(), 1)

    def test_missing_install_directory_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            missing = Path(temp_directory) / "missing"
            with mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", missing):
                self.assertEqual(apply_hermes_patches.main(), 1)

    def test_changed_upstream_source_fails_closed_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            target = install_dir / "gateway" / "run.py"
            target.parent.mkdir(parents=True)
            target.write_text("upstream changed\n", encoding="utf-8")
            with (
                mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", install_dir),
                mock.patch.object(
                    apply_hermes_patches,
                    "_PATCHES",
                    [("gateway/run.py", "marker", "old", "new")],
                ),
            ):
                self.assertEqual(apply_hermes_patches.main(), 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "upstream changed\n")

    def test_classify_patch_reports_apply_for_fresh_change(self) -> None:
        action = apply_hermes_patches._classify_patch(
            "old source", "marker", "old source", "new source", None
        )
        self.assertEqual(action, "apply")

    def test_classify_patch_reports_old_missing_when_marker_and_old_absent(self) -> None:
        action = apply_hermes_patches._classify_patch(
            "unrelated", "marker", "old", "new", None
        )
        self.assertEqual(action, "old-missing")

    def test_classify_patch_reports_record_when_marker_present_without_state(self) -> None:
        action = apply_hermes_patches._classify_patch(
            "marker\nnew source", "marker", "old", "new source", None
        )
        self.assertEqual(action, "record")

    def test_classify_patch_reports_skip_when_digest_matches(self) -> None:
        digest = apply_hermes_patches._patch_digest("new source")
        state = {"digest": digest, "source": "new source"}
        action = apply_hermes_patches._classify_patch(
            "marker\nnew source", "marker", "old", "new source", state
        )
        self.assertEqual(action, "skip")

    def test_classify_patch_reports_refresh_when_new_already_present(self) -> None:
        state = {"digest": "stale", "source": "old source"}
        action = apply_hermes_patches._classify_patch(
            "marker\nnew source", "marker", "old", "new source", state
        )
        self.assertEqual(action, "refresh")

    def test_classify_patch_reports_locally_changed(self) -> None:
        state = {"digest": "stale", "source": "old source"}
        action = apply_hermes_patches._classify_patch(
            "marker\nlocally changed", "marker", "old", "new source", state
        )
        self.assertEqual(action, "locally-changed")

    def test_classify_patch_reports_upgrade_when_previous_source_present(self) -> None:
        state = {"digest": "stale", "source": "old source"}
        action = apply_hermes_patches._classify_patch(
            "marker\nold source", "marker", "old", "new source", state
        )
        self.assertEqual(action, "upgrade")

    def _run_main_with_single_patch(
        self,
        install_dir: Path,
        file_content: str,
        state: dict[str, dict[str, str]],
    ) -> tuple[int, Path]:
        target = install_dir / "gateway" / "run.py"
        target.parent.mkdir(parents=True)
        (install_dir / "cron").mkdir()
        target.write_text(file_content, encoding="utf-8")
        with (
            mock.patch.object(apply_hermes_patches, "HERMES_AGENT_DIR", install_dir),
            mock.patch.object(
                apply_hermes_patches,
                "_PATCHES",
                [("gateway/run.py", "marker", "old source", "new source")],
            ),
            mock.patch.object(apply_hermes_patches, "_load_patch_state", return_value=state),
            mock.patch.object(apply_hermes_patches, "_save_patch_state"),
            mock.patch(
                "sys.stdout",
                new_callable=lambda: __import__("io").StringIO(),
            ),
        ):
            result = apply_hermes_patches.main()
        return result, target

    def test_main_skip_branch_when_digest_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            digest = apply_hermes_patches._patch_digest("new source")
            state = {"marker": {"digest": digest, "source": "new source"}}
            result, target = self._run_main_with_single_patch(
                install_dir, "marker\nnew source\n", state
            )
            self.assertEqual(result, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "marker\nnew source\n")

    def test_main_refresh_branch_when_new_already_present(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            state = {"marker": {"digest": "stale", "source": "old source"}}
            result, target = self._run_main_with_single_patch(
                install_dir, "marker\nnew source\n", state
            )
            self.assertEqual(result, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "marker\nnew source\n")

    def test_main_locally_changed_branch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            state = {"marker": {"digest": "stale", "source": "old source"}}
            result, target = self._run_main_with_single_patch(
                install_dir, "marker\nlocally changed\n", state
            )
            self.assertEqual(result, 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "marker\nlocally changed\n")

    def test_main_apply_branch_without_prior_state(self) -> None:
        # Fresh install: marker absent, old code present, no state entry.
        # _classify_patch returns "apply"; main() must not KeyError on
        # patch_state[marker] when that marker is missing from the state dict.
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            result, target = self._run_main_with_single_patch(
                install_dir, "old source\n", {}
            )
            self.assertEqual(result, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "new source\n")

    def test_main_apply_branch_replaces_old_without_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            result, target = self._run_main_with_single_patch(
                install_dir, "prefix old source suffix\n", {}
            )
            self.assertEqual(result, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "prefix new source suffix\n")

    def test_main_upgrade_branch_replaces_previous_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            install_dir = Path(temp_directory)
            state = {"marker": {"digest": "stale", "source": "old source"}}
            result, target = self._run_main_with_single_patch(
                install_dir, "marker\nold source\n", state
            )
            self.assertEqual(result, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "marker\nnew source\n")


if __name__ == "__main__":
    unittest.main()
