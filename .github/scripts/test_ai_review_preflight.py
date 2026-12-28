from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import yaml

sys.path.insert(0, str(Path(__file__).parent))
import ai_review_preflight
import observable_review


class ManualReviewInstructionsTest(unittest.TestCase):
    def test_manual_instructions_are_wired_from_azure_to_the_reviewer_environment(self):
        root = Path(__file__).resolve().parents[2]
        azure = yaml.safe_load((root / "azure-ci/azure-ai-code-review.yml").read_text())
        parameter = next(p for p in azure["parameters"] if p["name"] == "additionalInstructions")
        self.assertEqual(parameter["type"], "string")
        self.assertEqual(parameter["default"], "none")
        dispatch = next(step for job in azure["jobs"] for step in job["steps"]
                        if "dispatches" in step.get("bash", ""))
        self.assertEqual(dispatch["env"]["ADDITIONAL_REVIEW_INSTRUCTIONS"],
                         "${{ parameters.additionalInstructions }}")
        self.assertNotIn("${{ parameters.additionalInstructions }}", dispatch["bash"])

        manual = yaml.load((root / ".github/workflows/manual-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        entry = manual["on"]["workflow_dispatch"]["inputs"]["additional_instructions"]
        self.assertEqual(entry["type"], "string")
        self.assertEqual(entry["required"], "false")
        self.assertEqual(entry["default"], "")
        action_call = next(step for step in manual["jobs"]["review"]["steps"]
                           if step.get("uses") == "./.github/actions/ai-direct-review")
        self.assertEqual(action_call["with"]["additional_instructions"], "${{ inputs.additional_instructions }}")
        action = yaml.safe_load((root / ".github/actions/ai-direct-review/action.yml").read_text())
        self.assertFalse(action["inputs"]["additional_instructions"]["required"])
        self.assertEqual(action["inputs"]["additional_instructions"]["default"], "")
        review_step = next(step for step in action["runs"]["steps"]
                           if "ai_pr_review.py" in step.get("run", ""))
        self.assertEqual(review_step["env"]["ADDITIONAL_REVIEW_INSTRUCTIONS"],
                         "${{ inputs.additional_instructions }}")
        self.assertNotIn("${{ inputs.additional_instructions }}", review_step["run"])

    def test_azure_dispatch_preserves_instruction_text_without_shell_execution(self):
        root = Path(__file__).resolve().parents[2]
        azure = yaml.safe_load((root / "azure-ci/azure-ai-code-review.yml").read_text())
        dispatch = next(step for job in azure["jobs"] for step in job["steps"]
                        if "dispatches" in step.get("bash", ""))
        capture_curl = """curl() {
          while (( $# )); do
            if [[ "$1" == "--data" ]]; then
              printf '%s' "$2" > "${CAPTURE_PATH}"
              return
            fi
            shift
          done
          return 1
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "dispatch.json"
            marker = Path(directory) / "shell-executed"
            text = f'Проверь "restore" и legacy API.\r\n$(touch {marker})\n`touch {marker}`'
            for instructions, expected in ((text, text), ("", ""), ("none", "")):
                with self.subTest(instructions=instructions):
                    result = subprocess.run(
                        ["bash", "-c", capture_curl + dispatch["bash"]], capture_output=True, text=True,
                        env={**os.environ, "CAPTURE_PATH": str(capture),
                             "GITHUB_ACTIONS_TOKEN": "fixture-token", "GITHUB_REPOSITORY": "owner/repo",
                             "GITHUB_WORKFLOW_FILE": "manual-ai-review.yml", "REQUEST_ID": "ado-42",
                             "TARGET_REF": "feature/review", "BASE_REF": "main", "REVIEW_SCOPE": "branch_diff",
                             "REVIEW_MODEL": "fixture/model", "REVIEW_PROVIDER": "nvidia", "PUBLISH_MODE": "auto",
                             "ADDITIONAL_REVIEW_INSTRUCTIONS": instructions},
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    payload = json.loads(capture.read_text())
                    self.assertEqual(payload["inputs"]["additional_instructions"], expected)
                    self.assertEqual(payload["inputs"]["request_id"], "ado-42")
                    self.assertFalse(marker.exists())
                    self.assertNotIn(text, result.stdout + result.stderr)


class OllamaReviewTest(unittest.TestCase):
    def test_claude_failed_sdk_attempt_switches_routes_without_full_retry(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.load(
            (root / '.github/workflows/pr-ai-review.yml').read_text(), Loader=yaml.BaseLoader,
        )
        steps = workflow['jobs']['claude-code-plugin-review']['steps']
        named_steps = {step['name']: step for step in steps}
        identified_steps = {step['id']: step for step in steps if 'id' in step}

        def allows(step, outcomes, cancelled=False):
            for clause in step['if'].split('&&'):
                clause = clause.strip()
                if clause == 'always()':
                    continue
                if clause == '!cancelled()':
                    if cancelled:
                        return False
                    continue
                match = re.fullmatch(r"steps\.([a-z_]+)\.(outcome|outputs\.[a-z_]+)\s*(==|!=)\s*'([^']+)'", clause)
                self.assertIsNotNone(match, clause)
                step_id, field, operator, expected = match.groups()
                actual = outcomes.get((step_id, field), 'skipped')
                if (actual == expected) != (operator == '=='):
                    return False
            return True

        outcomes = {
            ('claude_models', 'outputs.primary_ready'): 'true',
            ('claude_models', 'outputs.fallback_ready'): 'true',
            ('claude_diff', 'outcome'): 'success',
            ('reviewer_policy', 'outcome'): 'success',
        }
        for route in ('primary', 'fallback'):
            retry = identified_steps['claude_review_' + route + '_retry']
            wait = named_steps['Wait before retrying the ' + route + ' Claude Code model']
            for sdk_outcome, validation_outcome, reason, expected_retry in (
                ('failure', 'skipped', 'execution_unavailable', False),
                ('cancelled', 'skipped', '', False),
                ('skipped', 'skipped', '', False),
                ('success', 'failure', 'diff_not_fully_read', True),
                ('success', 'failure', 'invalid_output_after_complete_diff_read', False),
                ('success', 'failure', 'invalid_execution_log', False),
                ('success', 'success', '', False),
            ):
                with self.subTest(route=route, sdk=sdk_outcome, validation=validation_outcome):
                    outcomes[('claude_review_' + route, 'outcome')] = sdk_outcome
                    outcomes[('extract_claude_review_' + route, 'outcome')] = validation_outcome
                    outcomes[('prepare_claude_' + route + '_finalize', 'outputs.reason')] = reason
                    for step in (wait, retry):
                        self.assertEqual(allows(step, outcomes), expected_retry)
                        self.assertFalse(allows(step, outcomes, cancelled=True))
                    prepare = identified_steps['prepare_claude_' + route + '_finalize']
                    self.assertEqual(allows(prepare, outcomes),
                                     sdk_outcome in ('success', 'failure') and validation_outcome != 'success')
                    self.assertFalse(allows(prepare, outcomes, cancelled=True))
            outcomes[('claude_review_' + route, 'outcome')] = 'success'
            outcomes[('extract_claude_review_' + route, 'outcome')] = 'failure'
            prepared = ('prepare_claude_' + route + '_finalize', 'outputs.ready')
            outcomes[prepared] = 'true'
            outcomes[('prepare_claude_' + route + '_finalize', 'outputs.reason')] = 'invalid_output_after_complete_diff_read'
            for final_outcome in ('success', 'failure', 'cancelled'):
                outcomes[('extract_claude_review_' + route + '_finalize', 'outcome')] = final_outcome
                for step in (wait, retry):
                    self.assertFalse(allows(step, outcomes), 'Never restart the full review after a tool-free repair')
            outcomes[prepared] = 'false'
            outcomes[('extract_claude_review_' + route + '_finalize', 'outcome')] = 'skipped'
            outcomes[('extract_claude_review_' + route, 'outcome')] = 'skipped'

        outcomes[('claude_review_primary', 'outcome')] = 'failure'
        self.assertFalse(allows(identified_steps['claude_review_fallback'], outcomes))
        outcomes[('clear_claude_fallback_execution', 'outcome')] = 'success'
        self.assertTrue(allows(identified_steps['claude_review_fallback'], outcomes))
        self.assertFalse(allows(identified_steps['claude_review_fallback'], outcomes, cancelled=True))
        for setup in ('claude_diff', 'reviewer_policy'):
            outcomes[(setup, 'outcome')] = 'failure'
            self.assertFalse(allows(identified_steps['clear_claude_fallback_execution'], outcomes))
            self.assertFalse(allows(identified_steps['claude_review_fallback'], outcomes))
            outcomes[(setup, 'outcome')] = 'success'
        for route in ('primary', 'fallback'):
            prepared = ('prepare_claude_' + route + '_finalize', 'outputs.ready')
            for ready in ('true', 'false', 'skipped'):
                outcomes[prepared] = ready
                step = identified_steps['claude_review_' + route + '_finalize']
                self.assertEqual(allows(step, outcomes), ready == 'true')
                self.assertFalse(allows(step, outcomes, cancelled=True))
        outcomes[('extract_claude_review_primary_finalize', 'outcome')] = 'success'
        self.assertFalse(allows(identified_steps['claude_review_fallback'], outcomes))
        outcomes[('publish_claude_review', 'outcome')] = 'success'
        self.assertFalse(allows(identified_steps['report_claude_review_unavailable'], outcomes))

    def test_json_preflight_switches_provider_after_two_timeouts(self):
        response = self.response({"choices": [{"message": {"content": '{"status":"ok"}'}}]})
        for failure in (TimeoutError(), ai_review_preflight.StreamFailure("attempt_timeout")):
            with self.subTest(failure=type(failure).__name__):
                def respond(request, **_kwargs):
                    if request.full_url == ai_review_preflight.NOUS_CHAT_COMPLETIONS_URL:
                        raise failure
                    return response

                with (
                    mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=respond) as request,
                    mock.patch.object(ai_review_preflight.time, "sleep") as sleep,
                    mock.patch("sys.stderr", new_callable=io.StringIO),
                ):
                    ready = ai_review_preflight.probe_models(
                        "primary-key", "json", "nous", "fixture/primary:free", "fixture/backup:free",
                        fallback_provider="openrouter", fallback_api_key="backup-key",
                    )

                self.assertEqual(ready, (False, True))
                self.assertEqual(request.call_count, 3)
                self.assertEqual(request.call_args.args[0].full_url, ai_review_preflight.OPENROUTER_CHAT_COMPLETIONS_URL)
                self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 15)
            response = self.response({"choices": [{"message": {"content": '{"status":"ok"}'}}]})

    def test_json_rate_limit_moves_to_other_provider_after_one_window(self):
        errors = [urllib.error.HTTPError(
            ai_review_preflight.OPENROUTER_CHAT_COMPLETIONS_URL, 429, "limited", {},
            io.BytesIO(b'{"error":{"message":"rate limited"}}'),
        ) for _ in range(2)]
        responses = [io.BytesIO(json.dumps({"choices": [{"message": {
            "content": '{"status":"ok"}'}}]}).encode()) for _ in range(2)]
        for response in responses:
            response.headers = {"Content-Type": "application/json"}
        with (
            mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=errors + responses) as request,
            mock.patch.object(ai_review_preflight.time, "sleep") as sleep,
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            ready = ai_review_preflight.probe_models(
                "primary-key", "json", "openrouter", "fixture/primary:free", "fixture/backup",
                fallback_provider="nvidia", fallback_api_key="backup-key",
            )

        self.assertEqual(ready, (False, True))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args.args[0].full_url, ai_review_preflight.NVIDIA_CHAT_COMPLETIONS_URL)
        self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 60)

    def test_direct_review_defaults_match_across_workflows(self):
        root = Path(__file__).resolve().parents[2]
        automatic = yaml.load((root / '.github/workflows/pr-ai-review.yml').read_text(), Loader=yaml.BaseLoader)
        manual = yaml.load((root / '.github/workflows/manual-ai-review.yml').read_text(), Loader=yaml.BaseLoader)
        approved = yaml.load((root / '.github/workflows/owner-approved-ai-review.yml').read_text(), Loader=yaml.BaseLoader)
        defaults = {key: value.rsplit("'", 2)[1] for key, value in automatic['env'].items()
                    if key.startswith(('DIRECT_REVIEW_', 'CLAUDE_REVIEW_')) and "'" in value}
        direct_action = yaml.safe_load((root / '.github/actions/ai-direct-review/action.yml').read_text())
        for field in ('provider', 'model'):
            self.assertEqual(direct_action['inputs'][f'fallback_{field}']['default'],
                             defaults[f'DIRECT_REVIEW_FALLBACK_{field.upper()}'])
        approved_probe = next(step for step in approved['jobs']['review']['steps']
                              if step.get('id') == 'models')
        for setting in ('DIRECT_REVIEW_FALLBACK_MODEL', 'DIRECT_REVIEW_FALLBACK_PROVIDER'):
            self.assertEqual(approved_probe['env'][setting], automatic['env'][setting])
        manual_inputs = manual['on']['workflow_dispatch']['inputs']
        for parameter, setting in (('provider', 'DIRECT_REVIEW_PROVIDER'), ('model', 'DIRECT_REVIEW_MODEL')):
            with self.subTest(parameter=parameter):
                self.assertEqual(approved_probe['env'][setting], automatic['env'][setting])
                self.assertEqual(manual_inputs[parameter]['default'], defaults[setting])

    def test_free_review_routes_and_matching_azure_defaults(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.safe_load((root / '.github/workflows/pr-ai-review.yml').read_text())
        observable = workflow['jobs']['observable-claude-review']['env']
        models = set()
        for env, prefix, primary, fallback in (
            (workflow['env'], 'DIRECT', 'openrouter', 'nous'),
            (workflow['env'], 'CLAUDE', 'sophea', 'openrouter'),
            (observable, 'CLAUDE', 'sophea', 'openrouter'),
        ):
            self.assertEqual(env[f'{prefix}_REVIEW_PROVIDER'].split("'")[1], primary)
            self.assertEqual(env[f'{prefix}_REVIEW_FALLBACK_PROVIDER'].split("'")[1], fallback)
            for field in ('MODEL', 'FALLBACK_MODEL'):
                model = env[f'{prefix}_REVIEW_{field}'].split("'")[1]
                self.assertTrue(model.endswith(':free'), model)
                if env is observable and field == 'MODEL':
                    self.assertEqual(model, workflow['env']['CLAUDE_REVIEW_MODEL'].split("'")[1])
                else:
                    self.assertNotIn(model, models)
                models.add(model)
        azure = yaml.safe_load((root / 'azure-ci/azure-ai-code-review.yml').read_text())
        parameters = {param['name']: param['default'] for param in azure['parameters']}
        for field in ('provider', 'model'):
            self.assertEqual(parameters[field], workflow['env'][f'DIRECT_REVIEW_{field.upper()}'].split("'")[1])

    def test_manual_review_passes_configured_fallback_model_and_provider(self):
        root = Path(__file__).resolve().parents[2]
        manual = yaml.safe_load((root / ".github/workflows/manual-ai-review.yml").read_text())
        automatic = yaml.safe_load((root / ".github/workflows/pr-ai-review.yml").read_text())
        review = next(
            step for step in manual["jobs"]["review"]["steps"]
            if step.get("uses") == "./.github/actions/ai-direct-review"
        )
        for input_name, variable in (
            ("fallback_model", "DIRECT_REVIEW_FALLBACK_MODEL"),
            ("fallback_provider", "DIRECT_REVIEW_FALLBACK_PROVIDER"),
        ):
            with self.subTest(input_name=input_name):
                expression = review["with"].get(input_name, "")
                self.assertTrue(expression.startswith("${{ vars." + variable + " || "))
                self.assertEqual(expression, automatic["env"][variable])

    def test_reviewer_cooldown_validates_decimal_seconds_before_sleep(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.safe_load((root / ".github/workflows/pr-ai-review.yml").read_text())
        cooldown = next(
            step for step in workflow["jobs"]["claude-code-plugin-review"]["steps"]
            if step.get("name") == "Wait for the configured interval between reviewers"
        )
        # Run the workflow's actual validation, replacing only the wait.
        script = 'sleep() { printf "sleep:%s\\n" "$1"; }\n' + cooldown["run"]
        for value, valid in (
            ("0", True), ("00", True), ("000", True), ("01", True),
            ("08", True), ("09", True), ("010", True), ("099", True),
            ("299", True), ("300", True),
            ("301", False), ("999", False), ("0000", False),
            ("", False), ("-1", False), ("1.0", False), ("abc", False),
        ):
            with self.subTest(value=value):
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", script],
                    env={**os.environ, "OLLAMA_REVIEW_COOLDOWN_SECONDS": value},
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.stderr, "")
                if valid:
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(result.stdout, f"sleep:{value}\n")
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("::error::", result.stdout)
                    self.assertNotIn("sleep:", result.stdout)

    def test_claude_runs_the_probed_model_in_every_role_and_attempt(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.safe_load((root / '.github/workflows/pr-ai-review.yml').read_text())
        env = workflow['env']
        # One canonical setting selects both the probed model and the SDK model.
        expression = env['CLAUDE_REVIEW_MODEL'].removeprefix('${{ ').removesuffix(' }}')
        default_model = expression.rsplit("'", 2)[1]
        for variables, expected in (
            ({'CLAUDE_REVIEW_MODEL': 'fixture/primary'}, 'fixture/primary'),
            ({'CLAUDE_REVIEW_MODEL': 'fixture/primary',
              'CLAUDE_CODE_REVIEW_MODEL': 'fixture/override'}, 'fixture/primary'),
            ({'CLAUDE_CODE_REVIEW_MODEL': 'fixture/override'}, default_model),
            ({'CLAUDE_REVIEW_MODEL': ''}, default_model),
        ):
            choices = [variables.get(part[5:], '') if part.startswith('vars.') else part.strip("'")
                       for part in expression.split(' || ')]
            self.assertEqual(next(filter(None, choices)), expected)
        steps = {step.get('id'): step for step in workflow['jobs']['claude-code-plugin-review']['steps']}
        preflight = next(step for step in workflow['jobs']['claude-code-plugin-review']['steps'] if step.get('id') == 'claude_models')
        self.assertEqual(preflight['env']['DIRECT_REVIEW_MODEL'], '${{ env.CLAUDE_REVIEW_MODEL }}')
        for attempt in ('primary', 'primary_retry', 'fallback', 'fallback_retry'):
            route = 'fallback' if attempt.startswith('fallback') else 'primary'
            checked = '${{ steps.claude_models.outputs.' + route + '_model }}'
            step = steps['claude_review_' + attempt]
            with self.subTest(attempt=attempt):
                self.assertIn('--model "' + checked + '"', step['with']['claude_args'])
                for key in ('ANTHROPIC_DEFAULT_FABLE_MODEL', 'ANTHROPIC_DEFAULT_OPUS_MODEL',
                            'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
                            'CLAUDE_CODE_SUBAGENT_MODEL'):
                    self.assertEqual(step['env'][key], checked)

    def test_observable_default_provider_is_independent_of_claude_settings(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.safe_load((root / '.github/workflows/pr-ai-review.yml').read_text())
        env = workflow['jobs']['observable-claude-review']['env']
        for key in ('CLAUDE_REVIEW_PROVIDER', 'CLAUDE_REVIEW_FALLBACK_PROVIDER'):
            self.assertNotIn('vars.CLAUDE_', env[key])
        primary = env['CLAUDE_REVIEW_PROVIDER'].split("'")[1]
        fallback = env['CLAUDE_REVIEW_FALLBACK_PROVIDER'].split("'")[1]
        primary_model = env['CLAUDE_REVIEW_MODEL'].split("'")[1]
        fallback_model = env['CLAUDE_REVIEW_FALLBACK_MODEL'].split("'")[1]
        self.assertNotEqual((primary, primary_model), (fallback, fallback_model))
        self.assertIn(fallback, ai_review_preflight.MESSAGES_BASE_URLS)
        with mock.patch.dict(os.environ, {
            'CLAUDE_REVIEW_PROVIDER': primary, 'CLAUDE_REVIEW_MODEL': primary_model,
            'CLAUDE_REVIEW_FALLBACK_PROVIDER': fallback, 'CLAUDE_REVIEW_FALLBACK_MODEL': fallback_model,
            'SOPHEA_API_KEY': 'primary-key', 'OPENROUTER_API_KEY': 'fallback-key',
        }, clear=True):
            routes = observable_review.routes()
        self.assertEqual([route.get('error') for route in routes], [None, None])
        self.assertEqual([route['key'] for route in routes], ['primary-key', 'fallback-key'])
        self.assertEqual(env['CLAUDE_REVIEW_BASE_URL'], "${{ vars.OBSERVABLE_REVIEW_BASE_URL || '' }}")

    def test_stream_watchdog_timeout_keeps_bounded_preflight_retry(self):
        first = io.BytesIO(b"")
        second = io.BytesIO(b"")
        expected = {"choices": [{"message": {"content": '{"status":"ok"}'}}]}
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[first, second]) as request, \
                mock.patch.object(ai_review_preflight, "read_response", side_effect=[
                    ai_review_preflight.StreamFailure("inactivity_timeout"), expected]), \
                mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
            ai_review_preflight.probe("test-key", "json", attempts_override=2)
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(15)
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)

    def test_json_preflight_uses_review_stream_contract_and_closes_responses(self):
        content = b'data: {"choices":[{"delta":{"content":"{\\"status\\":\\"ok\\"}"}}]}\n\n'
        stop = b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'
        for provider, tail, ready in (
            ("nous", stop + b'data: [DONE]\n\n', True), ("nous", stop, True),
            ("openrouter", stop, False), ("nous", b'data: [DONE]\n\n', False),
            ("nous", b"", False),
        ):
            with self.subTest(provider=provider, tail=tail):
                response = io.BytesIO(content + tail)
                response.headers = {"Content-Type": "text/event-stream"}
                with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=response) as request, \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as log:
                    if ready:
                        ai_review_preflight.probe("PRIVATE", "json", provider, "model")
                    else:
                        with self.assertRaisesRegex(RuntimeError, "stream_incomplete"):
                            ai_review_preflight.probe("PRIVATE", "json", provider, "model")
                self.assertTrue(json.loads(request.call_args.args[0].data)["stream"])
                self.assertEqual(request.call_count, 1)
                self.assertTrue(response.closed)
                self.assertIn("request_end", log.getvalue())
                self.assertNotIn("PRIVATE", log.getvalue())

    def test_direct_failure_report_distinguishes_preflight_from_review_failure(self):
        root = Path(__file__).resolve().parents[2]
        action = yaml.safe_load((root / ".github/actions/ai-direct-review/action.yml").read_text())
        report = next(step for step in action["runs"]["steps"] if step.get("id") == "report_direct_unavailable")
        for outcome in ("failure", "skipped"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / "summary"
                env = {**os.environ, "RUNNER_TEMP": directory, "GITHUB_STEP_SUMMARY": str(summary),
                       "REVIEW_OUTCOME": outcome, "REVIEW_FAILURE": "inactivity_timeout",
                       "SELECTED_PROVIDER": "ollama-cloud", "SELECTED_MODEL": "selected-model",
                       "PRIMARY_PROVIDER": "openrouter", "PRIMARY_MODEL": "primary-model", "PRIMARY_REASON": "http_429",
                       "FALLBACK_PROVIDER": "ollama-cloud", "FALLBACK_MODEL": "fallback-model", "FALLBACK_REASON": "http_401",
                       "GITHUB_RUN_ATTEMPT": "2", "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "123", "PR_NUMBER": "47"}
                # Stub only the external write; execute the actual report shell.
                script = 'gh() { test "$1" = api; }; ' + report["run"]
                result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                text = summary.read_text()
                self.assertIn("actions/runs/123/attempts/2", text)
                self.assertIn("not a clean review", text)
                if outcome == "failure":
                    self.assertIn("inactivity_timeout", text)
                    self.assertIn("selected-model", text)
                    self.assertNotIn("http_401", text)
                else:
                    self.assertIn("http_401", text)
                    self.assertIn("http_429", text)
                    self.assertNotIn("inactivity_timeout", text)

    def test_ollama_preserves_requested_reasoning_effort_in_supported_field(self):
        for effort in ("none", "low"):
            body = {"model": "test", "reasoning": {"effort": effort, "exclude": True}}
            self.assertEqual(ai_review_preflight.completion_payload(body, "ollama-cloud")["reasoning_effort"], effort)
            self.assertNotIn("reasoning_effort", ai_review_preflight.completion_payload(body, "nvidia"))
        self.assertNotIn("reasoning_effort", ai_review_preflight.completion_payload({"reasoning": "bad"}))

    def test_nvidia_nemotron3_disables_thinking_only_for_explicit_none_effort(self):
        body = {"model": "nvidia/nemotron-3-fixture", "reasoning": {"effort": "none", "exclude": True},
                "chat_template_kwargs": {"custom_setting": True}, "max_tokens": 1234}
        payload = ai_review_preflight.completion_payload(body, "nvidia")
        self.assertEqual(payload["chat_template_kwargs"], {"custom_setting": True, "enable_thinking": False})
        self.assertEqual(payload["max_tokens"], 1234)
        self.assertNotIn("reasoning", payload)
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(body["chat_template_kwargs"], {"custom_setting": True})
        for provider, model, reasoning in (
            ("nvidia", "vendor/other-model", {"effort": "none"}),
            ("nvidia", "nvidia/nemotron-3-fixture", {"effort": "low"}),
            ("nvidia", "nvidia/nemotron-3-fixture", None),
            ("nvidia", "nvidia/nemotron-3-fixture", "bad"),
            ("ollama-cloud", "nvidia/nemotron-3-fixture", {"effort": "none"}),
            ("nous", "nvidia/nemotron-3-fixture", {"effort": "none"}),
        ):
            with self.subTest(provider=provider, model=model, reasoning=reasoning):
                payload = ai_review_preflight.completion_payload({"model": model, "reasoning": reasoning}, provider)
                self.assertNotIn("chat_template_kwargs", payload)

    def test_nous_preserves_reasoning_controls_without_gateway_routing_extensions(self):
        for effort in ("none", "low"):
            with self.subTest(effort=effort):
                body = {"model": "test", "reasoning": {"effort": effort, "exclude": True},
                        "provider": {}, "plugins": [], "response_format": {"type": "json_schema"}}
                payload = ai_review_preflight.completion_payload(body, "nous")
                self.assertEqual(payload["reasoning"], body["reasoning"])
                self.assertTrue({"provider", "plugins", "response_format", "reasoning_effort"}.isdisjoint(payload))
        self.assertNotIn("reasoning", ai_review_preflight.completion_payload({"reasoning": "bad"}, "nous"))
        self.assertNotIn("reasoning", ai_review_preflight.completion_payload({}, "nous"))

    def test_workflow_reports_missing_reviews_and_aggregates_real_results(self):
        root = Path(__file__).resolve().parents[2]
        jobs = yaml.safe_load((root / ".github/workflows/pr-ai-review.yml").read_text())["jobs"]
        direct_action = yaml.safe_load((root / ".github/actions/ai-direct-review/action.yml").read_text())
        report = next(step for step in direct_action["runs"]["steps"] if step.get("id") == "report_direct_unavailable")
        self.assertIn("always()", report["if"])
        self.assertIn("steps.direct_models.outcome == 'failure'", report["if"])
        self.assertIn("steps.direct_review.outcome == 'failure'", report["if"])
        self.assertIn("failure_reason", report["env"]["REVIEW_FAILURE"])
        self.assertIn("gh api", report["run"])
        self.assertIn("primary_reason", report["env"]["PRIMARY_REASON"])
        aggregate = jobs["review-results"]
        self.assertIn("steps.verify_claude_publication.outcome == 'success'", jobs["claude-code-plugin-review"]["outputs"]["complete"])
        self.assertEqual(set(aggregate["needs"]), {"direct-api-review", "claude-code-plugin-review", "observable-claude-review"})
        for selector, direct, claude, observable, expected in (
            ("0", "true", "true", "true", 0), ("0", "true", "false", "true", 1),
            ("0", "false", "true", "true", 1), ("0", "true", "true", "false", 0),
            ("1", "true", "", "", 0), ("2", "", "true", "false", 0), ("9", "true", "true", "true", 1),
        ):
            with self.subTest(selector=selector, direct=direct, claude=claude, observable=observable), tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / "summary.md"
                env = {**os.environ, "PR_REVIEWER": selector, "DIRECT_COMPLETE": direct,
                       "CLAUDE_COMPLETE": claude, "OBSERVABLE_COMPLETE": observable,
                       "GITHUB_STEP_SUMMARY": str(summary)}
                result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", aggregate["steps"][0]["run"]],
                                        env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_composite_review_action_is_called_as_a_step_with_explicit_secret_inputs(self):
        root = Path(__file__).resolve().parents[2]
        action_path = "./.github/actions/ai-direct-review"
        secret_inputs = {
            "sonar_token": "SONAR_TOKEN",
            "github_token": "GITHUB_TOKEN",
            "ollama_api_key": "OLLAMA_API_KEY",
            "openrouter_api_key": "OPENROUTER_API_KEY",
            "nvidia_api_key": "NVIDIA_API_KEY",
            "nous_api_key": "NOUS_API_KEY",
        }
        workflow = yaml.load((root / ".github/workflows/pr-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        direct_job = workflow["jobs"]["direct-api-review"]
        self.assertIn("steps", direct_job)
        self.assertNotIn("uses", direct_job)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", direct_job["if"])
        self.assertIn("github.event.pull_request.user.login == github.repository_owner", direct_job["if"])
        sha_check = next(step for step in direct_job["steps"] if step.get("name") == "Validate pull request head SHA")
        self.assertEqual(sha_check["env"]["HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertIn("^[0-9a-f]{40}$", sha_check["run"])
        checkout_index = next(i for i, step in enumerate(direct_job["steps"]) if step.get("uses", "").startswith("actions/checkout@"))
        self.assertLess(direct_job["steps"].index(sha_check), checkout_index)
        direct_job_text = (root / ".github/workflows/pr-ai-review.yml").read_text().split("  direct-api-review:\n", 1)[1].split("\n  claude-code-plugin-review:", 1)[0]
        self.assertEqual(direct_job_text.count("\n    steps:\n"), 1)
        self.assertNotIn("\n    secrets:\n", direct_job_text)
        self.assertNotIn("\n    outputs:\n", direct_job_text)
        self.assertLess(
            next(i for i, step in enumerate(direct_job["steps"]) if step.get("uses", "").startswith("actions/checkout@")),
            next(i for i, step in enumerate(direct_job["steps"]) if step.get("uses") == action_path),
        )
        direct_action = next(step for step in direct_job["steps"] if step.get("uses") == action_path)
        action = yaml.safe_load((root / ".github/actions/ai-direct-review/action.yml").read_text())
        action_steps = action["runs"]["steps"]
        self.assertLess(
            next(i for i, step in enumerate(action_steps) if step.get("name") == "Check out the review target"),
            next(i for i, step in enumerate(action_steps) if step.get("id") == "direct_review"),
        )
        manual = yaml.load((root / ".github/workflows/manual-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        manual_action = next(
            step for job in manual["jobs"].values() for step in job.get("steps", [])
            if step.get("uses") == action_path
        )
        action_text = (root / ".github/actions/ai-direct-review/action.yml").read_text()
        self.assertEqual(action["runs"]["using"], "composite")
        self.assertNotIn("${{ secrets.", action_text)
        for step in action["runs"]["steps"]:
            if "run" in step:
                with self.subTest(action_step=step.get("name")):
                    self.assertIn(step.get("shell"), {"bash", "sh", "pwsh", "powershell", "python"})
        for consumer in (direct_action, manual_action):
            self.assertNotIn("secrets", consumer)
            for input_name, secret_name in secret_inputs.items():
                with self.subTest(consumer=consumer.get("name"), input=input_name):
                    self.assertEqual(consumer["with"][input_name], f"${{{{ secrets.{secret_name} }}}}")

    def test_daily_quota_skips_same_provider_but_keeps_independent_fallback(self):
        for fallback_provider, expected_calls, expected_ready in (("openrouter", 1, False), ("ollama-cloud", 2, True)):
            with self.subTest(provider=fallback_provider), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "outputs"
                error = urllib.error.HTTPError("https://example.test", 429, "secret", {"Retry-After": "3600"},
                    io.BytesIO(b'{"error":{"message":"free-models-per-day secret"}}'))
                response = self.response({"choices": [{"message": {"content": '{"status":"ok"}'}}]})
                with mock.patch.dict(os.environ, {
                    "DIRECT_REVIEW_PROVIDER": "openrouter", "DIRECT_REVIEW_MODEL": "primary:free",
                    "DIRECT_REVIEW_FALLBACK_PROVIDER": fallback_provider, "DIRECT_REVIEW_FALLBACK_MODEL": "backup:free",
                    "OPENROUTER_API_KEY": "test-key", "OLLAMA_API_KEY": "test-key", "GITHUB_OUTPUT": str(output),
                }, clear=True), mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[error, response]) as request, \
                        mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
                    if expected_ready:
                        self.assertEqual(ai_review_preflight.main(["--probe", "json"]), 0)
                    else:
                        with self.assertRaises(RuntimeError):
                            ai_review_preflight.main(["--probe", "json"])
                self.assertEqual(request.call_count, expected_calls)
                sleep.assert_not_called()
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(values["primary_ready"], "false")
                self.assertEqual(values["fallback_ready"], str(expected_ready).lower())
                self.assertIn("free_daily", values["primary_reason"])
                self.assertNotIn("secret", output.read_text())

    def test_rate_limit_honors_retry_after_and_stops_when_wait_exceeds_budget(self):
        for delay, calls in ((45, 2), (3600, 1)):
            error = urllib.error.HTTPError("https://example.test", 429, "secret", {"Retry-After": str(delay)}, io.BytesIO(b'{}'))
            response = self.response({"choices": [{"message": {"content": '{"status":"ok"}'}}]})
            with self.subTest(delay=delay), mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[error, response]) as request, \
                    mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
                if calls == 1:
                    with self.assertRaises(RuntimeError):
                        ai_review_preflight.probe("test-key", "json", "openrouter", "model:free")
                else:
                    ai_review_preflight.probe("test-key", "json", "openrouter", "model:free")
                    self.assertEqual(sum(c.args[0] for c in sleep.call_args_list), delay)
                self.assertEqual(request.call_count, calls)

    def test_claude_default_fallback_can_recover_after_two_unknown_429s(self):
        root = Path(__file__).resolve().parents[2]
        env = yaml.safe_load((root / '.github/workflows/pr-ai-review.yml').read_text())['env']
        primary, fallback, provider, backup_provider = (
            env['CLAUDE_REVIEW_' + field].split("'")[1]
            for field in ('MODEL', 'FALLBACK_MODEL', 'PROVIDER', 'FALLBACK_PROVIDER')
        )

        def respond(request, **_kwargs):
            body = json.loads(request.data)
            if body['model'] == primary:
                self.assertEqual(request.full_url, "http://127.0.0.1:23456/v1/messages")
                self.assertNotIn("tool_choice", body)
                raise urllib.error.HTTPError(request.full_url, 429, 'limited', {}, io.BytesIO(b'{}'))
            self.assertEqual(request.full_url, ai_review_preflight.messages_url(backup_provider))
            self.assertEqual(body['model'], fallback)
            if body.get('tools'):
                return self.response({'content': [{'type': 'tool_use', 'name': 'review_model_preflight',
                                                   'input': {'status': 'ok'}}]})
            return self.response({'content': [{'type': 'text', 'text':
                '{"summary":"Ready","findings":[],"thread_verdicts":[]}'}]})

        with mock.patch.dict(os.environ, {"SOPHEA_LOCAL_PORT": "23456"}, clear=True), \
                mock.patch.object(ai_review_preflight.urllib.request, 'urlopen', side_effect=respond) as request, \
                mock.patch.object(ai_review_preflight.time, 'sleep') as sleep:
            ready = ai_review_preflight.probe_models('key', 'claude', provider, primary, fallback,
                                                      fallback_provider=backup_provider)
        self.assertEqual(ready, (False, True))
        self.assertEqual(request.call_count, 4)
        sleep.assert_called_once()
        self.assertGreater(sleep.call_args.args[0], 0)

    def test_claude_fallback_waits_for_openrouter_minute_limit_without_retry_hint(self):
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def respond(request, **_kwargs):
            if request.full_url == ai_review_preflight.messages_url("nous"):
                raise urllib.error.HTTPError(request.full_url, 404, "unavailable", {}, io.BytesIO(b"{}"))
            if elapsed < 60:
                raise urllib.error.HTTPError(request.full_url, 429, "limited", {}, io.BytesIO(b"{}"))
            payload = json.loads(request.data)
            if payload.get("tools"):
                return self.response({"content": [{"type": "tool_use", "name": "review_model_preflight",
                                                   "input": {"status": "ok"}}]})
            return self.response({"content": [{"type": "text", "text":
                '{"summary":"checked","findings":[],"thread_verdicts":[]}'}]})

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(ai_review_preflight, "SMOKE_MAX_ATTEMPTS", 2), \
                mock.patch.object(ai_review_preflight, "SMOKE_FALLBACK_MAX_ATTEMPTS", 2), \
                mock.patch.object(ai_review_preflight, "OPENROUTER_RATE_LIMIT_RETRY_SECONDS", 60), \
                mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=respond) as request, \
                mock.patch.object(ai_review_preflight.time, "sleep", side_effect=advance) as sleep:
            ready = ai_review_preflight.probe_models("key", "claude", "nous", "primary:free", "backup:free",
                fallback_provider="openrouter", fallback_api_key="fallback-key")
        self.assertEqual(ready, (False, True))
        sleep.assert_called_once_with(60)
        self.assertEqual(request.call_count, 4)

    def test_openrouter_unknown_429_remains_within_total_preflight_wait_budget(self):
        def limited(request, **_kwargs):
            raise urllib.error.HTTPError(request.full_url, 429, "limited", {}, io.BytesIO(b"{}"))

        with mock.patch.object(ai_review_preflight, "MAX_RETRY_WAIT_SECONDS", 120), \
                mock.patch.object(ai_review_preflight, "MAX_ATTEMPTS", 4), \
                mock.patch.object(ai_review_preflight, "OPENROUTER_RATE_LIMIT_RETRY_SECONDS", 60), \
                mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=limited) as request, \
                mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                ai_review_preflight.probe("test-key", "json", "openrouter", "model:free")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(sleep.call_args_list, [mock.call(60)])
        self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 60)

    def test_custom_primary_endpoint_does_not_capture_other_provider_credentials(self):
        with mock.patch.dict(os.environ, {"CLAUDE_REVIEW_PROVIDER": "openrouter",
                "CLAUDE_REVIEW_BASE_URL": "https://openrouter.ai/api"}, clear=True):
            self.assertEqual(ai_review_preflight.messages_url("openrouter"), "https://openrouter.ai/api/v1/messages")
            self.assertEqual(ai_review_preflight.messages_url("ollama-cloud"), "https://ollama.com/v1/messages")

    def test_platform_cooldown_only_blocks_the_affected_provider(self):
        for scope, delay, provider, expected in (
            ("platform", 3600, "openrouter", True),
            ("platform", 30, "openrouter", False),
            ("provider", 3600, "openrouter", False),
            ("platform", 3600, "ollama-cloud", False),
        ):
            with self.subTest(scope=scope, delay=delay, provider=provider):
                diagnostics = {"primary": {"details": {"scope": scope, "retry_after_seconds": delay}}}
                self.assertEqual(ai_review_preflight._blocked_fallback("openrouter", provider, "model:free", diagnostics), expected)

    def test_mixed_transport_failures_cannot_exceed_retry_wait_budget(self):
        error = urllib.error.HTTPError("https://example.test", 429, "limited", {"Retry-After": "100"}, io.BytesIO(b'{}'))
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[TimeoutError(), error]) as request, \
                mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                ai_review_preflight.probe("test-key", "json", "openrouter", "model:free")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(sum(c.args[0] for c in sleep.call_args_list), 15)

    def test_transport_retry_clamps_wait_to_remaining_budget(self):
        response = self.response({"choices": [{"message": {"content": '{"status":"ok"}'}}]})
        with mock.patch.object(ai_review_preflight, "MAX_RETRY_WAIT_SECONDS", 10), \
                mock.patch.object(ai_review_preflight.urllib.request, "urlopen",
                                  side_effect=[urllib.error.URLError("temporary"), response]) as request, \
                mock.patch.object(ai_review_preflight.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "retry wait budget exhausted"):
                ai_review_preflight.probe("test-key", "json", attempts_override=2)
        self.assertEqual(request.call_count, 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10])

    def response(self, data: object):
        result = mock.MagicMock()
        result.__enter__.return_value = io.StringIO(json.dumps(data))
        return result

    def test_cloud_payload_omits_unsupported_fields_without_changing_prompt(self):
        source = {
            "model": "moonshotai/kimi-k3", "messages": [{"role": "system", "content": "schema"}],
            "max_tokens": 10000, "temperature": 0,
            "response_format": {"type": "json_schema"}, "provider": {},
            "plugins": [{"id": "response-healing"}], "reasoning": {"effort": "none"},
        }
        payload = ai_review_preflight.completion_payload(source)
        self.assertEqual(set(payload), {"model", "messages", "max_tokens", "temperature", "reasoning_effort"})
        self.assertEqual(payload["reasoning_effort"], source["reasoning"]["effort"])
        self.assertEqual(payload["messages"], source["messages"])
        self.assertIn("response_format", source)

    def test_json_probe_authenticates_and_validates_plain_json(self):
        response = {"choices": [{"message": {"content": '{"status":"ok"}'}}]}
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=self.response(response)) as request:
            ai_review_preflight.probe("test-key", "json")
        sent = request.call_args.args[0]
        self.assertEqual(sent.full_url, "https://ollama.com/v1/chat/completions")
        self.assertEqual(sent.get_header("Authorization"), "Bearer test-key")
        payload = json.loads(sent.data)
        self.assertEqual(payload["model"], "moonshotai/kimi-k3")
        self.assertNotIn("response_format", payload)

    def test_provider_must_be_explicit_instead_of_defaulting_to_nvidia(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DIRECT_REVIEW_PROVIDER.*explicitly set"):
                ai_review_preflight.main(["--probe", "json"])

    def test_readme_documents_explicit_provider_migration(self):
        readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
        self.assertIn("requires `DIRECT_REVIEW_PROVIDER`", readme)
        self.assertIn("implicit NVIDIA default", readme)

    def test_explicit_provider_requires_its_configured_api_key(self):
        with mock.patch.dict(os.environ, {"DIRECT_REVIEW_PROVIDER": "nvidia"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "NVIDIA_API_KEY"):
                ai_review_preflight.main(["--probe", "json"])

    def test_tool_probe_uses_anthropic_endpoint_and_checks_tool_input(self):
        response = {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=self.response(response)) as request:
            ai_review_preflight.probe("test-key", "tools")
        sent = request.call_args.args[0]
        self.assertEqual(sent.full_url, "https://ollama.com/v1/messages")
        self.assertEqual(sent.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(sent.data)["model"], "moonshotai/kimi-k3")

    def test_ollama_tool_probe_does_not_force_tool_choice(self):
        request = ai_review_preflight._probe_request(
            "test-key", "tools", "ollama-cloud", "fixture/model",
        )
        payload = json.loads(request.data)
        self.assertNotIn("tool_choice", payload)
        self.assertEqual(payload["tools"][0]["name"], "review_model_preflight")

    def test_invalid_successful_responses_do_not_pass_preflight(self):
        for kind, response in [
            ("json", {"choices": [{"message": {"content": "not JSON"}}]}),
            ("json", {"choices": [{"message": {"content": '{"status":"bad"}'}}]}),
            ("tools", {"content": [{"type": "text", "text": "ok"}]}),
            ("tools", {"content": [{"type": "tool_use", "name": "wrong", "input": {"status": "ok"}}]}),
        ]:
            with self.subTest(kind=kind, response=response):
                with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=self.response(response)):
                    with self.assertRaises(RuntimeError):
                        ai_review_preflight.probe("test-key", kind)

    def test_http_errors_do_not_echo_provider_body_or_token(self):
        error = urllib.error.HTTPError("https://ollama.com/v1/messages", 401, "Unauthorized", {}, io.BytesIO(b"test-key"))
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as caught:
                ai_review_preflight.probe("test-key", "tools")
        self.assertNotIn("test-key", str(caught.exception))

    def test_transient_failure_retries_but_exhaustion_is_bounded(self):
        response = {"choices": [{"message": {"content": '```json\n{"status":"ok"}\n```'}}]}
        for failure, allowed in (
            (lambda: TimeoutError("timed out"), 2),
            (lambda: urllib.error.HTTPError(
                "https://ollama.com/v1/chat/completions", 503, "Unavailable", {}, io.BytesIO(b"{}")), 4),
        ):
            with self.subTest(failure=type(failure()).__name__):
                with (
                    mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[failure() for _ in range(allowed - 1)] + [self.response(response)]) as request,
                    mock.patch.object(ai_review_preflight.time, "sleep") as sleep,
                ):
                    ai_review_preflight.probe("test-key", "json")
                self.assertEqual(request.call_count, allowed)
                self.assertEqual(sleep.call_args_list, [mock.call(15 * attempt) for attempt in range(1, allowed)])
                with (
                    mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=[failure() for _ in range(4)]) as request,
                    mock.patch.object(ai_review_preflight.time, "sleep"),
                ):
                    with self.assertRaises(RuntimeError):
                        ai_review_preflight.probe("test-key", "json")
                self.assertEqual(request.call_count, allowed)

    def test_non_json_or_unexpected_envelope_is_rejected(self):
        for content in ("not JSON", "[]", '{"choices":[]}', '{"choices":[{"message":{"content":null}}]}'):
            response = mock.MagicMock()
            response.__enter__.return_value = io.StringIO(content)
            with self.subTest(content=content):
                with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=response):
                    with self.assertRaises(RuntimeError):
                        ai_review_preflight.probe("test-key", "json")

    def test_failed_probe_cannot_publish_ready_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"
            with (
                mock.patch.dict(os.environ, {"OLLAMA_API_KEY": "test-key", "DIRECT_REVIEW_PROVIDER": "ollama-cloud", "GITHUB_OUTPUT": str(output)}),
                mock.patch.object(ai_review_preflight, "probe", side_effect=RuntimeError("not ready")),
            ):
                with self.assertRaisesRegex(RuntimeError, "No configured review model passed"):
                    ai_review_preflight.main(["--probe", "tools"])
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["primary_ready"], "false")
            self.assertEqual(values["fallback_ready"], "false")
            self.assertEqual(values["selected_model"], "")
            self.assertIn("not ready", values["primary_reason"])

    def test_preflight_pins_outputs_and_never_discovers_another_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"
            with (
                mock.patch.dict(os.environ, {"OLLAMA_API_KEY": "test-key", "DIRECT_REVIEW_PROVIDER": "ollama-cloud", "GITHUB_OUTPUT": str(output)}),
                mock.patch.object(ai_review_preflight, "probe") as probe,
            ):
                self.assertEqual(ai_review_preflight.main(["--probe", "json"]), 0)
            probe.assert_called_once_with("test-key", "json", "ollama-cloud", ai_review_preflight.MODEL)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["selected_model"], "moonshotai/kimi-k3")
            self.assertEqual(values["primary_model"], "moonshotai/kimi-k3")
            self.assertEqual(values["fallback_model"], "")
            self.assertEqual(values["fallback_ready"], "false")
            self.assertEqual(values["selected_mode"], "ordinary")
            self.assertEqual(values["provider"], "ollama-cloud")
            self.assertEqual(values["selected_provider"], "ollama-cloud")
            self.assertEqual(values["secondary_model"], "")
            self.assertEqual(values["secondary_provider"], "")

    def test_missing_key_stops_before_network_access(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(ai_review_preflight, "probe") as probe:
            with self.assertRaisesRegex(RuntimeError, "DIRECT_REVIEW_PROVIDER.*explicitly set"):
                ai_review_preflight.main(["--probe", "json"])
        probe.assert_not_called()

    def test_fallback_model_is_probed_without_a_mode_setting(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"
            with (
                mock.patch.dict(os.environ, {
                    "NVIDIA_API_KEY": "test-key", "GITHUB_OUTPUT": str(output),
                    "DIRECT_REVIEW_PROVIDER": "nvidia",
                    "DIRECT_REVIEW_FALLBACK_MODEL": "backup",
                }, clear=True),
                mock.patch.object(ai_review_preflight, "probe") as probe,
            ):
                self.assertEqual(ai_review_preflight.main(["--probe", "json"]), 0)
            self.assertEqual(probe.call_args_list, [
                mock.call("test-key", "json", "nvidia", ai_review_preflight.MODEL),
                mock.call("test-key", "json", "nvidia", "backup"),
            ])
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["secondary_model"], "backup")
            self.assertEqual(values["secondary_provider"], "nvidia")
            self.assertEqual(values["fallback_ready"], "true")
            self.assertNotIn("secondary_mode", values)

    def test_fallback_provider_is_probed_and_exported_as_an_independent_route(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"
            with (
                mock.patch.dict(os.environ, {
                    "OLLAMA_API_KEY": "primary-key", "NVIDIA_API_KEY": "fallback-key",
                    "DIRECT_REVIEW_PROVIDER": "ollama-cloud",
                    "DIRECT_REVIEW_FALLBACK_PROVIDER": "nvidia",
                    "DIRECT_REVIEW_FALLBACK_MODEL": "nvidia/backup",
                    "GITHUB_OUTPUT": str(output),
                }, clear=True),
                mock.patch.object(ai_review_preflight, "probe") as probe,
            ):
                self.assertEqual(ai_review_preflight.main(["--probe", "json"]), 0)
            self.assertEqual(probe.call_args_list, [
                mock.call("primary-key", "json", "ollama-cloud", ai_review_preflight.MODEL),
                mock.call("fallback-key", "json", "nvidia", "nvidia/backup"),
            ])
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["selected_provider"], "ollama-cloud")
            self.assertEqual(values["secondary_provider"], "nvidia")
            self.assertEqual(values["fallback_provider"], "nvidia")
            self.assertEqual(values["secondary_anthropic_base_url"], "")

    def test_fallback_readiness_requires_a_valid_response_on_the_reviewers_api(self):
        for kind, response in (
            ("json", {"choices": [{"message": {"content": '{"status":"ok"}'}}]}),
            ("tools", {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}),
        ):
            for outcome in ("valid", "forbidden", "invalid", "unavailable"):
                with self.subTest(kind=kind, outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                    output = Path(temporary) / "outputs"
                    replies = [self.response(response)]
                    if outcome == "forbidden":
                        replies.append(urllib.error.HTTPError("https://openrouter.ai/api", 403, "Forbidden", {}, io.BytesIO(b"private provider error")))
                    elif outcome == "unavailable":
                        replies.extend([TimeoutError()] * 2)
                    else:
                        replies.append(self.response(response if outcome == "valid" else {}))
                    with (
                        mock.patch.dict(os.environ, {
                            "DIRECT_REVIEW_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
                            "DIRECT_REVIEW_MODEL": "primary", "DIRECT_REVIEW_FALLBACK_MODEL": "backup",
                            "GITHUB_OUTPUT": str(output),
                        }, clear=True),
                        mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=replies) as request,
                        mock.patch.object(ai_review_preflight.time, "sleep") as sleep,
                        mock.patch.object(sys, "stderr", new_callable=io.StringIO) as errors,
                    ):
                        self.assertEqual(ai_review_preflight.main(["--probe", kind]), 0)
                    expected_models = ["primary", "backup"] + (["backup"] if outcome == "unavailable" else [])
                    self.assertEqual([json.loads(call.args[0].data)["model"] for call in request.call_args_list], expected_models)
                    self.assertEqual(sleep.call_args_list, [mock.call(15)] if outcome == "unavailable" else [])
                    suffix = "messages" if kind == "tools" else "chat/completions"
                    self.assertTrue(all(call.args[0].full_url == f"https://openrouter.ai/api/v1/{suffix}" for call in request.call_args_list))
                    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(values["primary_ready"], "true")
                    self.assertEqual(values["fallback_model"], "backup")
                    self.assertEqual(values["fallback_ready"], "true" if outcome == "valid" else "false")
                    self.assertEqual(values["secondary_model"], "backup" if outcome == "valid" else "")
                    self.assertEqual("::warning::" in errors.getvalue(), outcome != "valid")
                    self.assertNotIn("private provider error", errors.getvalue())
                    self.assertNotIn("test-key", errors.getvalue())

    def test_same_fallback_model_reuses_the_primary_probe(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"
            with mock.patch.dict(os.environ, {
                "DIRECT_REVIEW_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
                "DIRECT_REVIEW_MODEL": "primary", "DIRECT_REVIEW_FALLBACK_MODEL": "primary",
                "GITHUB_OUTPUT": str(output),
            }, clear=True), mock.patch.object(ai_review_preflight, "probe") as probe:
                self.assertEqual(ai_review_preflight.main(["--probe", "tools"]), 0)
            probe.assert_called_once_with("test-key", "tools", "openrouter", "primary")
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["fallback_ready"], "true")
            self.assertEqual(values["secondary_model"], "primary")

    def test_primary_timeout_checks_fallback_and_selects_only_a_validated_model(self):
        for kind, provider, response in (
            ("json", "nvidia", {"choices": [{"message": {"content": '{"status":"ok"}'}}]}),
            ("tools", "openrouter", {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}),
        ):
            for fallback, outcome in (("backup", "valid"), ("backup", "invalid"), ("backup", "timeout"), ("primary", "same"), ("", "none")):
                with self.subTest(kind=kind, outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                    output = Path(temporary) / "outputs"
                    replies = [TimeoutError()] * 2
                    expected_models = ["primary"] * 2
                    if fallback == "backup":
                        expected_models.append("backup")
                        if outcome == "timeout":
                            replies.extend([TimeoutError()] * 2)
                            expected_models.append("backup")
                        else:
                            replies.append(self.response(response if outcome == "valid" else {}))
                    with (
                        mock.patch.dict(os.environ, {
                            "DIRECT_REVIEW_PROVIDER": provider, "NVIDIA_API_KEY": "test-key", "OPENROUTER_API_KEY": "test-key",
                            "DIRECT_REVIEW_MODEL": "primary", "DIRECT_REVIEW_FALLBACK_MODEL": fallback,
                            "GITHUB_OUTPUT": str(output),
                        }, clear=True),
                        mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=replies) as request,
                        mock.patch.object(ai_review_preflight.time, "sleep") as sleep,
                        mock.patch.object(sys, "stderr", new_callable=io.StringIO) as errors,
                    ):
                        if outcome == "valid":
                            self.assertEqual(ai_review_preflight.main(["--probe", kind]), 0)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "No configured review model passed"):
                                ai_review_preflight.main(["--probe", kind])
                    self.assertEqual([json.loads(call.args[0].data)["model"] for call in request.call_args_list], expected_models)
                    delays = [mock.call(15)]
                    self.assertEqual(sleep.call_args_list, delays * (2 if outcome == "timeout" else 1))
                    self.assertIn("primary", errors.getvalue())
                    self.assertIn("2/4", errors.getvalue())
                    self.assertNotIn("3/4", errors.getvalue())
                    if outcome == "valid":
                        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                        self.assertEqual(values["primary_model"], "primary")
                        self.assertEqual(values["primary_ready"], "false")
                        self.assertEqual(values["fallback_ready"], "true")
                        self.assertEqual(values["selected_model"], "backup")
                        self.assertEqual(values["secondary_model"], "")
                    else:
                        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                        self.assertEqual(values["primary_ready"], "false")
                        self.assertEqual(values["fallback_ready"], "false")
                        self.assertEqual(values["selected_model"], "")

    def test_nvidia_tools_require_an_explicit_anthropic_gateway_before_network(self):
        for base_url in ("", "  "):
            with self.subTest(base_url=base_url), mock.patch.dict(os.environ, {"CLAUDE_REVIEW_BASE_URL": base_url}, clear=True), mock.patch.object(ai_review_preflight.urllib.request, "urlopen") as request:
                with self.assertRaisesRegex(RuntimeError, "CLAUDE_REVIEW_BASE_URL"):
                    ai_review_preflight.probe("test-key", "tools", "nvidia", "vendor/model")
                request.assert_not_called()

    def test_claude_fallback_gets_a_second_smoke_attempt(self):
        with mock.patch.object(ai_review_preflight, "probe") as probe:
            probe.return_value = None
            ai_review_preflight.probe_models("key", "claude", "openrouter", "primary", "backup")
            fallback_calls = [call for call in probe.call_args_list if call.args[3] == "backup"]
            self.assertEqual(ai_review_preflight.SMOKE_MAX_ATTEMPTS, 2)
            self.assertEqual(len(fallback_calls), 1)
            self.assertEqual(fallback_calls[0].kwargs["attempts_override"], 2)

    def test_tools_use_explicit_provider_routes_or_the_custom_gateway(self):
        for provider, endpoint in (
            ("ollama-cloud", "https://ollama.com/v1/messages"),
            ("openrouter", "https://openrouter.ai/api/v1/messages"),
            ("nous", "https://inference-api.nousresearch.com/v1/messages"),
        ):
            with self.subTest(provider=provider), mock.patch.dict(os.environ, {}, clear=True):
                request = ai_review_preflight._probe_request("test-key", "tools", provider, "vendor/model")
                self.assertEqual(request.full_url, endpoint)
        with mock.patch.dict(os.environ, {"CLAUDE_REVIEW_BASE_URL": "https://gateway.example/anthropic/"}, clear=True):
            request = ai_review_preflight._probe_request("test-key", "tools", "nvidia", "vendor/model")
            self.assertEqual(request.full_url, "https://gateway.example/anthropic/v1/messages")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
            request = ai_review_preflight._probe_request("test-key", "json", "nvidia", "vendor/model")
            self.assertEqual(request.full_url, ai_review_preflight.NVIDIA_CHAT_COMPLETIONS_URL)

    def test_tool_probe_and_claude_share_a_normalized_base_url(self):
        cases = (
            ("https://openrouter.ai/api", "https://openrouter.ai/api"),
            ("https://openrouter.ai/api/v1", "https://openrouter.ai/api"),
            (" https://openrouter.ai/api/v1/ ", "https://openrouter.ai/api"),
            ("https://gateway.example/proxy/v1/messages/", "https://gateway.example/proxy"),
            ("https://gateway.example/v1/proxy", "https://gateway.example/v1/proxy"),
            ("https://gateway.example/v1/v1/messages", "https://gateway.example/v1"),
        )
        response = {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}
        for configured, normalized in cases:
            with self.subTest(base=configured), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / "outputs"
                with (
                    mock.patch.dict(os.environ, {
                        "DIRECT_REVIEW_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
                        "CLAUDE_REVIEW_BASE_URL": configured, "GITHUB_OUTPUT": str(output),
                    }, clear=True),
                    mock.patch.object(ai_review_preflight.urllib.request, "urlopen", return_value=self.response(response)) as request,
                ):
                    self.assertEqual(ai_review_preflight.main(["--probe", "tools"]), 0)
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(values.get("anthropic_base_url"), normalized)
                self.assertEqual(request.call_args.args[0].full_url, f"{normalized}/v1/messages")

    def test_claude_preflight_uses_its_own_fallback_not_the_direct_reviewers(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.load((root / ".github/workflows/pr-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(
            step for job in workflow["jobs"].values()
            if "steps" in job
            for step in job["steps"]
            if step.get("id") == "claude_models"
        )
        self.assertEqual(step["env"].get("DIRECT_REVIEW_FALLBACK_MODEL"), "${{ env.CLAUDE_REVIEW_FALLBACK_MODEL }}")
        self.assertEqual(step["env"].get("DIRECT_REVIEW_PROVIDER"), "${{ env.CLAUDE_REVIEW_PROVIDER }}")
        for key in ("OLLAMA_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "NOUS_API_KEY"):
            self.assertIn(key, step["env"])

    def test_ai_review_action_policy_check_is_independent_of_claude_action(self):
        root = Path(__file__).resolve().parents[2]
        policy = yaml.load(
            (root / ".github/workflows/ai-review-action-policy.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(policy["name"], "AI review action policy")
        self.assertIn("synchronize", policy["on"]["pull_request"]["types"])
        step = policy["jobs"]["verify-claude-action-allowlist"]["steps"][0]
        self.assertNotIn("uses", step)
        self.assertEqual(step["env"]["ACTIONS_ALLOWED_PATTERNS"], "${{ vars.ACTIONS_ALLOWED_PATTERNS }}")
        self.assertIn("git/trees", step["run"])
        self.assertIn('tree.get("truncated")', step["run"])
        sync = yaml.load(
            (root / ".github/workflows/sync-actions-allowlist.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(sync["name"], "Sync Actions allowlist")
        self.assertEqual(sync["on"]["push"]["branches"], ["main"])
        self.assertEqual(sync["jobs"]["sync-dependabot-action-updates"]["if"], "github.ref == 'refs/heads/main'")
        sync_step = sync["jobs"]["sync-dependabot-action-updates"]["steps"][0]
        self.assertNotIn("uses", sync_step)
        self.assertIn("actions/permissions/selected-actions", sync_step["run"])
        self.assertNotIn('author.get("login")', sync_step["run"])

    def test_owner_approved_review_uses_a_trusted_workflow_and_reads_pr_as_data(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.load(
            (root / ".github/workflows/owner-approved-ai-review.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(workflow["on"]["pull_request_target"]["types"], ["labeled"])
        job = workflow["jobs"]["review"]
        self.assertIn("github.event.label.name == 'ai-review-approved'", job["if"])
        self.assertIn("github.actor == github.repository_owner", job["if"])
        self.assertEqual(job["permissions"]["contents"], "read")
        self.assertEqual(job["permissions"]["issues"], "write")
        self.assertEqual(job["permissions"]["pull-requests"], "write")
        steps = job["steps"]
        trusted = next(step for step in steps if step.get("id") == "trusted_tooling")
        target = next(step for step in steps if step.get("id") == "target")
        self.assertIn("github.event.pull_request.user.login == github.repository_owner", trusted["with"]["ref"])
        self.assertIn("|| 'main'", trusted["with"]["ref"])
        self.assertEqual(target["with"]["ref"], "${{ github.event.pull_request.head.sha }}")
        review = next(step for step in steps if step.get("id") == "review")
        self.assertNotIn("working-directory", review)
        self.assertIn("python3 -I", review["run"])
        self.assertIn("runpy.run_path", review["run"])
        self.assertEqual(review["env"]["REQUIRE_REVIEW_RESULT"], "true")
        verify = next(step for step in steps if step.get("name", "").startswith("Verify the selected revision"))
        self.assertEqual(verify["env"]["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}")

    def test_ci_reviewers_use_provider_neutral_model_settings(self):
        root = Path(__file__).resolve().parents[2]
        automatic = yaml.load((root / ".github/workflows/pr-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertIn("direct-api-review", automatic["jobs"])
        self.assertNotIn("ollama-api-review", automatic["jobs"])
        self.assertEqual(automatic["jobs"]["claude-code-plugin-review"]["needs"], "direct-api-review")
        for key in (
            "DIRECT_REVIEW_PROVIDER",
            "DIRECT_REVIEW_MODEL",
            "DIRECT_REVIEW_FALLBACK_MODEL",
            "DIRECT_REVIEW_FALLBACK_PROVIDER",
            "CLAUDE_REVIEW_PROVIDER",
            "CLAUDE_REVIEW_MODEL",
            "CLAUDE_REVIEW_FALLBACK_MODEL",
        ):
            with self.subTest(key=key):
                self.assertIsInstance(automatic["env"][key], str)
                self.assertIn(f"vars.{key}", automatic["env"][key])
        self.assertEqual(automatic["env"]["OLLAMA_REVIEW_RPM"], "${{ vars.OLLAMA_REVIEW_RPM || '60' }}")
        self.assertEqual(automatic["env"]["OLLAMA_REVIEW_COOLDOWN_SECONDS"], "${{ vars.OLLAMA_REVIEW_COOLDOWN_SECONDS || '0' }}")
        self.assertEqual(automatic["env"]["OLLAMA_REVIEW_BUDGET_SECONDS"], "${{ vars.OLLAMA_REVIEW_BUDGET_SECONDS || '2400' }}")
        self.assertNotIn("vars.CLAUDE_CODE_REVIEW_MODEL", automatic["env"]["CLAUDE_REVIEW_MODEL"])
        self.assertIn("||", automatic["env"]["CLAUDE_REVIEW_MODEL"])
        checkout_line = next(
            line for line in (root / ".github/workflows/pr-ai-review.yml").read_text().splitlines()
            if "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in line
        )
        self.assertIn("# v7", checkout_line)
        direct_review = next(
            step for step in automatic["jobs"]["direct-api-review"]["steps"]
            if step.get("id") == "ai_review"
        )
        self.assertEqual(direct_review["with"]["provider"], "${{ env.DIRECT_REVIEW_PROVIDER }}")
        self.assertEqual(
            direct_review["with"]["max_chunks"],
            "${{ vars.PR_REVIEW_MAX_CHUNKS || '100' }}",
        )
        for job in automatic["jobs"].values():
            if "steps" not in job:
                continue
            for step in job["steps"]:
                if "anthropics/claude-code-action@" in step.get("uses", ""):
                    step_id = step.get("id", "")
                    is_fallback = step_id.startswith("claude_review_fallback")
                    if is_fallback:
                        self.assertEqual(step["env"]["ANTHROPIC_BASE_URL"], "${{ steps.claude_models.outputs.secondary_anthropic_base_url }}")
                        self.assertIn("steps.claude_models.outputs.fallback_provider", step["with"]["anthropic_api_key"])
                    else:
                        self.assertEqual(step["env"]["ANTHROPIC_BASE_URL"], "${{ steps.claude_models.outputs.anthropic_base_url }}")
                        self.assertIn("steps.claude_models.outputs.provider", step["with"]["anthropic_api_key"])
                    self.assertIn("OPENROUTER_API_KEY", step["with"]["anthropic_api_key"])
                    self.assertIn("OPENROUTER_API_KEY", step["env"]["ANTHROPIC_AUTH_TOKEN"])
                if "CLAUDE_REVIEW_ENDPOINT" in step.get("env", {}):
                    endpoint = step["env"]["CLAUDE_REVIEW_ENDPOINT"]
                    self.assertIn("steps.claude_models.outputs.anthropic_base_url", endpoint)
                    self.assertIn("steps.claude_models.outputs.secondary_anthropic_base_url", endpoint)
                    provider = step["env"]["CLAUDE_REVIEW_PROVIDER"]
                    self.assertIn("steps.claude_models.outputs.provider", provider)
                    self.assertIn("steps.claude_models.outputs.fallback_provider", provider)
        manual_text = (root / ".github/workflows/manual-ai-review.yml").read_text()
        manual = yaml.load(manual_text, Loader=yaml.BaseLoader)
        manual_inputs = manual["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(manual_inputs["model"]["type"], "string")
        self.assertIsInstance(manual_inputs["model"]["default"], str)
        self.assertTrue(manual_inputs["model"]["default"].strip())
        self.assertIn(manual_inputs["provider"]["default"], manual_inputs["provider"]["options"])
        validation_step = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("id") == "validated_inputs"
        )
        self.assertIn("target_ref=%s", validation_step["run"])
        context_step = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("id") == "context"
        )
        self.assertIn("head_sha=\"$(git -C target rev-parse 'HEAD^{commit}')\"", context_step["run"])
        self.assertIn('[[ ! "${head_sha}" =~ ^[0-9a-f]{40}$ ]]', context_step["run"])
        target_checkout = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("id") == "target_ref_checkout"
        )
        self.assertEqual(
            target_checkout["with"]["ref"],
            "${{ steps.validated_inputs.outputs.target_ref }}",
        )
        self.assertEqual(target_checkout["with"]["path"], "target")
        self.assertEqual(target_checkout["with"]["fetch-depth"], "0")
        self.assertEqual(target_checkout["with"]["persist-credentials"], "false")
        workflow_checkout = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
            and step.get("with", {}).get("ref") == "${{ github.sha }}"
        )
        self.assertLess(manual["jobs"]["review"]["steps"].index(target_checkout),
                        manual["jobs"]["review"]["steps"].index(context_step))
        self.assertEqual(workflow_checkout["with"]["ref"], "${{ github.sha }}")
        manual_review = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("id") == "ai_review"
        )
        self.assertEqual(manual_review["with"]["provider"], "${{ inputs.provider }}")
        steps = manual["jobs"]["review"]["steps"]
        self.assertLess(steps.index(context_step), steps.index(workflow_checkout))
        self.assertLess(steps.index(workflow_checkout), steps.index(manual_review))
        validation = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if "REQUESTED_MODEL" in step.get("env", {})
        )
        for requested_model, expected_status in (("moonshotai/kimi-k3", 0), ("auto", 0), ("another-model", 0)):
            with self.subTest(requested_model=requested_model):
                result = subprocess.run(
                    ["bash", "-c", validation["run"]], capture_output=True, text=True,
                    env={**os.environ, "REQUESTED_MODEL": requested_model},
                )
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
        azure = yaml.load((root / "azure-ci/azure-ai-code-review.yml").read_text(), Loader=yaml.BaseLoader)
        model = next(parameter for parameter in azure["parameters"] if parameter["name"] == "model")
        self.assertEqual(model["type"], "string")
        self.assertIsInstance(model["default"], str)
        self.assertTrue(model["default"].strip())
        provider = next(parameter for parameter in azure["parameters"] if parameter["name"] == "provider")
        self.assertIn(provider["default"], provider["values"])
        action_text = (root / ".github/actions/ai-direct-review/action.yml").read_text()
        for workflow in (manual_text, (root / ".github/workflows/pr-ai-review.yml").read_text(), action_text):
            self.assertIn("OPENROUTER_API_KEY", workflow)
            self.assertNotIn("vars.OPENROUTER_REVIEW_MODEL", workflow)
            self.assertNotIn("openrouter_model_preflight.py", workflow)
            # ai_review_preflight.py lives in the composite action; both workflows
            # delegate to it, so it must appear in at least one of these texts.
        self.assertIn("ai_review_preflight.py", action_text)

        action = yaml.safe_load(action_text)
        direct_context = next(
            step for step in action["runs"]["steps"]
            if step.get("id") == "direct_context"
        )
        review_step = next(
            step for step in action["runs"]["steps"]
            if "ai_pr_review.py" in step.get("run", "")
        )
        self.assertIn('full_branch_review_required=true', direct_context["run"])
        self.assertIn('full_branch_review_required=false', direct_context["run"])
        for key in ("REQUIRE_COMPLETE_REVIEW", "REVIEW_INCLUDE_REVIEWER_FILES"):
            with self.subTest(key=key):
                self.assertEqual(
                    review_step["env"][key],
                    "${{ steps.direct_context.outputs.full_branch_review_required }}",
                )
        review_step = next(
            step for step in action["runs"]["steps"]
            if "ai_pr_review.py" in step.get("run", "")
        )
        for preflight_id in ("direct_models",):
            self.assertEqual(
                review_step["env"]["DIRECT_REVIEW_MODEL"],
                "${{ steps." + preflight_id + ".outputs.selected_model }}",
            )
            self.assertEqual(
                review_step["env"]["DIRECT_REVIEW_PROVIDER"],
                "${{ steps." + preflight_id + ".outputs.selected_provider }}",
            )
            self.assertEqual(
                review_step["env"]["DIRECT_REVIEW_FALLBACK_PROVIDER"],
                "${{ steps." + preflight_id + ".outputs.secondary_provider }}",
            )
            self.assertEqual(
                review_step["env"]["DIRECT_REVIEW_MODEL_MODE"],
                "${{ steps." + preflight_id + ".outputs.selected_mode }}",
            )
            self.assertEqual(
                review_step["env"].get("DIRECT_REVIEW_PRIMARY_MODEL"),
                "${{ steps." + preflight_id + ".outputs.primary_model }}",
            )

        claude_steps = {step.get("id"): step for job in automatic["jobs"].values() if "steps" in job for step in job["steps"]}
        # Preflight failures allow diagnostic publication and fallback checks;
        # the final Claude completion gate still fails without a valid review.
        self.assertIn("continue-on-error", claude_steps["claude_models"])
        for step_id in ("claude_review_primary", "claude_review_primary_retry"):
            self.assertIn("steps.claude_models.outputs.primary_ready == 'true'", claude_steps[step_id]["if"])
        self.assertIn("steps.claude_models.outputs.fallback_ready == 'true'", claude_steps["claude_review_fallback"]["if"])
        self.assertNotIn("outputs.primary_ready", claude_steps["claude_review_fallback"]["if"])
        self.assertIn("claude_review_fallback_retry", claude_steps)
        self.assertIn("steps.claude_models.outputs.fallback_ready == 'true'", claude_steps["claude_review_fallback_retry"]["if"])
        self.assertIn("steps.extract_claude_review_fallback.outcome != 'success'", claude_steps["claude_review_fallback_retry"]["if"])
        self.assertIn(
            "steps.claude_review_fallback_retry.outputs.execution_file != ''",
            claude_steps["extract_claude_review_fallback_retry"]["if"],
        )
        unavailable = next(step for step in claude_steps.values() if step.get("id") == "report_claude_review_unavailable")
        self.assertIn("::warning::", unavailable["run"])
        self.assertIn("GITHUB_STEP_SUMMARY", unavailable["run"])
        self.assertNotIn("exit 1", unavailable["run"])
        # A GITHUB_STEP_SUMMARY-only report left the pull request with no signal
        # that one of three reviewers never ran. The step must also publish the
        # unavailability on the PR, deduplicated per run and best-effort.
        self.assertIn("claude-pr-review-unavailable", unavailable["run"])
        self.assertIn("issues/${PR_NUMBER}/comments", unavailable["run"])
        self.assertIn("gh api -X POST", unavailable["run"])
        self.assertIn("already published for run", unavailable["run"])
        # An event-derived value must reach the shell as an env var, never as an
        # interpolation inside the script body, and it must carry the real event
        # value — a hardcoded or stale export would pass a presence-only check.
        expected_env = {
            "PR_NUMBER": "${{ github.event.pull_request.number }}",
            "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
            "REVIEW_RUN_ID": "${{ github.run_id }}",
        }
        for name, expression in expected_env.items():
            self.assertEqual(unavailable["env"][name], expression)
            self.assertNotIn(expression, unavailable["run"])
        self.assertEqual(unavailable["env"]["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}")
        chunk_report = claude_steps["report_claude_review_unavailable"]
        self.assertIn("env.CLAUDE_REVIEW_MODEL", chunk_report["env"]["PRIMARY_MODEL"])
        self.assertIn("env.CLAUDE_REVIEW_FALLBACK_MODEL", chunk_report["env"]["FALLBACK_MODEL"])

        manual_summary = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("name") == "Summarize manual review"
        )
        for label in (
            "Requested provider/model", "Effective provider/model", "Requested publication",
            "Request ID", "Scope:",
        ):
            self.assertIn(label, manual_summary["run"])
        self.assertEqual(
            manual_summary["env"]["SELECTED_PROVIDER"],
            "${{ steps.ai_review.outputs.selected_provider }}",
        )
        self.assertEqual(
            manual_summary["env"]["SELECTED_MODEL"],
            "${{ steps.ai_review.outputs.selected_model }}",
        )
        package_report = next(
            step for job in manual["jobs"].values() for step in job["steps"]
            if step.get("name") == "Package the review report for the caller"
        )
        self.assertEqual(
            package_report["env"]["SELECTED_PROVIDER"],
            "${{ steps.ai_review.outputs.selected_provider }}",
        )
        self.assertEqual(
            package_report["env"]["SELECTED_MODEL"],
            "${{ steps.ai_review.outputs.selected_model }}",
        )
        self.assertIn('--arg provider "${SELECTED_PROVIDER}"', package_report["run"])
        self.assertIn('--arg model "${SELECTED_MODEL}"', package_report["run"])
        self.assertIn('--arg effective_provider "${SELECTED_PROVIDER}"', package_report["run"])
        self.assertIn('--arg effective_model "${SELECTED_MODEL}"', package_report["run"])

    def test_manual_context_runs_after_the_requested_target_checkout(self):
        root = Path(__file__).resolve().parents[2]
        manual = yaml.load(
            (root / ".github/workflows/manual-ai-review.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        steps = manual["jobs"]["review"]["steps"]
        target_checkout = next(step for step in steps if step.get("id") == "target_ref_checkout")
        context = next(step for step in steps if step.get("id") == "context")
        self.assertLess(steps.index(target_checkout), steps.index(context))

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            target = workspace / "target"
            subprocess.run(["git", "init", "-q", "-b", "main", str(target)], check=True)
            subprocess.run(["git", "-C", str(target), "config", "user.name", "Workflow test"], check=True)
            subprocess.run(["git", "-C", str(target), "config", "user.email", "workflow-test@example.invalid"], check=True)
            (target / "tracked.txt").write_text("review target\n")
            subprocess.run(["git", "-C", str(target), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(target), "commit", "-q", "-m", "fixture"], check=True)

            output = workspace / "github-output"
            env = {
                **os.environ,
                "BASE_REF": "main",
                "GH_TOKEN": "test-token",
                "PUBLISH_MODE": "auto",
                "REVIEW_SCOPE": "full_branch",
                "TARGET_REF": "main",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_REPOSITORY": "owner/repo",
            }
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", "gh() { printf '%s\\n' '[]'; }\n" + context["run"]],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(outputs["head_sha"], subprocess.check_output(
                ["git", "-C", str(target), "rev-parse", "HEAD"], text=True
            ).strip())
            self.assertEqual(outputs["publish_target"], "check_run")

    def test_draft_creation_requires_matching_remote_branches(self):
        workflow = Path(__file__).parents[1] / "workflows/manual-ai-review.yml"
        steps = yaml.safe_load(workflow.read_text())["jobs"]["review"]["steps"]
        script = next(step["run"] for step in steps if step.get("id") == "context")
        fake_gh = """
        gh() {
          if [[ "$*" == *" --method POST "* ]]; then
            echo "$*" > post
            echo 42
          else
            echo '[]'
          fi
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=workspace, text=True).strip()

            git("init", "-q", "-b", "feature/test", "target")
            for name in ("main", "feature/test"):
                git("-C", "target", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", name, "--allow-empty", "--no-gpg-sign")
                git("-C", "target", "update-ref", f"refs/remotes/origin/{name}", "HEAD")
            git("-C", "target", "tag", "release")
            sha = git("-C", "target", "rev-parse", "HEAD")
            post = workspace / "post"
            for head, base in ((sha, "main"), ("release", "main"), ("feature/test", "release"),
                               ("main", "feature/test"), ("feature/test", "main")):
                with self.subTest(head=head, base=base):
                    post.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["bash", "-c", fake_gh + script], cwd=workspace, capture_output=True, text=True,
                        env=dict(os.environ, TARGET_REF=head, BASE_REF=base, PUBLISH_MODE="draft_pr",
                                 REVIEW_SCOPE="last_commit", GITHUB_REPOSITORY="owner/repo",
                                 GITHUB_OUTPUT=str(workspace / "output")), timeout=10,
                    )
                    if (head, base) == ("feature/test", "main"):
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn("-f head=feature/test -f base=main", post.read_text())
                    else:
                        self.assertFalse(post.exists())
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("branch", result.stdout)

    def test_claude_review_has_a_bounded_turn_and_wall_clock_budget(self):
        root = Path(__file__).resolve().parents[2]
        workflow = yaml.load(
            (root / ".github/workflows/pr-ai-review.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        job = workflow["jobs"]["claude-code-plugin-review"]
        self.assertEqual(job["timeout-minutes"], "55")
        env = job["env"]
        # PR #118 lost both SDK records when GitHub killed the actions.
        # Model a stream that stalls just after headers, including SDK retries.
        idle_ms = int(env.get("CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS", "300000"))
        retries = int(env.get("CLAUDE_CODE_MAX_RETRIES", "10"))
        self.assertGreaterEqual(idle_ms, 10000)
        self.assertGreaterEqual(retries, 0)
        stall_ms = (int(env["API_TIMEOUT_MS"]) + idle_ms) * (1 + retries)
        action_steps = [
            step for step in job["steps"]
            if "anthropics/claude-code-action@" in step.get("uses", "")
        ]
        self.assertEqual(len(action_steps), 6)
        for step in action_steps:
            with self.subTest(step=step["id"]):
                finalization = step['id'].endswith('_finalize')
                args = step["with"]["claude_args"]
                if finalization:
                    self.assertIn("--max-turns 3", args)
                else:
                    deadline = int(step["timeout-minutes"]) * 60
                    self.assertLess(stall_ms, deadline * 1000)
                    # A slow session averaging 30 s/turn should reach the SDK
                    # turn limit while it can still save evidence for --resume.
                    turns = int(env["CLAUDE_REVIEW_FULL_TURNS"])
                    self.assertGreater(turns, 0)
                    self.assertLess(turns * 30, deadline)
                    self.assertIn("--max-turns ${{ env.CLAUDE_REVIEW_FULL_TURNS }}", args)
                self.assertLessEqual(int(step['timeout-minutes']), 2 if finalization else 10)
                self.assertEqual(
                    step["with"]["show_full_output"],
                    "${{ vars.CLAUDE_REVIEW_DEBUG == 'true' }}",
                )

    def test_job_timeouts_fit_two_model_probes_and_the_default_review_budget(self):
        root = Path(__file__).resolve().parents[2]
        probe_budget = 4 * ai_review_preflight.REQUEST_TIMEOUT_SECONDS + 15 + 30 + 45
        for name in ("pr-ai-review.yml", "manual-ai-review.yml"):
            workflow = yaml.load((root / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
            for job in workflow["jobs"].values():
                if "steps" not in job:
                    continue
                review_steps = [step for step in job["steps"] if "ai_pr_review.py" in step.get("run", "")]
                if not review_steps:
                    continue
                budget = review_steps[0]["env"].get("OLLAMA_REVIEW_BUDGET_SECONDS", workflow.get("env", {}).get("OLLAMA_REVIEW_BUDGET_SECONDS"))
                default_budget = int(re.search(r"\|\| '(\d+)'", budget).group(1))
                with self.subTest(workflow=name):
                    self.assertGreaterEqual(int(job["timeout-minutes"]) * 60, default_budget + 2 * probe_budget + 300)

    def test_model_selection_ignores_retired_alias_for_every_provider(self):
        for provider in ("ollama-cloud", "nvidia", "openrouter", "nous"):
            for selected_model, expected in ((None, ai_review_preflight.MODEL), ("vendor/chosen-model", "vendor/chosen-model")):
                environment = {"DIRECT_REVIEW_PROVIDER": provider, "OLLAMA_REVIEW_MODEL": "stale/model"}
                if selected_model is not None:
                    environment["DIRECT_REVIEW_MODEL"] = selected_model
                with self.subTest(provider=provider, selected_model=selected_model), mock.patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(ai_review_preflight.configured_model(), expected)

    def test_probe_rejects_non_positive_attempt_and_timeout_overrides(self):
        for keyword in ("attempts_override", "timeout_override"):
            with self.subTest(keyword=keyword):
                with self.assertRaisesRegex(ValueError, f"{keyword} must be positive"):
                    ai_review_preflight.probe("test-key", "json", **{keyword: 0})


class NousReviewTest(unittest.TestCase):
    def test_free_nous_chat_probe_and_completion_send_anonymous_user_tag(self):
        body = {"model": "vendor/model:free"}
        request = ai_review_preflight._probe_request("fixture", "json", "nous", body["model"])
        for payload in (json.loads(request.data), ai_review_preflight.completion_payload(body, "nous")):
            self.assertEqual(payload.get("tags"), ["user=ci-review"])
        self.assertNotIn("tags", body)
        for provider in ("openrouter", "ollama-cloud", "nvidia"):
            request = ai_review_preflight._probe_request("fixture", "json", provider, body["model"])
            self.assertNotIn("tags", json.loads(request.data))
            self.assertNotIn("tags", ai_review_preflight.completion_payload(body, provider))

    def test_claude_smoke_prompt_supplies_an_unambiguous_valid_example(self):
        request = ai_review_preflight._probe_request('fixture-key', 'claude', 'nous', 'fixture/model')
        prompt = json.loads(request.data)['messages'][0]['content']
        document = json.loads(prompt[prompt.index('{'):prompt.rindex('}') + 1])
        self.assertTrue(document['summary'].strip())
        self.assertEqual(document['findings'], [])
        self.assertEqual(document['thread_verdicts'], [])

    def test_provider_uses_only_the_nous_key_and_preserves_model_ids(self):
        for provider in ("nous", "nous-portal", "nous-api"):
            with self.subTest(provider=provider), mock.patch.dict(os.environ, {
                "DIRECT_REVIEW_PROVIDER": provider, "NOUS_API_KEY": "nous-test-key",
                "OLLAMA_API_KEY": "wrong-key", "NVIDIA_API_KEY": "wrong-key",
                "DIRECT_REVIEW_MODEL": "vendor/chosen-model",
                "DIRECT_REVIEW_FALLBACK_MODEL": "vendor/backup-model",
            }, clear=True):
                self.assertEqual(ai_review_preflight.provider_config(), (
                    "nous", "nous-test-key", "https://inference-api.nousresearch.com/v1/chat/completions",
                ))
                self.assertEqual(ai_review_preflight.configured_model(), "vendor/chosen-model")
                self.assertEqual(ai_review_preflight.configured_fallback_model(), "vendor/backup-model")

    def test_missing_nous_key_fails_before_network_even_with_other_keys(self):
        with mock.patch.dict(os.environ, {
            "DIRECT_REVIEW_PROVIDER": "nous", "OLLAMA_API_KEY": "wrong-key",
        }, clear=True), mock.patch.object(ai_review_preflight, "probe") as probe:
            with self.assertRaisesRegex(RuntimeError, "NOUS_API_KEY"):
                ai_review_preflight.main(["--probe", "json"])
            probe.assert_not_called()

    def test_json_and_tool_probes_authenticate_on_the_correct_endpoints(self):
        for kind, endpoint, result in (
            ("json", "chat/completions", {"choices": [{"message": {"content": '{"status":"ok"}'}}]}),
            ("tools", "messages", {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}),
        ):
            response = mock.MagicMock()
            response.__enter__.return_value = io.StringIO(json.dumps(result))
            with self.subTest(kind=kind), mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                ai_review_preflight.urllib.request, "urlopen", return_value=response,
            ) as request:
                ai_review_preflight.probe("nous-test-key", kind, "nous", "vendor/chosen-model")
            sent = request.call_args.args[0]
            self.assertEqual(sent.full_url, f"https://inference-api.nousresearch.com/v1/{endpoint}")
            self.assertEqual(sent.get_header("Authorization"), "Bearer nous-test-key")
            payload = json.loads(sent.data)
            self.assertEqual(payload["model"], "vendor/chosen-model")
            if kind == "tools":
                self.assertEqual(sent.get_header("Anthropic-version"), "2023-06-01")
                self.assertEqual(payload["tool_choice"], {"type": "tool", "name": "review_model_preflight"})
                self.assertEqual(payload["tools"][0]["input_schema"]["required"], ["status"])

    def test_tool_probe_uses_the_same_custom_base_as_claude_action(self):
        with mock.patch.dict(os.environ, {"CLAUDE_REVIEW_BASE_URL": "https://gateway.example/anthropic/"}):
            request = ai_review_preflight._probe_request("test-key", "tools", "nous", "vendor/model")
            self.assertEqual(request.full_url, "https://gateway.example/anthropic/v1/messages")

    def test_claude_smoke_probe_checks_tools_and_review_json_contract(self):
        tool = {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}
        structured = {"content": [{"type": "text", "text": '{"summary":"ok","findings":[],"thread_verdicts":[]}'}]}
        replies = []
        for data in (tool, structured):
            response = mock.MagicMock()
            response.__enter__.return_value = io.StringIO(json.dumps(data))
            replies.append(response)
        with mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=replies) as request:
            ai_review_preflight.probe("test-key", "claude", "openrouter", "vendor/model")
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(call.args[0].full_url == "https://openrouter.ai/api/v1/messages" for call in request.call_args_list))

    def test_claude_probe_accepts_the_same_wrapped_contract_as_publication(self):
        document = '{"summary":"ok","findings":[],"thread_verdicts":[]}'
        for text in (document, '```json\n' + document + '\n```', 'Review result:\n' + document):
            with self.subTest(text=text):
                response = {'content': [{'type': 'text', 'text': text}]}
                self.assertTrue(ai_review_preflight._probe_response_valid(response, 'claude'))

    def test_claude_probe_retries_one_invalid_contract_without_repeating_tool_probe(self):
        tool = {'content': [{'type': 'tool_use', 'name': 'review_model_preflight', 'input': {'status': 'ok'}}]}
        invalid = {'content': [{'type': 'text', 'text': '{"summary":"unfinished"}'}]}
        valid = {'content': [{'type': 'text', 'text': '{"summary":"ok","findings":[],"thread_verdicts":[]}'}]}
        with (
            mock.patch.object(ai_review_preflight, '_read_probe_response', side_effect=[tool, invalid, valid]) as request,
            mock.patch.object(ai_review_preflight.time, 'sleep') as sleep,
        ):
            ai_review_preflight.probe('fixture-key', 'claude', 'nous', 'fixture/model:free')
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[2] for call in request.call_args_list], ['tools', 'claude', 'claude'])
        self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 1)

    def test_claude_probe_rejects_invalid_contracts_and_truncated_output(self):
        for document in (
            {'summary': '', 'findings': [], 'thread_verdicts': []},
            {'summary': 'ok', 'findings': [], 'thread_verdicts': [], 'unexpected': True},
            {'summary': 'ok', 'findings': [{}], 'thread_verdicts': []},
        ):
            with self.subTest(document=document):
                self.assertFalse(ai_review_preflight._probe_response_valid(
                    {'content': [{'type': 'text', 'text': json.dumps(document)}]}, 'claude'))
        truncated = {'stop_reason': 'max_tokens', 'content': [{'type': 'text', 'text':
            '{"summary":"ok","findings":[],"thread_verdicts":[]}'}]}
        self.assertFalse(ai_review_preflight._probe_response_valid(truncated, 'claude'))

    def test_claude_probe_classifies_missing_text_and_unexpected_items(self):
        self.assertEqual(ai_review_preflight._claude_probe_failure(None), 'invalid_messages_envelope')
        self.assertEqual(ai_review_preflight._claude_probe_failure({'content': {}}), 'invalid_messages_envelope')
        for blocks in ([], [{'type': 'thinking', 'thinking': 'private'}], [{'type': 'text', 'text': None}]):
            with self.subTest(blocks=blocks):
                self.assertEqual(ai_review_preflight._claude_probe_failure({'content': blocks}), 'missing_text')
        document = {'summary': 'ok', 'findings': [], 'thread_verdicts': [
            {'thread_id': 'fixture', 'verdict': 'needs_human', 'reason': 'No real review was requested.'},
        ]}
        self.assertEqual(ai_review_preflight._claude_probe_failure(
            {'content': [{'type': 'text', 'text': json.dumps(document)}]}), 'unexpected_review_items')

    def test_claude_contract_retries_share_budget_with_transport_and_do_not_log_content(self):
        invalid = {'content': [{'type': 'text', 'text': 'private provider response'}]}
        request = ai_review_preflight._probe_request('fixture-key', 'claude', 'nous', 'fixture/model:free')
        for first, delay in ((invalid, 1), (urllib.error.URLError('private transport error'), 15)):
            log = io.StringIO()
            with (
                self.subTest(first=type(first).__name__),
                mock.patch.object(ai_review_preflight, '_read_probe_response', side_effect=[first, invalid]) as read,
                mock.patch.object(ai_review_preflight.time, 'sleep') as sleep,
                mock.patch('sys.stderr', log),
            ):
                with self.assertRaisesRegex(RuntimeError, 'invalid_review_json') as error:
                    ai_review_preflight._request_probe_response(request, 2, 90, 'nous', 'fixture/model:free', 'claude')
                self.assertEqual(read.call_count, 2)
                sleep.assert_called_once_with(delay)
                self.assertNotIn('private', log.getvalue() + str(error.exception))

    def test_claude_smoke_probe_rejects_non_contract_json(self):
        tool = {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}
        invalid = {"content": [{"type": "text", "text": '{"summary":"ok"}'}]}
        replies = []
        for data in (tool, invalid, invalid):
            response = mock.MagicMock()
            response.__enter__.return_value = io.StringIO(json.dumps(data))
            replies.append(response)
        with (
            mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=replies),
            mock.patch.object(ai_review_preflight.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "claude probe"):
                ai_review_preflight.probe("test-key", "claude", "openrouter", "vendor/model")

    def test_claude_smoke_probe_rejects_malformed_json(self):
        tool = {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]}
        malformed = {"content": [{"type": "text", "text": '{"summary":'}]}
        replies = []
        for data in (tool, malformed, malformed):
            response = mock.MagicMock()
            response.__enter__.return_value = io.StringIO(json.dumps(data))
            replies.append(response)
        with (
            mock.patch.object(ai_review_preflight.urllib.request, "urlopen", side_effect=replies),
            mock.patch.object(ai_review_preflight.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "claude probe"):
                ai_review_preflight.probe("test-key", "claude", "openrouter", "vendor/model")

    def test_nous_payload_respects_api_limit_without_mutating_request(self):
        source = {
            "model": "vendor/model", "max_tokens": 32768,
            "messages": [{"role": "system", "content": "required schema"}],
            "reasoning": {}, "response_format": {}, "plugins": [], "provider": {},
        }
        payload = ai_review_preflight.completion_payload(source, provider="nous")
        self.assertEqual(payload, {
            "model": "vendor/model", "max_tokens": 32000, "messages": source["messages"],
            "reasoning": {},
        })
        self.assertEqual(source["max_tokens"], 32768)
        self.assertEqual(ai_review_preflight.completion_payload({"max_tokens": 4096}, provider="nous"), {"max_tokens": 4096})

    def test_nous_is_wired_through_github_claude_manual_and_azure(self):
        root = Path(__file__).resolve().parents[2]
        automatic = yaml.load((root / ".github/workflows/pr-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        manual = yaml.load((root / ".github/workflows/manual-ai-review.yml").read_text(), Loader=yaml.BaseLoader)
        azure = yaml.load((root / "azure-ci/azure-ai-code-review.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertIn("nous", manual["on"]["workflow_dispatch"]["inputs"]["provider"]["options"])
        provider = next(p for p in azure["parameters"] if p["name"] == "provider")
        self.assertIn("nous", provider["values"])
        for workflow in (automatic, manual):
            for job in workflow["jobs"].values():
                if "steps" not in job:
                    continue
                for step in job["steps"]:
                    if any(name in step.get("run", "") for name in ("ai_pr_review.py", "ai_review_preflight.py")):
                        self.assertEqual(step["env"]["NOUS_API_KEY"], "${{ secrets.NOUS_API_KEY }}")
                    if "anthropics/claude-code-action@" in step.get("uses", ""):
                        step_id = step.get("id", "")
                        if step_id.startswith("claude_review_fallback"):
                            self.assertEqual(step["env"]["ANTHROPIC_BASE_URL"], "${{ steps.claude_models.outputs.secondary_anthropic_base_url }}")
                        else:
                            self.assertEqual(step["env"]["ANTHROPIC_BASE_URL"], "${{ steps.claude_models.outputs.anthropic_base_url }}")
                        self.assertIn("NOUS_API_KEY", step["with"]["anthropic_api_key"])
                        self.assertEqual(step["with"]["anthropic_api_key"], step["env"]["ANTHROPIC_AUTH_TOKEN"])
        claude_preflight = next(
            step for step in automatic["jobs"]["claude-code-plugin-review"]["steps"]
            if "ai_review_preflight.py" in step.get("run", "")
        )
        self.assertIn("--probe claude", claude_preflight["run"])
        self.assertEqual(claude_preflight["env"]["CLAUDE_REVIEW_BASE_URL"], "${{ env.CLAUDE_REVIEW_BASE_URL }}")
        # The direct-api-review job uses the composite action; verify NOUS_API_KEY there too.
        direct_action = yaml.safe_load((root / ".github/actions/ai-direct-review/action.yml").read_text())
        direct_review = next(step for step in direct_action["runs"]["steps"] if "ai_pr_review.py" in step.get("run", ""))
        self.assertEqual(direct_review["env"]["NOUS_API_KEY"], "${{ inputs.nous_api_key }}")

    def test_azure_review_summary_explains_the_cross_platform_flow(self):
        root = Path(__file__).resolve().parents[2]
        launcher = (root / "azure-ci/azure-ai-code-review.yml").read_text()

        self.assertIn("## Azure DevOps → GitHub AI review", launcher)
        self.assertIn("Azure DevOps started this review; GitHub Actions executed it", launcher)
        self.assertIn("Published review", launcher)
        self.assertIn("No new actionable findings", launcher)
        self.assertNotIn("Review-report artifact", launcher)
        self.assertNotIn("${run_url}/artifacts", launcher)
        # The GitHub REST endpoint and Azure artifact upload are still needed.
        self.assertIn("${api}/actions/runs/${run_id}/artifacts", launcher)
        self.assertIn("##vso[artifact.upload", launcher)

    def test_azure_launcher_runs_repository_tests_before_dispatch(self):
        root = Path(__file__).resolve().parents[2]
        pipeline = yaml.load(
            (root / "azure-ci/azure-ai-code-review.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(pipeline["trigger"], "none")
        self.assertEqual(pipeline["pr"], "none")
        jobs = {job["job"]: job for job in pipeline["jobs"]}

        validation = jobs["ValidateReviewPipeline"]
        self.assertTrue(any(step.get("checkout") == "self" for step in validation["steps"]))
        self.assertTrue(any(
            step.get("template") == "azure-templates/validate-trusted-branch.yml"
            for step in validation["steps"]
        ))
        test_step = next(
            step for step in validation["steps"]
            if "unittest discover -s .github/scripts" in step.get("bash", "")
        )
        self.assertEqual(test_step["workingDirectory"], "$(Build.SourcesDirectory)")
        self.assertEqual(jobs["RequestReview"]["dependsOn"], "ValidateReviewPipeline")
        self.assertEqual(jobs["RequestReview"]["condition"], "succeeded()")

    def test_azure_trusted_branch_gate_reports_actual_run_context(self):
        root = Path(__file__).resolve().parents[2]
        template = yaml.load(
            (root / "azure-ci/azure-templates/validate-trusted-branch.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        step = template["steps"][0]
        self.assertEqual(step["env"]["PIPELINE_DEFINITION_REF"], "$(Build.SourceBranch)")
        self.assertEqual(step["env"]["BUILD_REASON"], "$(Build.Reason)")
        for branch, reason, expected_status in (
            ("refs/heads/main", "Manual", 0),
            ("refs/heads/feature/review", "Manual", 1),
            ("refs/pull/64/merge", "PullRequest", 1),
        ):
            with self.subTest(branch=branch):
                result = subprocess.run(
                    ["bash", "-c", step["bash"]], capture_output=True, text=True,
                    env={**os.environ, "PIPELINE_DEFINITION_REF": branch,
                         "BUILD_REASON": reason, "ERROR_MESSAGE": "Use main"},
                )
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                if expected_status:
                    self.assertIn(branch, result.stdout)
                    self.assertIn(reason, result.stdout)

    def test_github_review_report_has_no_broken_artifacts_page_link(self):
        root = Path(__file__).resolve().parents[2]
        workflow = (root / ".github/workflows/manual-ai-review.yml").read_text()
        self.assertNotIn("Review-report artifact", workflow)
        self.assertNotIn("${run_url}/artifacts", workflow)
        self.assertIn("actions/upload-artifact@", workflow)


if __name__ == "__main__":
    unittest.main()
