#!/usr/bin/env python3
"""Apply small, version-checked local patches to the installed Hermes code.

Each patch is a marker plus an exact old/new source pair. The script is safe
to run on every deploy: it records the installed patch fingerprint and
replaces a previously installed block when its implementation changes. A
missing target or changed upstream source fails the deployment so a required
command cannot silently disappear. Nothing is written unless the old code or
the recorded previous patch matches exactly.

Covered customizations (not yet upstream):
 * full backups exclude the ephemeral gateway.lock, matching the state verifier
 * gateway commands: /gw-restart (canonical, with /restart and /gw_restart
   aliases so the Telegram menu entry resolves), /model_global, /fallback, and /doctor
 * quota fallback skips the exhausted provider; chat list edits survive cooldown
 * compression inherits configured fallback routes; timeouts preserve the chat
   session and failed turns do not expose unfinished reasoning as a result
 * attached cron skills retain read tools under restricted toolsets, without
   granting skill management or overriding global toolset denies
 * unsuccessful file writes request bounded recovery before a text-response stop
 * search budgets warn before exhaustion; guardrail reports distinguish caps from errors
 * /status shows reasoning, models, and session-scoped background activity
 * Telegram final replies show the actual provider/model in a copyable block
 * /model accepts an explicit built-in provider/model pair
 * permanent chat model choices supply one shared route for all agent cron jobs
 * busy-session dispatch handles /gw-restart like /restart
 * Telegram command-menu usage ranking, with explicit user priorities pinned
 * /update is CLI-only: chat/gateway surfaces cannot trigger Hermes's own
   git-rebase-based self-update, which is fragile against this VPS's shallow
   clone and pinned commit. vps-defaults.yml + Ansible remain the sole update
   path.
The existing Edge TTS retry lives in ops/apply-edge-tts-retry.py and is not
touched here.
"""

from __future__ import annotations

import argparse
import os
import hashlib
import json
from pathlib import Path
import re
import sys


HERMES_AGENT_DIR = Path(
    os.environ.get("HERMES_INSTALL_DIR", str(Path.home() / ".hermes" / "hermes-agent"))
)

_PREFIX = "# Local Hermes:"
_CRON_SCHEDULER_PATH = "cron/scheduler.py"
_TELEGRAM_ADAPTER_PATH = "plugins/platforms/telegram/adapter.py"
_CRON_SCHEDULER_DELIVERY_PATH = "cron/scheduler_delivery.py"
_CRONJOB_TOOLS_PATH = "tools/cronjob_tools.py"
# Relative paths patched by multiple migrations/patches below; named once so
# the literal isn't duplicated across the file (SonarCloud: duplicated string).
_HERMES_CLI_COMMANDS_PATH = "hermes_cli/commands.py"
_GATEWAY_SLASH_COMMANDS_PATH = "gateway/slash_commands.py"
_GATEWAY_RUN_PATH = "gateway/run.py"
_GATEWAY_BUSY_PATH = "gateway/run_busy.py"
_GATEWAY_STATUS_PATH = "gateway/slash_commands_status.py"
_GATEWAY_TURN_PERSISTENCE_PATH = "gateway/run_turn_persistence.py"
_MODEL_SWITCH_PATH = "hermes_cli/model_switch.py"
_TURN_RUNNER_PATH = "gateway/run_turn_runner.py"
_AUXILIARY_CLIENT_PATH = "agent/auxiliary_client.py"
_COMMAND_PLATFORMS_PATH = "hermes_cli/commands_platforms.py"
_BACKUP_PATH = "hermes_cli/backup.py"
# Construct the retired spelling without advertising it as a supported slash
# command. It is needed only to migrate files patched by earlier deployments.
_RETIRED_MODEL_GLOBAL = "model" + chr(45) + "global"
_GW_RESTART = "gw" + chr(45) + "restart"
_STATE_FILE = ".local-hermes-patches.json"

_TOOL_GUARDRAILS_PATH = "agent/tool_guardrails.py"
_GATEWAY_SLASH_COMMANDS_MODEL_PATH = "gateway/slash_commands_model.py"
_CHAT_COMPLETION_HELPERS_PATH = "agent/chat_completion_helpers.py"
_CRON_PAGE_PATH = "web/src/pages/CronPage.tsx"
_WEB_TOOLS_EXTRACT_PATH = "tools/web_tools_extract.py"
_WEB_RESULT_CACHE_PATH = "tools/web_result_cache.py"

class PatchMigrationError(RuntimeError):
    """Raised when an installed local patch has an unknown legacy shape."""


def _replace_required(source: str, old: str, new: str, label: str) -> str:
    if old not in source:
        raise PatchMigrationError(f"cannot migrate {label}: expected code is missing")
    return source.replace(old, new, 1)


def _patch_digest(new: str) -> str:
    return hashlib.sha256(new.encode("utf-8")).hexdigest()


def _load_patch_state() -> dict[str, dict[str, str]]:
    state_path = HERMES_AGENT_DIR / _STATE_FILE
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_patch_state(state: dict[str, dict[str, str]]) -> None:
    state_path = HERMES_AGENT_DIR / _STATE_FILE
    state_path.write_text(
        json.dumps(state, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _migrate_model_global_source(relative_path: str, source: str) -> tuple[str, bool]:
    """Migrate earlier local command patches to the underscore-only command."""
    retired = _RETIRED_MODEL_GLOBAL
    retired_marker = f"{_PREFIX} {retired}"
    if retired_marker not in source:
        return source, False

    if relative_path == _HERMES_CLI_COMMANDS_PATH:
        old = f'''    # Local Hermes: {retired} CommandDef
    CommandDef("{retired}", "Set the global default model for all topics/sessions", "Configuration",
               aliases=("model_global",),
               args_hint="[model] [--provider name]",
               busy_policy="reject", busy_handler="{retired}"),
'''
        new = '''    # Local Hermes: model_global CommandDef
    CommandDef("model_global", "Set the global default model for all topics/sessions", "Configuration",
               args_hint="[model] [--provider name]",
               busy_policy="reject", busy_handler="model"),
'''
        migrated = _replace_required(source, old, new, "model_global CommandDef")
    elif relative_path == _GATEWAY_SLASH_COMMANDS_PATH:
        legacy_usage = f'''        if not raw_args:
            return (
                "Usage: /{retired} <model> [--provider <provider>]\\n"
                "Sets the global default model in config.yaml — applies to every "
                "topic/session, not just this one."
            )
'''
        picker_behavior = '''        # No args: open the interactive model picker with --global flag so the
        # chosen model persists to config.yaml for all topics/sessions.
        if not raw_args:
            event.text = "/model --global"
            return await self._handle_model_command(event)
'''
        if legacy_usage in source:
            migrated = source.replace(legacy_usage, picker_behavior, 1)
        elif picker_behavior in source:
            migrated = source
        else:
            raise PatchMigrationError(
                "cannot migrate model_global handler: unknown no-argument behavior"
            )
        migrated = _replace_required(
            migrated,
            f'"""Handle /{retired} —',
            '"""Handle /model_global —',
            "model_global handler docstring",
        )
        migrated = _replace_required(
            migrated,
            f"# Local Hermes: {retired} handler",
            "# Local Hermes: model_global handler",
            "model_global handler marker",
        )
    elif relative_path == _GATEWAY_RUN_PATH:
        old = f'''        if canonical in ("{retired}", "model_global"):
            # Local Hermes: {retired} route
            return await self._handle_model_global_command(event)
'''
        new = '''        if canonical == "model_global":
            # Local Hermes: model_global route
            return await self._handle_model_global_command(event)
'''
        migrated = _replace_required(source, old, new, "model_global route")
    else:
        return source, False

    if retired_marker in migrated:
        raise PatchMigrationError(
            f"cannot migrate {relative_path}: retired local patch marker remains"
        )
    return migrated, True


def _migrate_installed_model_global() -> int:
    planned_writes: list[tuple[Path, str]] = []
    for relative_path in (
        _HERMES_CLI_COMMANDS_PATH,
        _GATEWAY_SLASH_COMMANDS_PATH,
        _GATEWAY_RUN_PATH,
    ):
        target = HERMES_AGENT_DIR / relative_path
        if not target.is_file():
            continue
        source = target.read_text(encoding="utf-8")
        migrated, changed = _migrate_model_global_source(relative_path, source)
        if changed:
            planned_writes.append((target, migrated))

    for target, migrated in planned_writes:
        target.write_text(migrated, encoding="utf-8")
        print(f"[hermes-patch] migrated {target.relative_to(HERMES_AGENT_DIR)}")
    return len(planned_writes)


def _migrate_gw_restart_source(relative_path: str, source: str) -> tuple[str, bool]:
    """Migrate the unmarked /gw-restart blocks produced by an earlier patch."""
    if relative_path == _HERMES_CLI_COMMANDS_PATH:
        legacy = re.compile(
            r'^    CommandDef\("(?P<command>restart|gw-restart)", "Gracefully restart the gateway after draining active runs", "Session",\n'
            r'               gateway_only=True, busy_policy="dispatch", aliases=\((?P<aliases>[^)]*)\)\),\n',
            re.MULTILINE,
        )
        new = '''    # Local Hermes: gw-restart canonical
    CommandDef("gw-restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", aliases=("restart", "gw_restart")),
'''
        match = legacy.search(source)
        if match is None:
            return source, False
        aliases = set(re.findall(r'"([A-Za-z_-]+)"', match.group("aliases")))
        command = match.group("command")
        if command == "restart":
            known_legacy_shape = (
                bool(aliases.intersection({_GW_RESTART, "gw_restart"}))
                and aliases <= {_GW_RESTART, "gw_restart"}
            )
        else:
            known_legacy_shape = "restart" in aliases and aliases <= {"restart", "gw_restart"}
        if not known_legacy_shape:
            return source, False
        return source[:match.start()] + new + source[match.end():], True
    elif relative_path == _GATEWAY_RUN_PATH:
        legacy = re.compile(
            r'^        if canonical in \((?P<aliases>[^)]*)\):\n'
            r'(?:            #[^\n]*\n)*'
            r'            return await self\._handle_restart_command\(event\)\n',
            re.MULTILINE,
        )
        new = '''        if canonical in ("restart", "gw-restart"):
            # Local Hermes: gw-restart route
            return await self._handle_restart_command(event)
'''
    else:
        return source, False

    match = legacy.search(source)
    if match is None:
        return source, False
    aliases = set(re.findall(r'"([A-Za-z_-]+)"', match.group("aliases")))
    if not ({"restart", _GW_RESTART} <= aliases <= {"restart", _GW_RESTART, "gw_restart"}):
        return source, False
    return source[:match.start()] + new + source[match.end():], True


def _migrate_installed_gw_restart() -> int:
    planned_writes: list[tuple[Path, str]] = []
    for relative_path in (_HERMES_CLI_COMMANDS_PATH, _GATEWAY_RUN_PATH):
        target = HERMES_AGENT_DIR / relative_path
        if not target.is_file():
            continue
        migrated, changed = _migrate_gw_restart_source(
            relative_path, target.read_text(encoding="utf-8")
        )
        if changed:
            planned_writes.append((target, migrated))

    for target, migrated in planned_writes:
        target.write_text(migrated, encoding="utf-8")
        print(f"[hermes-patch] migrated {target.relative_to(HERMES_AGENT_DIR)}")
    return len(planned_writes)


# Older installations can have either spelling of the argv call and no patch
# fingerprint. Upgrade only the exact shipped handler in those installations.
_LEGACY_DOCTOR_HANDLER = r'''    async def _handle_doctor_command(self, event: MessageEvent) -> str:
        """Handle /doctor with the read-only Hermes diagnostic command."""
        from gateway.run import _resolve_hermes_bin

        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *_resolve_hermes_bin(),
                "doctor",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output_bytes, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        except asyncio.TimeoutError:
            if process is not None:
                process.kill()
                await process.wait()
            return "Doctor timed out after 30 seconds."
        except OSError as exc:
            return f"Doctor could not start: {exc}"

        output = output_bytes.decode("utf-8", errors="replace").strip()
        if len(output) > 3500:
            output = output[:3500].rstrip() + "\n\n… Output truncated."
        if process.returncode:
            return f"Doctor failed (exit {process.returncode}):\n{output}"
        return output or "Doctor completed without diagnostic output."

    # Local Hermes: doctor handler
'''


def _migrate_doctor_handler_source(relative_path: str, source: str) -> tuple[str, bool]:
    if relative_path != _GATEWAY_SLASH_COMMANDS_PATH:
        return source, False
    marker = _PREFIX + " doctor handler"
    if marker not in source:
        return source, False

    _, _, anchor, replacement = next(entry for entry in _PATCHES if entry[1] == marker)
    handler = replacement.removeprefix(anchor)
    if handler in source:
        return source, False
    for legacy in (_LEGACY_DOCTOR_HANDLER, _LEGACY_DOCTOR_HANDLER.replace(
            "*_resolve_hermes_bin()", "str(_resolve_hermes_bin())")):
        if legacy in source:
            return source.replace(legacy, handler, 1), True
    raise PatchMigrationError("cannot migrate doctor handler: unknown local implementation")


def _migrate_installed_doctor_handler() -> int:
    target = HERMES_AGENT_DIR / "gateway" / "slash_commands.py"
    if not target.is_file():
        return 0
    migrated, changed = _migrate_doctor_handler_source(
        _GATEWAY_SLASH_COMMANDS_PATH, target.read_text(encoding="utf-8")
    )
    if not changed:
        return 0
    target.write_text(migrated, encoding="utf-8")
    print(f"[hermes-patch] migrated {target.relative_to(HERMES_AGENT_DIR)}")
    return 1


def _migrate_telegram_usage_ranking_source(relative_path: str, source: str) -> tuple[str, bool]:
    """Mark the first usage-ranking patch, which predated its idempotency marker."""
    if relative_path != _HERMES_CLI_COMMANDS_PATH:
        return source, False
    marker = _PREFIX + " telegram usage ranking"
    if marker in source:
        return source, False
    anchor = "    configured_priority = _dedupe_sanitized_names(menu_cfg[\"priority\"])\n"
    if anchor not in source:
        return source, False
    return source.replace(anchor, f"    {marker}\n" + anchor, 1), True


def _migrate_installed_telegram_usage_ranking() -> int:
    target = HERMES_AGENT_DIR / "hermes_cli" / "commands.py"
    if not target.is_file():
        return 0
    migrated, changed = _migrate_telegram_usage_ranking_source(
        _HERMES_CLI_COMMANDS_PATH, target.read_text(encoding="utf-8")
    )
    if not changed:
        return 0
    target.write_text(migrated, encoding="utf-8")
    print(f"[hermes-patch] migrated {target.relative_to(HERMES_AGENT_DIR)}")
    return 1


_PATCHES: list[tuple[str, str, str, str]] = [
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor research tool observation",
        '''        _audit = _FireAudit(job, job_id, model)

        result = _run_agent_with_watchdog(''',
        '''        _audit = _FireAudit(job, job_id, model)
        # Local Hermes: competitor research tool observation
        prepare_research = getattr(competitor_guard, "prepare_agent", None)
        if prepare_research is not None:
            prompt = prepare_research(agent, prompt)

        result = _run_agent_with_watchdog(''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor agent guard parameter",
        '''    cancel_event: Optional[_CancelEventLike] = None, execution_id: Optional[str] = None,
) -> tuple[bool, str, str, Optional[str]]:
''',
        '''    cancel_event: Optional[_CancelEventLike] = None, execution_id: Optional[str] = None,
    # Local Hermes: competitor agent guard parameter
    competitor_guard=None,
) -> tuple[bool, str, str, Optional[str]]:
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor repair history parameter",
        '''    worker_state: Optional[dict] = None,
) -> dict:
''',
        '''    worker_state: Optional[dict] = None,
    # Local Hermes: competitor repair history parameter
    conversation_history: Optional[list] = None,
) -> dict:
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor repair history forwarding",
        '''    _cron_future = _cron_pool.submit(
        _cron_context.run, agent.run_conversation, prompt, task_id=task_id)
''',
        '''    # Local Hermes: competitor repair history forwarding
    _history_kwargs = ({"conversation_history": conversation_history}
                       if conversation_history is not None else {})
    _cron_future = _cron_pool.submit(
        _cron_context.run, agent.run_conversation, prompt, task_id=task_id, **_history_kwargs)
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor bounded artifact repair",
        '''        final_response = _final_response_from_result(result, job_id, job_name, AIAgent)
        if (setup.fallback_notice''',
        '''        final_response = _final_response_from_result(result, job_id, job_name, AIAgent)
        # Local Hermes: competitor bounded artifact repair
        if competitor_guard is not None and _cron_failure_marker_error(final_response) is None:
            def _repair_competitor_artifact(repair_prompt):
                nonlocal result
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Cron report repair cancelled")
                if result.get("completed") is False:
                    raise RuntimeError("Cron report repair unavailable: agent budget exhausted")
                history = result.get("messages")
                if not isinstance(history, list) or not history:
                    raise RuntimeError("Cron report repair unavailable: missing research history")
                logger.info("Job '%s': completing cron report (one additional attempt)", job_id)
                result = _run_agent_with_watchdog(
                    agent, repair_prompt, job, job_id, job_name, scope.task_id, cancel_event,
                    worker_state=_worker_state, conversation_history=history)
                repair_response = _final_response_from_result(result, job_id, job_name, AIAgent)
                repair_error = _cron_failure_marker_error(repair_response)
                if repair_error is not None:
                    raise RuntimeError(repair_error)
            remaining = getattr(getattr(agent, "iteration_budget", None), "remaining", None)
            final_response = competitor_guard.finalize_with_repair(
                _repair_competitor_artifact, allow_research=(result.get("completed") is not False
                and (not isinstance(remaining, int) or remaining > 0)))
        if (setup.fallback_notice''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor run preparation",
        '''        _run_kwargs = {
            "defer_agent_teardown": _deferred_agents,
''',
        '''        # Local Hermes: competitor run preparation
        from cron.competitor_digest import begin_run as _begin_competitor_run
        from cron.ai_digest_run import begin_run as _begin_digest_run
        # Both report skills use the same bounded validation/repair/delivery lifecycle.
        competitor_guard = _begin_digest_run(job, _get_hermes_home())
        if competitor_guard is None:
            competitor_guard = _begin_competitor_run(job, _get_hermes_home())
        if competitor_guard is not None:
            extra_prompt = competitor_guard.instructions(extra_prompt)
        _run_kwargs = {
            "defer_agent_teardown": _deferred_agents,
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor guard passed to agent",
        '''        if fence.cancel_event is not None:
            _run_kwargs["cancel_event"] = fence.cancel_event
''',
        '''        # Local Hermes: competitor guard passed to agent
        if competitor_guard is not None:
            _run_kwargs["competitor_guard"] = competitor_guard
        if fence.cancel_event is not None:
            _run_kwargs["cancel_event"] = fence.cancel_event
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor guard lifetime",
        '''    _fire_scope_tokens = None
    _terminal_scope_token = None
    _identity_token = None
    try:
''',
        '''    # Local Hermes: competitor guard lifetime
    competitor_guard = None
    _fire_scope_tokens = None
    _terminal_scope_token = None
    _identity_token = None
    try:
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor artifact before publication",
        '''        try:
            _save_compose_deliver(
                d, fence, final_response, output, adapters=adapters, loop=loop, verbose=verbose,
                execution_token=execution_token)
''',
        '''        try:
            # Local Hermes: competitor artifact before publication
            if competitor_guard is not None and d.success:
                final_response = competitor_guard.finalize()
                output = final_response
                job["_competitor_split_report"] = bool(getattr(competitor_guard, "split_delivery", False))
            _save_compose_deliver(
                d, fence, final_response, output, adapters=adapters, loop=loop, verbose=verbose,
                execution_token=execution_token, competitor_guard=competitor_guard)
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor delivery guard parameter",
        '''    adapters, loop, verbose: bool, execution_token,
) -> None:
''',
        '''    adapters, loop, verbose: bool, execution_token,
    # Local Hermes: competitor delivery guard parameter
    competitor_guard=None,
) -> None:
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor silent checkpoint",
        '''    if not d.should_deliver:
        return
    d.unresolved_origin = _origin_unresolved(job, for_failure=not d.success)
''',
        '''    if not d.should_deliver:
        # Local Hermes: competitor silent checkpoint
        # Only the validated zero-event complete report can checkpoint without delivery.
        if (competitor_guard is not None and d.success and final_response == "[SILENT]"
                and not fence.lost() and not _is_interrupted(job["id"], execution_token)):
            with fence.side_effect_fence() as owns_silence:
                if not owns_silence:
                    raise _FireClaimLostDuringSideEffect
                if not fence.transport_cancelled():
                    competitor_guard.commit()
        return
    d.unresolved_origin = _origin_unresolved(job, for_failure=not d.success)
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " guarded report direct delivery",
        "    if execution_id and not job.get('no_agent'):\n",
        "    # Local Hermes: guarded report direct delivery\n"
        "    if execution_id and not job.get('no_agent') and competitor_guard is None:\n",
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor delivered checkpoint",
        '''                for_failure=not d.success,
            )
    except Exception as de:
''',
        '''                for_failure=not d.success,
            )
            # Local Hermes: competitor delivered checkpoint
            # Queued or suppressed delivery is not confirmation that the report was sent.
            if (competitor_guard is not None and d.success and not d.delivery_error
                    and not job.get("last_delivery_queued")
                    and not job.get("last_delivery_unverified")
                    and not job.get("_notification_all_targets_suppressed")
                    and _resolve_delivery_targets(job, for_failure=False)
                    and not fence.transport_cancelled()
                    and not _is_interrupted(job["id"], execution_token)):
                competitor_guard.commit()
    except Exception as de:
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " competitor guard cleanup",
        '''    finally:
        # Function-level on purpose: must scope delivery, deferred teardown, claim-loss handling and
''',
        '''    finally:
        # Local Hermes: competitor guard cleanup
        # Cleanup errors must not prevent the profile's secret/terminal scope reset.
        if competitor_guard is not None:
            try:
                competitor_guard.close()
            except Exception:
                logger.error("Competitor report state cleanup failed for job %s", job["id"])
        # Function-level on purpose: must scope delivery, deferred teardown, claim-loss handling and
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " exact manual run output receipt",
        '''    if verbose and output_file is not None:
        logger.info("Output saved to: %s", output_file)
''',
        '''    # Local Hermes: exact manual run output receipt
    job["_run_output_file"] = str(output_file) if output_file is not None else None
    if verbose and output_file is not None:
        logger.info("Output saved to: %s", output_file)
''',
    ),
    (
        'cron/scheduler_bookkeeping.py',
        _PREFIX + " execution delivery verification",
        '''    if delivery_outcome in ("delivered", "not_configured") and not d.success:
''',
        '''    # Local Hermes: execution delivery verification
    if delivery_outcome == "delivered" and job.get("last_delivery_unverified"):
        delivery_outcome = "unverified"
    if delivery_outcome in ("delivered", "not_configured") and not d.success:
''',
    ),
    (
        _CRONJOB_TOOLS_PATH,
        _PREFIX + " manual run execution receipt",
        '''        return {"claimed": True, "success": bool(processed and ok), "error": run_error}
''',
        '''        # Local Hermes: manual run execution receipt
        return {"claimed": True, "success": bool(processed and ok), "error": run_error,
                "execution_id": execution_id,
                "execution_status": (execution or {}).get("status"),
                "delivery_outcome": (execution or {}).get("delivery_outcome"),
                "output_file": job.get("_run_output_file")}
''',
    ),
    (
        _CRONJOB_TOOLS_PATH,
        _PREFIX + " exact manual run output excerpt",
        '''def _latest_job_output_excerpt(job_id: str, max_chars: int = 2000, *, execution_id=None) -> Optional[str]:
''',
        '''# Local Hermes: exact manual run output excerpt
def _latest_job_output_excerpt(job_id: str, max_chars: int = 2000, *, execution_id=None, output_file=None) -> Optional[str]:
''',
    ),
    (
        _CRONJOB_TOOLS_PATH,
        _PREFIX + " manual run response only",
        '''        out_dir = get_cron_output_dir() / job_id
        files = sorted(out_dir.glob("*.md"))
        if not files:
            return None
        text = files[-1].read_text(encoding="utf-8-sig", errors="replace").strip()
        if not text:
            return None
        # Check after reading: a newer run may already own the latest file.
        if execution_id:
            if (latest_execution(job_id) or {}).get("id") != execution_id:
                return None
        if len(text) > max_chars:
            path = to_agent_visible_cache_path(str(files[-1]), host_spill=True)
''',
        '''        # Local Hermes: manual run response only
        from pathlib import Path

        if not output_file:
            return None  # No file from this execution; never fall back to an older run.
        path = Path(output_file)
        if path.is_symlink() or path.resolve().parent != (get_cron_output_dir() / job_id).resolve():
            return None
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        # The native reader validates character counts, including the final newline.
        if text.startswith("# Cron Job:"):
            from cron.scheduler_prompt import _archive_answer
            text = _archive_answer(text) if "\\n## Response\\n" in text else None
        else:
            text = text.strip()  # Managed digests are already rendered.
        if not text:
            return None
        if execution_id and (latest_execution(job_id) or {}).get("id") != execution_id:
            return None
        if len(text) > max_chars:
            path = to_agent_visible_cache_path(str(path), host_spill=True)
''',
    ),
    (
        _CRONJOB_TOOLS_PATH,
        _PREFIX + " manual run delivery evidence",
        '''        f"Delivery target: {deliver}" + _manual_run_delivery_note(deliver, refreshed),
    ]
''',
        '''        # Local Hermes: manual run delivery evidence
        f"Execution: {res.get('execution_id') or 'unavailable'}; "
        f"status={res.get('execution_status') or 'unverified'}",
        f"Delivery target: {deliver}",
    ]
    outcome = res.get("delivery_outcome") or "unverified"
    if not res.get("success") or res.get("execution_status") != "completed":
        lines.append(f"Report not confirmed; failure notification delivery: {outcome}.")
    elif outcome == "delivered":
        lines.append("Delivery: report delivered by this execution.")
    else:
        lines.append(f"Delivery: {outcome}; report delivery is not confirmed. Do not resend automatically.")
''',
    ),
    (
        _CRONJOB_TOOLS_PATH,
        _PREFIX + " manual run successful output only",
        '''    excerpt = None
    if not deliver or deliver == "local":
        excerpt = _latest_job_output_excerpt(job_id)
    elif (execution_id and refreshed.get("last_delivery_reached_none")
          and refreshed.get("last_delivery_reached_none_execution_id") == execution_id):
        excerpt = _latest_job_output_excerpt(job_id, execution_id=execution_id)
''',
        '''    # Local Hermes: manual run successful output only
    excerpt = None
    if (res.get("success") and res.get("execution_status") == "completed"
            and outcome not in ("delivered", "queued", "unverified")):
        if not deliver or deliver == "local":
            excerpt = _latest_job_output_excerpt(job_id, output_file=res.get("output_file"))
        elif (execution_id and res.get("execution_id") == execution_id
              and refreshed.get("last_delivery_reached_none")
              and refreshed.get("last_delivery_reached_none_execution_id") == execution_id):
            excerpt = _latest_job_output_excerpt(job_id, execution_id=execution_id, output_file=res.get("output_file"))
''',
    ),
    (
        _CRON_SCHEDULER_DELIVERY_PATH,
        _PREFIX + " detached delivery verification receipt",
        '''        job["last_delivery_queued"] = refreshed.get("last_delivery_queued")
        return error
''',
        '''        job["last_delivery_queued"] = refreshed.get("last_delivery_queued")
        # Local Hermes: detached delivery verification receipt
        job["last_delivery_unverified"] = refreshed.get("last_delivery_unverified")
        return error
''',
    ),
    # NOTE: every ``new`` block MUST include its marker as a comment line so
    # the idempotency check (marker already present -> skip) works on re-run.
    (
        _BACKUP_PATH,
        _PREFIX + " exclude ephemeral gateway lock from backups",
        '_EXCLUDED_NAMES = {".backup.lock", "gateway.pid", "cron.pid"}\n',
        '# Local Hermes: exclude ephemeral gateway lock from backups\n'
        '_EXCLUDED_NAMES = {".backup.lock", "gateway.pid", "cron.pid", "gateway.lock"}\n',
    ),
    (
        _TOOL_GUARDRAILS_PATH,
        _PREFIX + " actionable file mutation warning",
        '''            if warnings and not throttled and exact_count >= self.config.exact_failure_warn_after:
                return self._decide("warn", "repeated_exact_failure_warning", tool_name, exact_count, signature)
''',
        '''            if warnings and not throttled and exact_count >= self.config.exact_failure_warn_after:
                # Local Hermes: actionable file mutation warning
                return self._decide(
                    "warn", "repeated_exact_failure_warning", tool_name, exact_count, signature,
                    message=(_tool_failure_recovery_hint(tool_name, same_count)
                             if tool_name in {"write_file", "patch", "web_search"} else None),
                )
''',
    ),
    (
        _TOOL_GUARDRAILS_PATH,
        _PREFIX + " file mutation retry guidance",
        '''    if tool_name == "terminal":
        return common + (
''',
        '''    # Local Hermes: file mutation retry guidance
    if tool_name == "web_search":
        return (
            f"web_search failed {count} time(s). Diagnose the actual tool error before "
            "another search: distinguish invalid arguments, missing credentials, rate limits "
            "and transport errors. Rewording a query cannot repair a backend or credentials. "
            "Respect Retry-After and the remaining budget; use an already configured, "
            "authorized alternative only when it addresses the failure. For known source "
            "URLs use web_extract instead of rediscovering them. Do not bypass a guardrail "
            "through another tool. If coverage remains incomplete, deliver a partial report "
            "with verified sources and gaps; do not claim no news or advance the success cutoff."
        )
    if tool_name in {"write_file", "patch"}:
        return (
            f"{tool_name} failed {count} time(s). Before any retry, read the actual targets "
            "with read_file; for repository edits, inspect the current HEAD and git diff. "
            "Do not repeat the same "
            "failed arguments. If the intended replacement is already present or the reported "
            "finding belongs to an older revision, verify the current state instead of editing "
            "again. Otherwise build a unique, corrected patch from the fresh content. For an "
            "unread-file overwrite refusal, read the file first; never bypass that protection "
            "with a shell overwrite or delete/recreate. Confirm the edit landed and run affected "
            "checks. Continue authorized diagnosis while the configured budget permits; report "
            "a blocker only after verifying it. A failed mutation is not a successful edit."
        )
    if tool_name == "terminal":
        return common + (
''',
    ),
    (
        _TOOL_GUARDRAILS_PATH,
        _PREFIX + " search budget warning before exhaustion",
        '''        return ToolGuardrailDecision(tool_name=tool_name, count=repeat_count, signature=signature)
''',
        '''        # Local Hermes: search budget warning before exhaustion
        cap = self.config.loop_caps.max_web_searches
        searches = self._turn_web_search_count
        if warnings and tool_name == "web_search" and cap and searches >= max(1, cap - max(1, cap // 5)):
            return self._decide(
                "warn", "loop_web_search_budget_warning", tool_name, searches, signature,
                message=(
                    f"Search budget: {searches}/{cap} calls used, {max(0, cap - searches)} remaining "
                    "this turn (successful searches count too). Finish discovery now; use "
                    "web_extract for relevant URLs already found and prepare the report. "
                    "Do not start another batch of searches or delegate to evade this budget. "
                    "If coverage is incomplete, label the report partial, list gaps, and "
                    "do not advance the success cutoff. An extra search after the cap stops the turn."
                ),
            )
        return ToolGuardrailDecision(tool_name=tool_name, count=repeat_count, signature=signature)
''',
    ),
    (
        "run_agent.py",
        _PREFIX + " truthful guardrail halt report",
        '''        # Shown to the user as the reply, so no decision codes; the code stays in result["guardrail"].
        return (
            f"I stopped retrying because I kept running {decision.tool_name or 'the same tool'} "
            f"{decision.count} times without making progress. The last result above shows what "
            "blocked it. Tell me how you'd like to proceed, or send `continue` and I'll try a "
            "different approach."
        )
''',
        '''        # Local Hermes: truthful guardrail halt report
        if decision.code == "loop_web_search_cap":
            return (
                f"Task incomplete: the configured per-turn web_search budget was exhausted "
                f"after {decision.count} calls, including successful searches. The extra "
                "search was blocked; this does not establish a search-provider failure. "
                "Inspect the run history and narrow the search plan before rerunning; "
                "for monitoring jobs, do not treat missing coverage as no news."
            )
        return (
            f"Task incomplete: {decision.message} "
            "Inspect the run history and address the reported limit or tool error before rerunning."
        )
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " cron guardrail halt is not success",
        '''    if result.get("failed") is True or (result.get("completed") is False and not max_iteration_summary):
''',
        '''    # Local Hermes: cron guardrail halt is not success
    if (turn_exit_reason == "guardrail_halt" or result.get("failed") is True
            or (result.get("completed") is False and not max_iteration_summary)):
''',
    ),
    (
        "agent/turn_stop_gates.py",
        _PREFIX + " recover failed file mutations before stopping",
        '''        if verify_on_stop_enabled():
            return build_verify_on_stop_nudge(
''',
        '''        if verify_on_stop_enabled():
            # Local Hermes: recover failed file mutations before stopping
            from agent.verify_hooks import max_verify_nudges

            failed = getattr(agent, "_turn_failed_file_mutations", None) or {}
            if failed and getattr(agent, "_verification_stop_nudges", 0) < max_verify_nudges():
                failed = agent._file_mutations_still_failed(failed)
                if failed:
                    return (
                        "[System: File mutations remain unsuccessful. Before finishing, "
                        "read the actual targets with read_file, inspect the tool errors, "
                        "and retry only a corrected, authorized mutation. Read existing "
                        "files before overwriting them; do not bypass read-before-write "
                        "protection. Confirm the change landed and rerun affected checks. "
                        "If the write is unnecessary or blocked, explain what remains "
                        "unchanged and the concrete blocker; do not claim the edit succeeded.]"
                        "\\n\\n" + agent._format_file_mutation_failure_footer(failed)
                    )
            return build_verify_on_stop_nudge(
''',
    ),
    (
        _MODEL_SWITCH_PATH,
        _PREFIX + " qualified provider/model target",
        '''def parse_model_switch_args(raw: str) -> ModelSwitchRequest:
''',
        '''# Local Hermes: qualified provider/model target
def _local_qualified_model_target(model_input: str, explicit_provider: str) -> tuple[str, str]:
    """Treat a known built-in provider/model pair as an explicit route.

    Unknown vendor prefixes remain model IDs; --provider always wins.
    """
    if explicit_provider or "/" not in model_input:
        return model_input, explicit_provider
    provider, model = model_input.split("/", 1)
    if not provider or not model:
        return model_input, explicit_provider
    from hermes_cli.providers import get_provider, normalize_provider

    if get_provider(provider, allow_network=False) is None:
        return model_input, explicit_provider
    return model, normalize_provider(provider)


def parse_model_switch_args(raw: str) -> ModelSwitchRequest:
''',
    ),
    (
        _MODEL_SWITCH_PATH,
        _PREFIX + " parse qualified provider/model target",
        '''    return ModelSwitchRequest(
        raw=raw, target=parsed.model_input, scope=scope, errors=tuple(errors),
        **{f: getattr(parsed, f)
           for f in ("explicit_provider", "reasoning_effort", "is_global", "is_session", "is_once", "force_refresh")})
''',
        '''    # Local Hermes: parse qualified provider/model target
    target, explicit_provider = _local_qualified_model_target(
        parsed.model_input, parsed.explicit_provider)
    return ModelSwitchRequest(
        raw=raw, target=target, scope=scope, errors=tuple(errors),
        explicit_provider=explicit_provider,
        **{f: getattr(parsed, f)
           for f in ("reasoning_effort", "is_global", "is_session", "is_once", "force_refresh")})
''',
    ),
    (
        _TURN_RUNNER_PATH,
        _PREFIX + " return actual turn provider",
        '''            # Most failed results name no provider; the error card's sign-in / update-key action needs it.
            "provider": getattr(agent, "provider", None) if agent else None,
''',
        '''            # Local Hermes: return actual turn provider
            # Most failed results name no provider; the error card's sign-in / update-key action needs it.
            "provider": getattr(agent, "provider", None) if agent else None,
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH,
        _PREFIX + " copyable Telegram model route",
        '''class GatewayTurnPersistenceMixin:
''',
        '''# Local Hermes: copyable Telegram model route
def _local_telegram_model_route(agent_result):
    """Show the completed turn's route, never a configured or requested guess."""
    provider = str(agent_result.get("provider") or "").strip()
    model = str(agent_result.get("model") or "").strip()
    route = f"{provider}/{model}"
    if not provider or not model or len(route) > 500 or any(c in route for c in "\\r\\n`"):
        return ""
    return f"🤖 **Model:**\\n```\\n{route}\\n```"


class GatewayTurnPersistenceMixin:
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH,
        _PREFIX + " deliver Telegram model route",
        '''        # Auto voice reply (TTS audio before the text) unless streaming TTS already delivered audio.
''',
        '''        # Local Hermes: deliver Telegram model route
        model_route = (
            _local_telegram_model_route(agent_result)
            if source.platform == Platform.TELEGRAM and response and not _intentional_silence else ""
        )
        # Auto voice reply (TTS audio before the text) unless streaming TTS already delivered audio.
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH,
        _PREFIX + " streamed Telegram model route",
        '''            # Return None so the body isn't sent twice; stash the delivered text on the event for the
''',
        '''            # Local Hermes: streamed Telegram model route
            if model_route and adapter:
                try:
                    await adapter.send(source.chat_id, model_route, metadata=self._event_thread_metadata(event, source))
                except Exception as _e:
                    logger.debug("trailing model route send failed: %s", _e)
            # Return None so the body isn't sent twice; stash the delivered text on the event for the
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH,
        _PREFIX + " append Telegram model route",
        '''        return response

    # Chat-side next steps keyed by HTTP status; Hermes commands only''',
        '''        # Local Hermes: append Telegram model route
        return f"{response}\\n\\n{model_route}" if model_route else response

    # Chat-side next steps keyed by HTTP status; Hermes commands only''',
    ),
    (
        _HERMES_CLI_COMMANDS_PATH,
        _PREFIX + " model_global CommandDef",
        '''               busy_policy="reject", busy_handler="model", desktop="hidden"),
''',
        '''               busy_policy="reject", busy_handler="model", desktop="hidden"),
    # Local Hermes: model_global CommandDef
    CommandDef("model_global", "Set the global default model for all topics/sessions", "Configuration",
               args_hint="[model] [--provider name]",
               busy_policy="reject", busy_handler="model"),
''',
    ),
    (
        _HERMES_CLI_COMMANDS_PATH,
        _PREFIX + " gw-restart canonical",
        '''    CommandDef("restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", desktop="messaging"),
''',
        '''    # Local Hermes: gw-restart canonical
    CommandDef("gw-restart", "Gracefully restart the gateway after draining active runs", "Session",
               gateway_only=True, busy_policy="dispatch", desktop="messaging",
               aliases=("restart", "gw_restart")),
''',
    ),
    (
        _GATEWAY_SLASH_COMMANDS_MODEL_PATH,
        _PREFIX + " chat model for all cron jobs",
        '''        reply = await self._model_switch_confirmation(
            result, ctx, one_turn=one_turn, picker=picker, global_error=global_error,
        )
''',
        '''        # Local Hermes: chat model for all cron jobs
        cron_notice = ""
        if not one_turn:
            try:
                from cron.shared_model import persist_chat_model
                if await asyncio.to_thread(persist_chat_model, result):
                    cron_notice = "\\nThis model also applies to all agent cron jobs from their next run."
            except Exception as exc:
                logger.warning("Shared cron model update failed: %s", type(exc).__name__)
                cron_notice = "\\n⚠ Cron model was not updated. Retry the model selection; check gateway logs if it persists."
        reply = await self._model_switch_confirmation(
            result, ctx, one_turn=one_turn, picker=picker, global_error=global_error,
        )
        reply += cron_notice
''',
    ),
    (
        _CRON_SCHEDULER_PATH,
        _PREFIX + " snapshot shared chat model for cron",
        '''        jc = _load_cron_job_config(job, job_id, job_name)
        _cfg = jc.cfg
        model = jc.model
        setup = _resolve_cron_agent_setup(job, job_id, job_name, jc)
''',
        '''        # Local Hermes: snapshot shared chat model for cron
        from cron.shared_model import routed_job
        model_job = routed_job(job)
        jc = _load_cron_job_config(model_job, job_id, job_name)
        _cfg = jc.cfg
        model = jc.model
        setup = _resolve_cron_agent_setup(model_job, job_id, job_name, jc)
''',
    ),
    (
        "hermes_cli/cli_model_switch_mixin.py",
        _PREFIX + " CLI model for all cron jobs",
        '''    if not one_turn:
        HermesCLI._persist_model_switch_to_session(cli, result)
''',
        '''    if not one_turn:
        HermesCLI._persist_model_switch_to_session(cli, result)
        # Local Hermes: CLI model for all cron jobs
        try:
            from cron.shared_model import persist_chat_model
            if persist_chat_model(result):
                _cprint("    This model also applies to all agent cron jobs from their next run.")
        except Exception as exc:
            from cli import logger
            logger.warning("Shared cron model update failed: %s", type(exc).__name__)
            _cprint("    ⚠ Cron model was not updated. Retry the model selection; check logs if it persists.")
''',
    ),
    (
        "tui_gateway/model_switch.py",
        _PREFIX + " TUI model for all cron jobs",
        '''    return {
        "value": result.new_model, "warning": result.warning_message or "",
''',
        '''    # Local Hermes: TUI model for all cron jobs
    cron_notice = ""
    if not one_turn and (pin_session_override or persist_global):
        try:
            from cron.shared_model import persist_chat_model
            if persist_chat_model(result):
                cron_notice = "\\nThis model also applies to all agent cron jobs from their next run."
        except Exception as exc:
            logger.warning("Shared cron model update failed: %s", type(exc).__name__)
            cron_notice = "\\n⚠ Cron model was not updated. Retry the model selection; check logs if it persists."
    return {
        "value": result.new_model, "warning": (result.warning_message or "") + cron_notice,
''',
    ),
    (
        _GATEWAY_SLASH_COMMANDS_MODEL_PATH,
        _PREFIX + " model_global handler",
        '''    async def _handle_model_command(self, event: MessageEvent) -> Optional[str]:
''',
        '''    async def _handle_model_global_command(self, event: MessageEvent) -> Optional[str]:
        """Handle /model_global — switch model persistently for ALL topics/sessions.

        Thin wrapper: rewrites the incoming command text to
        ``/model <args> --global`` and delegates to the standard /model
        pipeline so parsing, provider resolution, and config persistence
        stay in one place (hermes_cli.model_switch.switch_model).
        """
        raw_args = event.get_command_args().strip()
        # No args: open the interactive model picker with --global flag so the
        # chosen model persists to config.yaml for all topics/sessions.
        if not raw_args:
            event.text = "/model --global"
            return await self._handle_model_command(event)
        # Keep the leading "/" on the rewritten text: get_command_args()
        # only splits arguments when is_command() sees a leading "/", so a
        # bare "model ..." text makes _handle_model_command read the whole
        # string (command word included) as the model name and fail with
        # "Model names cannot contain spaces."
        if "--global" in raw_args:
            event.text = f"/model {raw_args}"
        else:
            event.text = f"/model {raw_args} --global"
        return await self._handle_model_command(event)

    async def _handle_model_command(self, event: MessageEvent) -> Optional[str]:
        # Local Hermes: model_global handler
''',
    ),
    (
        _GATEWAY_BUSY_PATH,
        _PREFIX + " model_global route",
        '''        "approvals", "model", "personality", "suggestions", "save", "retry",
''',
        '''        "approvals", "model", "personality", "suggestions", "save", "retry",
        # Local Hermes: model_global route
        "model_global",
''',
    ),
    (
        # v0.21.4 derives the shared idle/busy handler map from command names.
        # The custom canonical name needs both a name entry and a method alias.
        _GATEWAY_BUSY_PATH,
        _PREFIX + " gw-restart route",
        '''    _COMMAND_HANDLER_ALIASES = {"bg": "_handle_background_command", "sethome": "_handle_set_home_command",
                                "platforms": "_handle_platform_command"}
    # Ordinary slash handlers shared by idle and busy dispatch.
    _PLAIN_COMMANDS = (
''',
        '''    # Local Hermes: gw-restart route
    _COMMAND_HANDLER_ALIASES = {
        "bg": "_handle_background_command", "sethome": "_handle_set_home_command",
        "platforms": "_handle_platform_command",
        "gw-restart": "_handle_restart_command",
    }
    # Ordinary slash handlers shared by idle and busy dispatch.
    _PLAIN_COMMANDS = (
        "gw-restart",
''',
    ),
    (
        _GATEWAY_STATUS_PATH,
        _PREFIX + " status reasoning",
        '''        lines += [t("gateway.status.tokens", tokens=fields["tokens"]),
                  t("gateway.status.agent_running", state=state)]
''',
        '''        lines += [t("gateway.status.tokens", tokens=fields["tokens"]),
                  t("gateway.status.agent_running", state=state)]
        # Local Hermes: status subagent activity
        status_session_key = str(session_key or "")
        status_session_id = str(session_entry.session_id or "")

        def _status_owned(owner_key, parent_id):
            # A matching chat must not pull in work from before /new. When
            # present, both identifiers must agree; never match empty IDs.
            if owner_key and owner_key != status_session_key:
                return False
            if parent_id and parent_id != status_session_id:
                return False
            return bool(owner_key or parent_id)

        active_delegations = None
        try:
            from tools.async_delegation import list_async_delegations

            active_delegations = [
                d for d in list_async_delegations()
                if d.get("status") in ("running", "stalling", "finalizing") and _status_owned(
                    str(d.get("session_key") or ""), str(d.get("parent_session_id") or "")
                )
            ]
        except Exception:
            pass

        # Local Hermes: status background processes
        # Query metadata only: never read logs/wait (which consume completion
        # delivery), print shell commands, or list across chats on a missing key.
        background_processes = None
        if status_session_key:
            try:
                from tools.process_registry import process_registry

                owned_processes = []
                for row in process_registry.list_sessions(session_key=status_session_key):
                    if row.get("status") != "running":
                        continue
                    process = process_registry.get(row["session_id"])
                    if process is None or process.exited:
                        continue
                    if not _status_owned(process.session_key, process.parent_session_id):
                        continue
                    owned_processes.append(row)
                background_processes = owned_processes
            except Exception:
                pass

        if is_running:
            work_state = "agent responding"
        elif agent is _AGENT_PENDING_SENTINEL:
            work_state = "agent starting"
        elif active_delegations or background_processes:
            work_state = "background active (main agent idle)"
        elif active_delegations is None or background_processes is None:
            work_state = "unknown (activity data unavailable)"
        else:
            work_state = "idle"
        lines.append(f"**Work:** {work_state}")
        subagent_state = "unavailable" if active_delegations is None else f"{len(active_delegations)} active"
        process_state = "unavailable" if background_processes is None else f"{len(background_processes)} running"
        lines.extend([f"**Subagents:** {subagent_state}", f"**Background processes:** {process_state}"])

        def _status_process_line(row):
            import re

            # Only registry-generated IDs, elapsed time and a boolean are
            # user-visible; raw commands/output may contain credentials.
            process_id = str(row.get("session_id") or "")
            if not re.fullmatch(r"proc_[a-fA-F0-9]+", process_id):
                process_id = "process"
            try:
                seconds = max(0, int(row["uptime_seconds"]))
                hours, remainder = divmod(seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                elapsed = f"{hours}h {minutes}m {seconds}s" if hours else f"{minutes}m {seconds}s"
            except (KeyError, TypeError, ValueError, OverflowError):
                elapsed = "age unknown"
            notification = "enabled" if row.get("notify_on_complete") is True else "disabled"
            return f"• {process_id} — {elapsed}; agent notification on exit: {notification}"

        for row in (background_processes or [])[:5]:
            lines.append(_status_process_line(row))
        if background_processes and len(background_processes) > 5:
            lines.append(f"… {len(background_processes) - 5} more running processes")
        # Local Hermes: status reasoning
        reasoning_cfg = getattr(self, "_reasoning_config", None)
        if isinstance(reasoning_cfg, dict) and reasoning_cfg.get("enabled") is False:
            reasoning_effort = "disabled"
        elif isinstance(reasoning_cfg, dict):
            reasoning_effort = str(reasoning_cfg.get("effort") or "default")
        else:
            reasoning_effort = "default (provider)"
        show_reasoning = bool(getattr(self, "_show_reasoning", False))
        lines.extend([
            f"**Reasoning:** {reasoning_effort}",
            f"**Show reasoning:** {'on' if show_reasoning else 'off'}",
        ])
        # Local Hermes: model info (global + topic)
        try:
            from gateway.run import _load_gateway_config, _resolve_gateway_model

            # Global default = config.yaml model.default (single source of truth).
            user_config = _load_gateway_config()
            global_model = _resolve_gateway_model(user_config) if user_config else _resolve_gateway_model()
            # Session override = /model <name> stored for this topic (if any).
            # The stored value is a full provider config mapping (model,
            # provider, api_key, base_url, ...), so read only the model name
            # out of it — rendering the mapping itself leaks the provider API
            # key into /status output. Upstream reads it the same way.
            session_override = self._session_model_override(str(session_key or ""))
            if isinstance(session_override, dict):
                session_model = _clean_str(session_override.get("model") or "")
            else:
                session_model = _clean_str(session_override or "")
            # Topic model = what this topic actually runs with right now:
            # the /model override if set, otherwise the live/cached agent's
            # runtime model, otherwise the global default.
            live_agent_model = ""
            if status_agent is not None and status_agent is not _AGENT_PENDING_SENTINEL:
                live_agent_model = _clean_str(getattr(status_agent, "model", ""))
            topic_model = session_model or live_agent_model or global_model
            lines.append(f"**Global model:** {global_model}")
            lines.append(f"**Topic model:** {topic_model}" + (" *(override)*" if session_model else ""))
        except Exception:
            pass
''',
    ),
    (
        _GATEWAY_STATUS_PATH,
        _PREFIX + " portal info",
        '''            lines.append(f"**Topic model:** {topic_model}" + (" *(override)*" if session_model else ""))
        except Exception:
            pass
''',
        '''            lines.append(f"**Topic model:** {topic_model}" + (" *(override)*" if session_model else ""))
        except Exception:
            pass
        # Local Hermes: portal info
        try:
            from gateway.run import _resolve_hermes_bin

            portal_process = await asyncio.create_subprocess_exec(
                *_resolve_hermes_bin(),
                "portal",
                "info",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                portal_bytes, _ = await asyncio.wait_for(
                    portal_process.communicate(), timeout=10
                )
            except asyncio.TimeoutError:
                try:
                    portal_process.kill()
                except ProcessLookupError:
                    pass
                await portal_process.communicate()
                raise
            portal_info = portal_bytes.decode("utf-8", errors="replace").strip()
            if portal_info:
                lines.append("**Provider and tools:**\\n```\\n" + portal_info[:3500] + "\\n```")
        except Exception:
            lines.append("**Provider and tools:** unavailable")
''',
    ),
    (
        _HERMES_CLI_COMMANDS_PATH,
        _PREFIX + " doctor CommandDef",
        '''    CommandDef("status", "Show session, model, token, and context info", "Session",
               busy_policy="dispatch"),
''',
        '''    CommandDef("status", "Show session, model, token, and context info", "Session",
               busy_policy="dispatch"),
    # Local Hermes: doctor CommandDef
    CommandDef("doctor", "Run read-only Hermes diagnostics", "Info",
               gateway_only=True, busy_policy="dispatch"),
''',
    ),
    (
        _GATEWAY_SLASH_COMMANDS_PATH,
        _PREFIX + " doctor handler",
        '''    async def _handle_version_command(self, event: MessageEvent) -> str:
        """Handle /version — show the running Hermes Agent version."""
        return _execute("version").text

''',
        r'''    async def _handle_version_command(self, event: MessageEvent) -> str:
        """Handle /version — show the running Hermes Agent version."""
        return _execute("version").text

    async def _handle_doctor_command(self, event: MessageEvent) -> str:
        """Handle /doctor with the read-only Hermes diagnostic command."""
        from signal import SIGKILL
        from tempfile import TemporaryFile
        from gateway.run import _resolve_hermes_bin

        if not (command := _resolve_hermes_bin()):
            return "Doctor could not start: Hermes executable unavailable."

        timeout = 120
        status = ""
        with TemporaryFile() as report:
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    "doctor",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=report,
                    stderr=asyncio.subprocess.STDOUT,
                    env=dict(os.environ, PYTHONUNBUFFERED="1"),
                    start_new_session=True,
                )
            except OSError as exc:
                return f"Doctor could not start: {exc}"

            try:
                await asyncio.wait_for(process.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                status = f"Doctor timed out after {timeout} seconds. Partial report:\n"
            finally:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, SIGKILL)
                    except ProcessLookupError:
                        pass  # The process group already exited.
                    await process.wait()

            # The CLI puts its findings at the end, after all diagnostic sections.
            end = report.seek(0, os.SEEK_END)
            report.seek(max(0, end - 14000))
            output = report.read().decode("utf-8", errors="replace").strip()
        if end > 14000 or len(output) > 3500:
            output = "… Earlier output truncated.\n" + output[-3500:]
        if not status and process.returncode:
            status = f"Doctor exited with status {process.returncode}:\n"
        return status + (output or "No diagnostic output.")

    # Local Hermes: doctor handler
''',
    ),
    (
        _GATEWAY_BUSY_PATH,
        _PREFIX + " doctor route",
        '''        "profile", "login", "update", "version", "autoprune",
''',
        '''        "profile", "login", "update", "version", "autoprune",
        # Local Hermes: doctor route
        "doctor",
''',
    ),
    (
        _COMMAND_PLATFORMS_PATH,
        _PREFIX + " telegram usage ranking",
        # Leave every configured/default priority tier intact; rank by usage
        # only after all upstream priority tiers have declined the candidate.
        '''        return (len(tiers), 0, stable_index)
''',
        '''        # Local Hermes: telegram usage ranking
        return (len(tiers), -_telegram_command_usage_count(final_name), stable_index)
''',
    ),
    (
        _COMMAND_PLATFORMS_PATH,
        _PREFIX + " telegram usage config",
        '''        "priority": priority}
''',
        '''        "priority": priority,
        # Local Hermes: telegram usage config
        "usage_ranking": menu_cfg.get("usage_ranking", {}),
    }
''',
    ),
    (
        _COMMAND_PLATFORMS_PATH,
        _PREFIX + " telegram usage state",
        '''def _clamp_command_names(
    entries: Sequence[tuple[str, ...]], reserved: set[str]) -> list[tuple[str, ...]]:
''',
        '''import os


def _telegram_usage_ranking_config() -> tuple[bool, int]:
    """Return whether dynamic Telegram menu ranking is enabled and its cadence."""
    raw_ranking = _telegram_command_menu_config().get("usage_ranking", {})
    if not isinstance(raw_ranking, Mapping):
        return False, 5
    enabled = raw_ranking.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    try:
        refresh_every = int(raw_ranking.get("refresh_every", 5))
    except (TypeError, ValueError):
        refresh_every = 5
    return bool(enabled), max(1, min(100, refresh_every))


def _telegram_usage_state_path() -> str:
    hermes_home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(hermes_home, "telegram-command-usage.json")


def _telegram_usage_state() -> tuple[dict[str, int], int]:
    import json

    try:
        with open(_telegram_usage_state_path(), encoding="utf-8") as state_file:
            raw_state = json.load(state_file)
    except (OSError, ValueError, TypeError):
        return {}, 0
    if not isinstance(raw_state, Mapping):
        return {}, 0
    raw_counts = raw_state.get("counts", {})
    counts: dict[str, int] = {}
    if isinstance(raw_counts, Mapping):
        for raw_name, raw_count in raw_counts.items():
            name = _sanitize_telegram_name(str(raw_name))
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if name and len(name) <= _CMD_NAME_LIMIT and count > 0:
                counts[name] = min(count, 1_000_000_000)
    try:
        pending_refresh = int(raw_state.get("pending_refresh", 0))
    except (TypeError, ValueError):
        pending_refresh = 0
    return counts, max(0, pending_refresh)


def _write_telegram_usage_state(counts: Mapping[str, int], pending_refresh: int) -> None:
    import json

    state_path = _telegram_usage_state_path()
    os.makedirs(os.path.dirname(state_path), mode=0o700, exist_ok=True)
    temporary_path = state_path + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as state_file:
        json.dump(
            {"counts": dict(counts), "pending_refresh": pending_refresh},
            state_file,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        state_file.write("\\n")
    os.chmod(temporary_path, 0o600)
    os.replace(temporary_path, state_path)


_telegram_usage_cache: tuple[float, dict[str, int]] | None = None


def _telegram_command_usage_counts() -> dict[str, int]:
    """Return persisted usage counts, re-reading only after the state changes."""
    global _telegram_usage_cache
    enabled, _refresh_every = _telegram_usage_ranking_config()
    if not enabled:
        return {}
    try:
        modified_at = os.path.getmtime(_telegram_usage_state_path())
    except OSError:
        return {}
    if _telegram_usage_cache is None or _telegram_usage_cache[0] != modified_at:
        _telegram_usage_cache = (modified_at, _telegram_usage_state()[0])
    return _telegram_usage_cache[1]


def _telegram_command_usage_count(name: str) -> int:
    """Usage count for one command name, used as a menu sort key."""
    return _telegram_command_usage_counts().get(name, 0)


def record_telegram_command_usage(raw_command: str) -> bool:
    """Persist one command invocation and report when Telegram menu should refresh."""
    enabled, refresh_every = _telegram_usage_ranking_config()
    name = _sanitize_telegram_name(raw_command)
    if not enabled or not name or len(name) > _CMD_NAME_LIMIT:
        return False
    counts, pending_refresh = _telegram_usage_state()
    counts[name] = min(counts.get(name, 0) + 1, 1_000_000_000)
    pending_refresh += 1
    should_refresh = pending_refresh >= refresh_every
    try:
        _write_telegram_usage_state(counts, 0 if should_refresh else pending_refresh)
    except OSError:
        logger.debug("Could not persist Telegram command usage state", exc_info=True)
        return False
    return should_refresh


def _clamp_command_names(
    entries: Sequence[tuple[str, ...]], reserved: set[str]) -> list[tuple[str, ...]]:
    # Local Hermes: telegram usage state
''',
    ),
    (
        _TELEGRAM_ADAPTER_PATH,
        _PREFIX + " telegram usage refresh",
        '''    _effective_update_message = staticmethod(effective_update_message)
''',
        '''    def _record_telegram_command_usage(self, text: str) -> None:
        """Persist authorized slash-command usage and coalesce menu refreshes."""
        command = text.lstrip().split(None, 1)[0].lstrip("/").split("@", 1)[0]
        try:
            from hermes_cli.commands_platforms import record_telegram_command_usage

            should_refresh = record_telegram_command_usage(command)
        except Exception:
            logger.debug("[%s] Could not record Telegram command usage", self.name, exc_info=True)
            return
        if not should_refresh:
            return
        task = getattr(self, "_command_menu_usage_refresh_task", None)
        if task and not task.done():
            return
        self._command_menu_usage_refresh_task = asyncio.ensure_future(
            self._refresh_telegram_command_menu_by_usage()
        )

    async def _refresh_telegram_command_menu_by_usage(self) -> None:
        """Best-effort refresh for the shared and known forum Telegram menus."""
        try:
            from telegram import (
                BotCommand,
                BotCommandScopeAllGroupChats,
                BotCommandScopeAllPrivateChats,
                BotCommandScopeChat,
                BotCommandScopeDefault,
            )
            from hermes_cli.commands_platforms import telegram_menu_commands, telegram_menu_max_commands

            if not self._bot:
                return
            menu_commands, _ = telegram_menu_commands(
                max_commands=telegram_menu_max_commands()
            )
            bot_commands = [BotCommand(name, desc) for name, desc in menu_commands]
            for scope_cls in (
                BotCommandScopeDefault,
                BotCommandScopeAllPrivateChats,
                BotCommandScopeAllGroupChats,
            ):
                await self._bot.set_my_commands(bot_commands, scope=scope_cls())
            for chat_id in tuple(getattr(self, "_forum_command_registered", set())):
                await self._bot.set_my_commands(
                    bot_commands,
                    scope=BotCommandScopeChat(chat_id=chat_id),
                )
            logger.info("[%s] Refreshed Telegram command menu from usage ranking", self.name)
        except Exception:
            logger.warning("[%s] Telegram usage menu refresh failed", self.name, exc_info=True)
        finally:
            if getattr(self, "_command_menu_usage_refresh_task", None) is asyncio.current_task():
                self._command_menu_usage_refresh_task = None

    # Local Hermes: telegram usage refresh
    _effective_update_message = staticmethod(effective_update_message)
''',
    ),
    (
        _TELEGRAM_ADAPTER_PATH,
        _PREFIX + " telegram usage record",
        '''        event = await self._build_triggered_event(msg, update, MessageType.COMMAND)
''',
        '''        event = await self._build_triggered_event(msg, update, MessageType.COMMAND)
        self._record_telegram_command_usage(event.text)
        # Local Hermes: telegram usage record
''',
    ),
    (
        _HERMES_CLI_COMMANDS_PATH,
        _PREFIX + " update cli_only",
        '''    CommandDef("update", "Update Hermes Agent to the latest version", "Info",
               busy_policy="dispatch", desktop="terminal"),
''',
        '''    # Local Hermes: update cli_only
    CommandDef("update", "Update Hermes Agent to the latest version", "Info",
               busy_policy="dispatch", desktop="terminal", cli_only=True),
''',
    ),
]

# Attached skills may read references through skill_view even though their main
# document is preloaded. Expose only the readers, not skill_manage. Native
# disabled_toolsets subtraction still applies after this selection.
_PATCHES.extend([
    (
        "agent/error_classifier.py", _PREFIX + " terminal endpoint not found",
        '    return _V_MODEL_NOT_FOUND if _model_id_missing_known_prefix(c.model_slug, c.provider_slug) else _V_UNKNOWN\n',
        '''    # Local Hermes: terminal endpoint not found
    # Billing/policy/model-specific 404 rules above still win. An unmatched 404
    # is not repaired by replaying the same endpoint; retain the honest reason.
    if _model_id_missing_known_prefix(c.model_slug, c.provider_slug):
        return _V_MODEL_NOT_FOUND
    return _v(_R.unknown, retryable=False, should_fallback=True)
''',
    ),
    (
        "hermes_cli/plugins.py", _PREFIX + " model fallback observer",
        '    "on_skill_lifecycle", "subagent_start", "subagent_stop",\n',
        '''    # Local Hermes: model fallback observer
    "on_model_fallback",
    "on_skill_lifecycle", "subagent_start", "subagent_stop",
''',
    ),
    (
        _CHAT_COMPLETION_HELPERS_PATH, _PREFIX + " confirmed fallback telemetry",
        '''            agent.runtime_capabilities = resolve_native_compaction_capabilities(
                model=agent.model, base_url=agent.base_url, provider=fb_provider, is_codex_backend=fb_provider == "openai-codex")
            return True
''',
        '''            agent.runtime_capabilities = resolve_native_compaction_capabilities(
                model=agent.model, base_url=agent.base_url, provider=fb_provider, is_codex_backend=fb_provider == "openai-codex")
            # Local Hermes: confirmed fallback telemetry
            try:
                from hermes_cli.lifecycle import has_hook, invoke_hook
                if has_hook("on_model_fallback"):
                    invoke_hook("on_model_fallback", from_provider=old_provider, from_model=old_model,
                                to_provider=fb_provider, to_model=fb_model,
                                session_id=agent.session_id or "")
            except Exception:
                logger.debug("Fallback observer failed", exc_info=True)
            return True
''',
    ),
    (
        "tools/toolsets.py", _PREFIX + " cron skill readers",
        '    "skills": _ts(\n',
        '''    # Local Hermes: cron skill readers
    "cron-skills": _ts("Read skill instructions for attached cron skills", ["skills_list", "skill_view"]),
    "skills": _ts(
''',
    ),
    (
        _CRON_SCHEDULER_PATH, _PREFIX + " cron skill toolsets",
        'def _resolve_cron_enabled_toolsets(job: dict, cfg: dict) -> list[str]:\n',
        '''# Local Hermes: cron skill toolsets
def _with_cron_skill_tools(job: dict, toolsets: list[str]) -> list[str]:
    result = list(toolsets)
    skills = job.get("skills")
    if skills is None:
        skills = job.get("skill") or []
    if isinstance(skills, str):
        skills = [skills]
    if (result and not job.get("no_agent") and any(str(name).strip() for name in skills)
            and "skills" not in result and "cron-skills" not in result):
        result.append("cron-skills")
    return result


def _resolve_cron_enabled_toolsets(job: dict, cfg: dict) -> list[str]:
''',
    ),
    (
        _CRON_SCHEDULER_PATH, _PREFIX + " cron skill per-job tools",
        '        return _merge_mcp_into_per_job_toolsets(list(per_job), cfg or {})\n',
        '''        # Local Hermes: cron skill per-job tools
        return _with_cron_skill_tools(job, _merge_mcp_into_per_job_toolsets(list(per_job), cfg or {}))
''',
    ),
    (
        _CRON_SCHEDULER_PATH, _PREFIX + " cron skill platform tools",
        '        return sorted(_get_platform_tools(cfg or {}, "cron"))\n',
        '''        # Local Hermes: cron skill platform tools
        return _with_cron_skill_tools(job, sorted(_get_platform_tools(cfg or {}, "cron")))
''',
    ),
])

_PATCHES.extend([
    (
        _TURN_RUNNER_PATH, _PREFIX + " compression exit reason",
        '            "compression_exhausted": result.get("compression_exhausted", False),\n',
        '''            # Local Hermes: compression exit reason
            "turn_exit_reason": result.get("turn_exit_reason"),
            "compression_exhausted": result.get("compression_exhausted", False),
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH, _PREFIX + " preserve session on compression timeout",
        '''        if agent_result.get("compression_deferred"):
''',
        '''        # Local Hermes: preserve session on compression timeout
        # A host/provider timeout does not prove this history cannot be compressed.
        # Keep the session binding and overrides; never replay tools here.
        if agent_result.get("turn_exit_reason") == "context_compression_timeout":
            logger.warning("Compression timed out; preserving the gateway session for manual recovery.")
            response = (
                "⚠️ Сжатие контекста не завершилось за отведённое время. "
                "Сессия сохранена, текущий запуск остановлен. "
                "Повторите /compress; если ошибка повторяется, проверьте auxiliary.compression "
                "и доступность резервных моделей. После успешного сжатия попросите продолжить задачу "
                "с проверки уже выполненных действий."
            )
            return response, session_entry
        if agent_result.get("compression_deferred"):
''',
    ),
    (
        _GATEWAY_TURN_PERSISTENCE_PATH, _PREFIX + " hide reasoning on unsuccessful turns",
        '''        last_reasoning = agent_result.get("last_reasoning")
''',
        '''        # Local Hermes: hide reasoning on unsuccessful turns
        if any(agent_result.get(flag) for flag in (
            "failed", "error", "interrupted", "compression_exhausted", "compression_deferred",
        )):
            return response
        last_reasoning = agent_result.get("last_reasoning")
''',
    ),
    (
        _AUXILIARY_CLIENT_PATH, _PREFIX + " compression uses configured fallback",
        '\n    chain = _get_auxiliary_task_config(task).get("fallback_chain")\n',
        '''
    # Local Hermes: compression uses configured fallback
    task_config = _get_auxiliary_task_config(task)
    if task == "compression" and "fallback_chain" not in task_config:
        # Reuse native credential, cooldown and context-window screening. An
        # explicit task chain (including []) keeps its upstream semantics.
        return _try_main_fallback_chain(
            task, failed_provider, reason=reason, failed_model=failed_model,
            failed_base_url=failed_base_url, failure_scope=failure_scope, skip_lanes=skip_lanes,
        )
    chain = task_config.get("fallback_chain")
''',
    ),
    (
        _AUXILIARY_CLIENT_PATH, _PREFIX + " compression fallback free OpenRouter",
        '        if fb_norm == "auto" or skip(fb_provider, fb_model, fb_base_url):\n',
        '''        # Local Hermes: compression fallback free OpenRouter
        if (fb_norm == "auto" or skip(fb_provider, fb_model, fb_base_url)
                or (task == "compression" and fb_norm == "openrouter" and not fb_model.endswith(":free"))):
''',
    ),
])

_PATCHES.extend([
    (
        "hermes_cli/web_server_cron.py", _PREFIX + " shared cron activity",
        '''    return {
        **job,
        "profile": profile,''',
        '''    # Local Hermes: shared cron activity
    from datetime import datetime, timezone
    from cron.jobs import _claim_is_live, FIRE_CLAIM_TTL_SECONDS
    return {
        **job,
        "is_running": _claim_is_live(job.get("fire_claim"), datetime.now(timezone.utc), FIRE_CLAIM_TTL_SECONDS),
        "profile": profile,''',
    ),
    (
        "web/src/lib/api.ts", _PREFIX + " cron request deadline",
        '''  getCronJobs: (profile = "all") =>
    fetchJSON<CronJob[]>(`/api/cron/jobs?profile=${encodeURIComponent(profile)}`),''',
        '''  // # Local Hermes: cron request deadline
  getCronJobs: (profile = "all", signal?: AbortSignal) =>
    fetchJSON<CronJob[]>(`/api/cron/jobs?profile=${encodeURIComponent(profile)}`, {
      cache: "no-store",
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15_000)]) : AbortSignal.timeout(15_000),
    }),''',
    ),
    (
        "web/src/lib/api.ts", _PREFIX + " cron activity type",
        '''export interface CronJob {
  id: string;''',
        '''export interface CronJob {
  // # Local Hermes: cron activity type
  is_running?: boolean;
  id: string;''',
    ),
    (
        _CRON_PAGE_PATH, _PREFIX + " cron activity badge",
        '''                    {lastResult && lastResult.status !== "ok" && (''',
        '''                    {/* # Local Hermes: cron activity badge */}
                    {job.is_running && <Badge tone="warning">Running</Badge>}
                    {lastResult && lastResult.status !== "ok" && (''',
    ),
    (
        _CRON_PAGE_PATH, _PREFIX + " cron cancellable refresh",
        '''  const loadJobs = useCallback((profile: string) => {''',
        '''  // # Local Hermes: cron cancellable refresh
  const loadJobs = useCallback((profile: string, signal?: AbortSignal) => {''',
    ),
    (
        _CRON_PAGE_PATH, _PREFIX + " cron awaited refresh",
        '''    api
      .getCronJobs(profile)''',
        '''    // # Local Hermes: cron awaited refresh
    return api
      .getCronJobs(profile, signal)''',
    ),
    (
        _CRON_PAGE_PATH, _PREFIX + " cron activity polling",
        '''    jobsActiveRef.current = true;
    selectedProfileRef.current = selectedProfile;
    loadJobs(selectedProfile);

    return () => {
      jobsActiveRef.current = false;
      jobsRequestGenerationRef.current += 1;
    };''',
        '''    // # Local Hermes: cron activity polling
    jobsActiveRef.current = true;
    selectedProfileRef.current = selectedProfile;
    const controller = new AbortController();
    let timer: number | undefined;
    const poll = async () => {
      await loadJobs(selectedProfile, controller.signal);
      if (!controller.signal.aborted) timer = window.setTimeout(() => void poll(), 5_000);
    };
    void poll();

    return () => {
      controller.abort();
      window.clearTimeout(timer);
      jobsActiveRef.current = false;
      jobsRequestGenerationRef.current += 1;
    };''',
    ),
    (
        _CRON_PAGE_PATH, _PREFIX + " cron activity button",
        '''                    disabled={triggeringJobKeys.has(jobKey)}
                    title={t.cron.triggerNow}
                    aria-label={t.cron.triggerNow}
                    onClick={() => handleTrigger(job)}
                  >
                    {triggeringJobKeys.has(jobKey) ? <Spinner /> : <Zap />}''',
        '''                    disabled={/* # Local Hermes: cron activity button */
                      triggeringJobKeys.has(jobKey) || job.is_running !== false || !!jobsLoadError}
                    title={job.is_running ? "Running" : jobsLoadError || job.is_running === undefined ? "Status unavailable" : t.cron.triggerNow}
                    aria-label={t.cron.triggerNow}
                    aria-busy={job.is_running || triggeringJobKeys.has(jobKey)}
                    onClick={() => handleTrigger(job)}
                  >
                    {job.is_running || triggeringJobKeys.has(jobKey) ? <Spinner /> : <Zap />}''',
    ),
])

# Keep web quality checks testable without importing provider SDKs. The source
# lives inside the existing extraction module after the fingerprinted patch.
_WEB_EXTRACT_QUALITY = Path(__file__).with_name("web_extract_quality.py").read_text(encoding="utf-8")
_PATCHES.extend([
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " extraction quality checks",
        '\ndef _web_extract_url(value: Any) -> Optional[str]:\n',
        '\n# Local Hermes: extraction quality checks\n' + _WEB_EXTRACT_QUALITY
        + '\n\ndef _web_extract_url(value: Any) -> Optional[str]:\n',
    ),
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " partial extraction rescue",
        '''    return results, False


async def _final_url_refusal''',
        '''    # Local Hermes: partial extraction rescue
    rescued_any = False
    if results and _rescue_eligible(provider):
        indices = _rate_limited_extract_indices(results, fetch_urls)
        if indices:
            urls = [_requested_extract_url(results[i], fetch_urls) for i in indices]
            rescued = await asyncio.to_thread(
                _rescue_extract, provider.name, urls, [results[i] for i in indices])
            for i, url in zip(indices, urls):
                matches = [r for r in rescued if _requested_extract_url(r, urls) == url]
                if len(matches) == 1 and not matches[0].get("error"):
                    results[i] = matches[0]
                    rescued_any = True
    return _mark_incomplete_extractions(results), rescued_any


async def _final_url_refusal''',
    ),
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " extraction cache quality",
        '''    for fetched in results:
        meta = fetched.get("metadata")''',
        '''    # Local Hermes: extraction cache quality
    for fetched in results:
        meta = fetched.get("metadata")''',
    ),
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " extraction cache dates",
        '''            stored = extract_cache_put(url, _content, fetched.get("title", ""), format=format, provider=provider.name)''',
        '''            # Local Hermes: extraction cache dates
            stored = extract_cache_put(url, _content, fetched.get("title", ""), format=format,
                              provider=provider.name, metadata=_safe_extract_metadata(meta))''',
    ),
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " reject cached consent shells",
        '''        if hit is not None:
            cached_results[position] = hit''',
        '''        # Local Hermes: reject cached consent shells
        if hit is not None and not _consent_dominated_extract(hit):
            cached_results[position] = hit''',
    ),
    (
        _WEB_TOOLS_EXTRACT_PATH, _PREFIX + " check rescued page quality",
        '''    results = await _dispatch_extract(provider, fetch_urls, format)''',
        '''    # Local Hermes: check rescued page quality
    results = _mark_incomplete_extractions(await _dispatch_extract(provider, fetch_urls, format))''',
    ),
    (
        "tools/web_tools_truncate.py", _PREFIX + " safe extraction dates",
        '''    return [
        {
            "url": r.get("url", ""), "title": r.get("title", ""), "content": r.get("content", ""),
            "error": r.get("error"),''',
        '''    # Local Hermes: safe extraction dates
    from tools.web_tools_extract import _safe_extract_metadata
    return [
        {
            "url": r.get("url", ""), "title": r.get("title", ""), "content": r.get("content", ""),
            "error": r.get("error"),
            **({"metadata": dates} if (dates := _safe_extract_metadata(r.get("metadata"))) else {}),''',
    ),
    (
        _WEB_RESULT_CACHE_PATH, _PREFIX + " cached extraction dates",
        '''    return {"url": url, "title": entry.get("title", ""), "content": content, "error": None, "cached": True,
            "final_url": entry.get("final_url") or url}''',
        '''    # Local Hermes: cached extraction dates
    from tools.web_tools_extract import _safe_extract_metadata
    dates = _safe_extract_metadata(entry.get("metadata"))
    return {"url": url, "title": entry.get("title", ""), "content": content, "error": None, "cached": True,
            "final_url": entry.get("final_url") or url,
            **({"metadata": dates} if dates else {})}''',
    ),
    (
        _WEB_RESULT_CACHE_PATH, _PREFIX + " extraction cache metadata argument",
        '''    url: str, content: str, title: str = "", format: Optional[str] = None, provider: str = ""
) -> bool:''',
        '''    # Local Hermes: extraction cache metadata argument
    url: str, content: str, title: str = "", format: Optional[str] = None, provider: str = "", metadata=None
) -> bool:''',
    ),
    (
        _WEB_RESULT_CACHE_PATH, _PREFIX + " stored extraction dates",
        '''            index[_url_digest(url, format, provider)] = {
                "url": url, "file": str(file_path), "title": title or "", "fetched_at": time.time(),
                "content_sha256": _content_sha(content),
            }''',
        '''            # Local Hermes: stored extraction dates
            from tools.web_tools_extract import _safe_extract_metadata
            dates = _safe_extract_metadata(metadata)
            index[_url_digest(url, format, provider)] = {
                "url": url, "file": str(file_path), "title": title or "", "fetched_at": time.time(),
                "content_sha256": _content_sha(content),
                **({"metadata": dates} if dates else {}),
            }''',
    ),
])

# Keep the implementation testable as ordinary Python; install it through the
# same fingerprinted source-patch mechanism, not a sys.path/bootstrap hook.
_FALLBACK_POLICY = Path(__file__).with_name("fallback-policy.py").read_text(encoding="utf-8")
_FALLBACK_POLICY = (
    (Path(__file__).resolve().parents[1] / 'ops/hermes_fallback_exclusions.py').read_text(encoding='utf-8')
    + '\n\n' + _FALLBACK_POLICY.replace(
        'from hermes_fallback_exclusions import fallback_excluded_pairs\n', '')
)
_PATCHES.extend([
    (
        "gateway/run_config_loaders.py", _PREFIX + " fallback live config",
        '''        if getattr(agent, "_fallback_activated", False) and rate_limited_until > hermes_time.deadline_clock():
            return
        old_chain = list(getattr(agent, "_fallback_chain", []) or [])
''',
        '''        # Local Hermes: fallback live config
        # Preserve an unchanged in-flight cooldown; explicit list edits must
        # still affect the next turn, including /fallback off.
        old_chain = list(getattr(agent, "_fallback_chain", []) or [])
        if (new_chain == old_chain and getattr(agent, "_fallback_activated", False)
                and rate_limited_until > hermes_time.deadline_clock()):
            return
        if new_chain != old_chain:
            agent._fallback_index = 0
''',
    ),
    (
        "hermes_cli/fallback_config.py", _PREFIX + " managed fallback policy",
        "    return chain\n",
        "    return filter_fallback_routes(config, chain)\n\n\n# Local Hermes: managed fallback policy\n" + _FALLBACK_POLICY,
    ),
    (
        _HERMES_CLI_COMMANDS_PATH, _PREFIX + " fallback CommandDef",
        '    CommandDef("reasoning", "Manage reasoning effort and display", "Configuration",',
        '''    # Local Hermes: fallback CommandDef
    CommandDef("fallback", "Manage fallback providers and models", "Configuration",
               args_hint="[list|set provider model; ...|add provider model|remove N|off|reset]",
               gateway_only=True, busy_policy="reject"),
    CommandDef("reasoning", "Manage reasoning effort and display", "Configuration",''',
    ),
    (
        _GATEWAY_BUSY_PATH, _PREFIX + " fallback route",
        '    _IDLE_COMMANDS = (\n',
        '    _IDLE_COMMANDS = (\n        # Local Hermes: fallback route\n        "fallback",\n',
    ),
    (
        _GATEWAY_SLASH_COMMANDS_MODEL_PATH, _PREFIX + " fallback handler",
        '    def _save_gateway_config_key(self, key_path: str, value) -> bool:\n',
        '''    # Local Hermes: fallback handler
    async def _handle_fallback_command(self, event: MessageEvent) -> Optional[str]:
        if not self._is_user_authorized_for_source(event.source):
            return "Недостаточно прав для управления fallback."
        from gateway.run import _gateway_config_home
        from hermes_cli.fallback_config import run_fallback_command
        return run_fallback_command(_gateway_config_home() / "config.yaml", event.get_command_args())

    def _save_gateway_config_key(self, key_path: str, value) -> bool:
''',
    ),
    (
        _CHAT_COMPLETION_HELPERS_PATH, _PREFIX + " fallback quota scope",
        '    cooldown_seconds = _arm_rate_limit_cooldown(agent, reason, reset_at=reset_at)\n',
        '''    cooldown_seconds = _arm_rate_limit_cooldown(agent, reason, reset_at=reset_at)
    # Local Hermes: fallback quota scope
    from hermes_cli.fallback_config import begin_fallback_walk, allow_fallback_candidate
    begin_fallback_walk(agent, reason)
''',
    ),
    (
        _CHAT_COMPLETION_HELPERS_PATH, _PREFIX + " fallback quota candidate",
        '        fb_key = _fallback_entry_key(fb)\n',
        '''        # Local Hermes: fallback quota candidate
        if not allow_fallback_candidate(agent, fb):
            logger.info("Fallback candidate skipped: quota provider or non-free OpenRouter route")
            continue
        fb_key = _fallback_entry_key(fb)
''',
    ),
    (
        "agent/turn_response_check.py", _PREFIX + " bounded stream repetition fallback",
        '    if finish_reason == "length":\n        _tv = recover_from_truncation(',
        '''    if finish_reason == "length":
        # Local Hermes: bounded stream repetition fallback
        if (
            getattr(response, "_runaway_repetition", False) is True
            and not agent._interrupt_requested
            and getattr(agent, "_repetition_fallback_turn_id", None) != turn_id
            and agent._fallback_index < len(agent._fallback_chain)
            and agent._try_activate_fallback(reason=FailoverReason.incomplete_response)
        ):
            from agent.conversation_loop import _arm_fallback_restart
            from agent.turn_truncation import collapse_continuation_trail

            agent._repetition_fallback_turn_id = turn_id
            if length_continue_retries:
                # Empty parts discard the interrupted reply while retaining completed tools.
                collapse_continuation_trail(agent, messages, current_turn_user_idx,
                                            finish_reason=finish_reason, parts=[])
            length_continue_retries = truncated_tool_call_retries = 0
            truncated_response_parts = []
            agent._ephemeral_reasoning_off = False
            agent._ephemeral_max_output_tokens = None
            active_system_prompt = _arm_fallback_restart(agent, api_messages, active_system_prompt, _retry)
            retry_count = compression_attempts = 0
            return _verdict("break")
        _tv = recover_from_truncation(''',
    ),
    (
        "agent/turn_recovery.py", _PREFIX + " eager fallback after fallback 429",
        '''        pool_may_recover = (
            False if _is_upstream else _ra()._pool_may_recover_from_rate_limit(agent._credential_pool)
        )
''',
        '''        # Local Hermes: eager fallback after fallback 429
        # Credential rotation has already run before this branch. Do not spend
        # the full retry budget on a rate-limited fallback route.
        pool_may_recover = (
            False if _is_upstream or (
                is_rate_limited and getattr(agent, "_provider_fallback_active", False)
            )
            else _ra()._pool_may_recover_from_rate_limit(agent._credential_pool)
        )
''',
    ),
])

_PATCHES.extend([
    (
        _CRON_SCHEDULER_DELIVERY_PATH, _PREFIX + " digest feedback loader",
        '''    from gateway.config import load_gateway_config

    # user_cfg is loaded either way: the wrap decision and the delivery settings below reuse it.
''',
        '''    # Local Hermes: digest feedback loader
    digest_skills = job.get("skills") or job.get("skill") or []
    if isinstance(digest_skills, str):
        digest_skills = [digest_skills]
    digest_required = not for_failure and not job.get("no_agent") and "ai_digest" in digest_skills
    digest_marker_seen = not for_failure and "ai_digest" in digest_skills and "NEWS_CARDS:" in content
    if digest_required and not digest_marker_seen:
        return "digest cards result missing; summary was not sent"
    digest_feedback = None
    digest_cards_path = None
    if digest_marker_seen:
        import importlib.util
        from pathlib import Path
        skill_dir = os.environ.get("AI_DIGEST_SKILL_DIR", "")
        if skill_dir:
            spec = importlib.util.spec_from_file_location(
                "ai_digest_feedback", Path(skill_dir) / "scripts" / "feedback.py")
            if spec is not None and spec.loader is not None:
                digest_feedback = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(digest_feedback)
                state_dir = Path(os.environ.get("AI_DIGEST_STATE_DIR", "~/.hermes/ops/news")).expanduser()
                content, digest_cards_path = digest_feedback.extract_cards_marker(content, job, state_dir)
        if digest_cards_path is None:
            return "digest cards marker is invalid or unavailable; summary was not sent"

    from gateway.config import load_gateway_config

    # user_cfg is loaded either way: the wrap decision and the delivery settings below reuse it.
''',
    ),
    (
        _CRON_SCHEDULER_DELIVERY_PATH, _PREFIX + " digest card prerequisites",
        '''    delivery_errors = list(skipped)
    reached = 0  # targets that received the text (bot chat / room / local count when error-free)
    suppressed_targets = 0  # local: `job` is snapshotted into durable deferred records mid-loop
''',
        '''    delivery_errors = list(skipped)
    # Local Hermes: digest card prerequisites
    digest_target_ok = (digest_cards_path is not None and sum(
        target["platform"] == "telegram" for target in targets) == 1)
    if digest_cards_path is not None and not digest_target_ok:
        return "digest cards require exactly one Telegram delivery target; summary was not sent"
    reached = 0  # targets that received the text (bot chat / room / local count when error-free)
    suppressed_targets = 0  # local: `job` is snapshotted into durable deferred records mid-loop
''',
    ),
    (
        _CRON_SCHEDULER_DELIVERY_PATH, _PREFIX + " digest card delivery",
        '''        target_errors: list = []
        delivered = t.live_adapter_ready and _deliver_via_live_adapter(
            t, cleaned_delivery_content, media_files, target_errors=target_errors,
            delivery_errors=delivery_errors, unverified_targets=unverified_targets)
        reached += bool(delivered or _deliver_standalone(t, cleaned_delivery_content, media_files, target_errors, delivery_errors))

    # Filter-time drops apply to every target; report them once. A run whose every target was
''',
        '''        target_errors: list = []
        # Local Hermes: digest card delivery
        if (digest_target_ok and digest_feedback is not None
                and target["platform"] == "telegram"):
            try:
                from gateway.platforms._shared import get_scoped_secret
                origin = job.get("origin") or {}
                owner_id = origin.get("user_id") if isinstance(origin, dict) else None
                if not owner_id:
                    raise ValueError("digest origin user missing")
                token = get_scoped_secret("TELEGRAM_BOT_TOKEN")
                digest_feedback.deliver_cards_to_telegram(
                    digest_cards_path, state_dir, target, str(owner_id), token)
            except Exception as exc:
                detail = digest_feedback.delivery_error_detail(exc)
                delivery_errors.append(f"digest cards failed for {t.where}: {detail}")
                continue
        # Publish the rating summary only after all cards have confirmed receipts.
        # Local Hermes: competitor message separation
        # Split only the runtime-rendered report, after the shared redaction gate.
        # A detached worker queues the whole report once, preserving its native idempotency key.
        parts = [cleaned_delivery_content]
        if job.get("_competitor_split_report") and not for_failure:
            news, separator, details = cleaned_delivery_content.partition("\\n\\nCronjob Response: ")
            if separator:
                parts = [news, "Cronjob Response: " + details]
        target_reached = False
        for part in parts:
            if job.get("_competitor_split_report") and not for_failure:
                t.mirror_text = part
            delivered = t.live_adapter_ready and _deliver_via_live_adapter(
                t, part, media_files,
                target_errors=target_errors, delivery_errors=delivery_errors,
                unverified_targets=unverified_targets,
            )
            target_reached |= bool(delivered or _deliver_standalone(
                t, part, media_files, target_errors, delivery_errors))
        reached += target_reached

    # Filter-time drops apply to every target; report them once. A run whose every target was
''',
    ),
    (
        _TELEGRAM_ADAPTER_PATH, _PREFIX + " digest feedback callback",
        '''        cb = self._callback_ctx(query)
        # Model picker / generic choice picker (/reasoning, /fast) need a chat id.
''',
        '''        cb = self._callback_ctx(query)
        # Local Hermes: digest feedback callback
        if data.startswith("nd:"):
            if not await self._callback_authorized(query, cb, "Not allowed to rate this digest."):
                return
            match = re.fullmatch(r"nd:([0-9a-f]{16}):([123])", data)
            if match is None or query.message is None:
                await query.answer(text="Invalid digest rating.")
                return
            try:
                import importlib.util
                from pathlib import Path
                skill_dir = os.environ.get("AI_DIGEST_SKILL_DIR", "")
                spec = importlib.util.spec_from_file_location(
                    "ai_digest_feedback", Path(skill_dir) / "scripts" / "feedback.py")
                if spec is None or spec.loader is None:
                    raise ValueError("digest feedback unavailable")
                feedback = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(feedback)
                state_dir = Path(os.environ.get("AI_DIGEST_STATE_DIR", "~/.hermes/ops/news")).expanduser()
                output_dir = Path(os.environ.get("AI_DIGEST_OUTPUT_DIR", "~/workspace/digests")).expanduser()
                card_id, rating = match.group(1), int(match.group(2))
                chat_id, message_id, user_id = str(query.message.chat_id), query.message.message_id, str(query.from_user.id)

                def save_rating():
                    store = feedback.FeedbackStore(state_dir / "feedback.db")
                    store.rate(card_id, chat_id, message_id, user_id, rating)
                    card = store.card(card_id)
                    report = feedback.complete_if_ready(store, card_id, state_dir, output_dir)
                    return card, report, store

                card, report, store = await asyncio.to_thread(save_rating)
            except PermissionError:
                await query.answer(text="Only the digest owner can rate this item.", show_alert=True)
                return
            except Exception as exc:
                logger.warning("Digest rating failed: %s", type(exc).__name__)
                await query.answer(text=f"Rating unavailable: {type(exc).__name__}", show_alert=True)
                return
            try:
                await query.answer(text=f"Saved: {rating}/3")
            except Exception:
                logger.warning("Digest rating saved but Telegram acknowledgement failed")
            try:
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton(("✓ " if choice == rating else "") + str(choice),
                                         callback_data=f"nd:{card_id}:{choice}")
                    for choice in (1, 2, 3)]])
                await query.edit_message_reply_markup(reply_markup=keyboard)
            except Exception:
                logger.warning("Digest rating saved but button highlight failed")
            if report is not None:
                try:
                    kwargs = {"chat_id": int(chat_id), "caption": "Итоговый AI digest: новости с оценкой 3"}
                    if card["thread_id"]:
                        kwargs["message_thread_id"] = int(card["thread_id"])
                    with report.open("rb") as stream:
                        sent = await _await_with_thread_deadline(
                            self._bot.send_document(document=stream, **kwargs),
                            timeout=60, label="digest-report", dump_on_blocked_loop=False)
                    await asyncio.to_thread(store.mark_completion_sent, card["run_id"],
                                            chat_id, card["thread_id"], user_id, sent.message_id)
                except Exception as exc:
                    logger.error("Digest report delivery failed: %s", _redact_telegram_error_text(exc))
            return
        # Model picker / generic choice picker (/reasoning, /fast) need a chat id.
''',
    ),
])


def _migrate_installed_portal_info() -> int:
    """Repair the first portal-info rollout, which used invalid multiline literals."""
    target = HERMES_AGENT_DIR / _GATEWAY_SLASH_COMMANDS_PATH
    if not target.is_file():
        return 0
    source = target.read_text(encoding="utf-8")
    marker = _PREFIX + " portal info"
    if marker not in source:
        return 0
    portal_patch = next(new for _path, patch_marker, _old, new in _PATCHES
                        if patch_marker == marker)
    replacement = portal_patch[portal_patch.index("        # Local Hermes: portal info"):]
    if replacement in source:
        return 0
    pattern = re.compile(
        r"        # Local Hermes: portal info\n"
        r"        try:\n.*?"
        r"        except Exception:\n"
        r"            lines\.append\(\"\*\*Provider and tools:\*\* unavailable\"\)\n",
        re.DOTALL,
    )
    repaired, count = pattern.subn(lambda _match: replacement, source, count=1)
    if count:
        target.write_text(repaired, encoding="utf-8")
        print(f"[hermes-patch] migrated {target.relative_to(HERMES_AGENT_DIR)} portal info")
    return count


def _classify_patch(
    source: str,
    marker: str,
    old: str,
    new: str,
    previous: dict[str, str] | None,
) -> str:
    """Decide the action for one patch without touching the filesystem.

    Returns one of: "apply", "upgrade", "refresh", "record", "skip",
    "locally-changed", or "old-missing". Keeping this pure (no path argument,
    no I/O) is deliberate: the caller resolves and writes the target from the
    trusted patch registry constants, so no attacker-controlled path ever
    reaches a filesystem sink.
    """
    if marker not in source:
        return "old-missing" if old not in source else "apply"
    if previous is None:
        return "record"
    if previous.get("digest") == _patch_digest(new):
        return "skip"
    if new in source:
        return "refresh"
    previous_source = previous.get("source", "")
    if not previous_source or previous_source not in source:
        return "locally-changed"
    return "upgrade"


_PATCHES.extend([
    (
        _CRON_SCHEDULER_DELIVERY_PATH, _PREFIX + " competitor wrapper separation",
        '''    if wrap_response:
        task_name = job.get("name", job["id"])''',
        '''    # Local Hermes: competitor wrapper separation
    if job.get("_competitor_split_report") and not for_failure:
        wrap_response = False
    if wrap_response:
        task_name = job.get("name", job["id"])''',
    ),
])


_PATCHES.append((
    _CRON_SCHEDULER_PATH, _PREFIX + " shared cron fallback",
    '    return any(isinstance(job.get(k), str) and job[k].strip() for k in ("provider", "model", "base_url"))\n',
    '''    # Local Hermes: shared cron fallback
    # A route selected by the shared chat policy is a default, not an individual pin.
    if job.get("_managed_shared_model") is True:
        return False
    return any(isinstance(job.get(k), str) and job[k].strip() for k in ("provider", "model", "base_url"))
''',
))


_PATCHES.append((
    _CRON_SCHEDULER_PATH, _PREFIX + " guarded report execution",
    '    if job_executes_in_gateway(job) and owner_execution is None:  # gates first: a suppressed tick admits nothing\n',
    '''    # Local Hermes: guarded report execution
    # The guard owns a local artifact lock and bounded repair callback. Keep it
    # with the firing worker through validation, confirmed delivery and commit.
    if job_executes_in_gateway(job) and owner_execution is None and competitor_guard is None:
''',
))


def _apply_one_patch(
    relative_path: str,
    marker: str,
    old: str,
    new: str,
    patch_state: dict[str, dict[str, str]],
    *,
    warn_unmatched: bool = False,
) -> tuple[int, str | None, bool]:
    """Apply one registered patch; return (applied_delta, failure, state_changed).

    ``state_changed`` is True only when ``patch_state`` is actually mutated
    (``record``/``refresh``/``apply``/``upgrade``); ``skip`` intentionally
    returns False because it neither applies nor records anything new.
    ``warn_unmatched`` downgrades a missing anchor to a warning only when the
    caller has confirmed an update from a different installed Hermes commit.
    """
    target = HERMES_AGENT_DIR / relative_path
    if not target.is_file():
        print(f"[hermes-patch] ERROR: {relative_path}: file missing", file=sys.stderr)
        return 0, relative_path, False
    source = target.read_text(encoding="utf-8")
    digest = _patch_digest(new)
    action = _classify_patch(source, marker, old, new, patch_state.get(marker))
    if action == "record":
        patch_state[marker] = {"digest": digest, "source": new}
        print(f"[hermes-patch] {relative_path}: already applied")
        return 0, None, True
    if action == "skip":
        print(f"[hermes-patch] {relative_path}: already applied")
        return 0, None, False
    if action == "refresh":
        patch_state[marker] = {"digest": digest, "source": new}
        print(f"[hermes-patch] {relative_path}: patch metadata refreshed")
        return 0, None, True
    if action == "locally-changed":
        print(
            f"[hermes-patch] ERROR: {relative_path}: existing patch "
            f"{marker!r} changed locally and cannot be upgraded safely",
            file=sys.stderr,
        )
        return 0, relative_path, False
    if action == "old-missing" and warn_unmatched:
        print(
            f"[hermes-patch] WARNING: {relative_path} does not match the pinned "
            "Hermes version; skipping this patch for the installed version "
            "(it is applied after the install).",
            file=sys.stderr,
        )
        return 0, None, False
    if action == "old-missing":
        print(
            f"[hermes-patch] ERROR: {relative_path} does not match the expected "
            "code. Hermes may have changed — re-verify the patch "
            "before relying on /model_global, /gw-restart, or /status reasoning.",
            file=sys.stderr,
        )
        return 0, relative_path, False
    previous_source = patch_state.get(marker, {}).get("source", "")
    replacement = previous_source if action == "upgrade" else old
    target.write_text(source.replace(replacement, new, 1), encoding="utf-8")
    patch_state[marker] = {"digest": digest, "source": new}
    verb = "updated" if action == "upgrade" else "applied"
    print(f"[hermes-patch] {verb} {relative_path}")
    return 1, None, True


def _install_cron_helper(source_name: str, target_name: str) -> bool:
    """Ship the managed stdlib helper through both Ansible and shell deployment."""
    source = Path(__file__).with_name(source_name).read_bytes()
    target = HERMES_AGENT_DIR / 'cron' / target_name
    if target.is_symlink():
        raise PatchMigrationError("cron helper must not be a symlink")
    if target.exists() and target.read_bytes() == source:
        return False
    target.write_bytes(source)
    return True


def _patches_for_run(backup_only: bool):
    return [patch for patch in _PATCHES
            if not backup_only or patch[0] == _BACKUP_PATH]


def _migrate_legacy_patches(backup_only: bool) -> int:
    if backup_only:
        return 0
    migrations = (
        _migrate_installed_model_global,
        _migrate_installed_gw_restart,
        _migrate_installed_doctor_handler,
        _migrate_installed_telegram_usage_ranking,
        _migrate_installed_portal_info,
    )
    return sum(migrate() for migrate in migrations)


def _apply_patch_set(backup_only: bool, allow_unmatched_backup: bool, patch_state):
    applied = 0
    failures: list[str] = []
    state_changed = False
    for relative_path, marker, old, new in _patches_for_run(backup_only):
        delta, failure, changed = _apply_one_patch(
            relative_path, marker, old, new, patch_state,
            warn_unmatched=backup_only and allow_unmatched_backup)
        applied += delta
        state_changed = state_changed or changed
        if failure is not None:
            failures.append(failure)
    return applied, failures, state_changed


def _install_cron_helpers(backup_only: bool, failures: list[str]):
    if backup_only or failures:
        return False, failures
    helper_changed = False
    for source_name, target_name in (("competitor_digest.py", "competitor_digest.py"),
                                     ("cron_shared_model.py", "shared_model.py"),
                                     ("ai_digest_run.py", "ai_digest_run.py")):
        try:
            helper_changed = _install_cron_helper(source_name, target_name) or helper_changed
        except (OSError, PatchMigrationError) as exc:
            print(f"[hermes-patch] ERROR: cannot install cron helper: {exc}", file=sys.stderr)
            failures.append(f"cron/{target_name}")
    return helper_changed, failures


def main(*, backup_only: bool = False, allow_unmatched_backup: bool = False) -> int:
    if not HERMES_AGENT_DIR.is_dir():
        print(
            f"[hermes-patch] ERROR: Hermes install directory is missing: {HERMES_AGENT_DIR}",
            file=sys.stderr,
        )
        return 1
    try:
        # Before the mandatory backup, do not mutate unrelated gateway code.
        migrated = _migrate_legacy_patches(backup_only)
    except PatchMigrationError as exc:
        print(f"[hermes-patch] ERROR: {exc}", file=sys.stderr)
        return 1
    patch_state = _load_patch_state()
    applied, failures, state_changed = _apply_patch_set(backup_only, allow_unmatched_backup, patch_state)
    helper_changed, failures = _install_cron_helpers(backup_only, failures)
    if applied or migrated or helper_changed:
        print("[hermes-patch] changed")
    if state_changed:
        _save_patch_state(patch_state)
    if failures:
        print(
            "[hermes-patch] ERROR: required patches were not applied to: "
            + ", ".join(sorted(set(failures))),
            file=sys.stderr,
        )
        return 1
    print(
        f"[hermes-patch] done: {applied} patch(es) applied, "
        f"{migrated} legacy patch file(s) migrated"
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-only", action="store_true",
                        help="Apply only backup exclusions before the mandatory deployment backup")
    parser.add_argument("--allow-unmatched-backup", action="store_true",
                        help="Allow an older installed archiver before a confirmed source update")
    args = parser.parse_args()
    if args.allow_unmatched_backup and not args.backup_only:
        parser.error("--allow-unmatched-backup requires --backup-only")
    raise SystemExit(main(backup_only=args.backup_only,
                          allow_unmatched_backup=args.allow_unmatched_backup))
