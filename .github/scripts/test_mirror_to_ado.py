"""Exercise the Azure DevOps mirror workflow and push helper locally."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

import mirror_to_ado


CONFLICT = "! [remote rejected] main -> main (TF401028: The reference has already been updated)\n"
RETRY_MESSAGE = "Azure main changed during push. Retrying once in 2 seconds."


def completed(returncode: int, output: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout=output)


class MirrorToAdoWorkflowTests(unittest.TestCase):
    def setUp(self):
        workflow = Path(__file__).parents[1] / "workflows/mirror-to-ado.yml"
        self.workflow = yaml.safe_load(workflow.read_text())
        self.steps = self.workflow["jobs"]["mirror"]["steps"]

    def test_queued_runs_mirror_current_main_serially(self):
        concurrency = self.workflow["concurrency"]
        self.assertTrue(concurrency["group"])
        self.assertNotIn("${{", concurrency["group"])
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(self.steps[0]["with"]["ref"], "refs/heads/main")

    def test_workflow_runs_the_tested_mirror_helper_with_the_ado_secret(self):
        push_step = self.steps[-1]
        self.assertEqual(push_step["run"], "python3 .github/scripts/mirror_to_ado.py")
        self.assertEqual(push_step["env"], {
            "ADO_PAT": "${{ secrets.ADO_PAT }}",
            "ADO_USERNAME": "${{ github.repository_owner }}",
        })


class MirrorPushTests(unittest.TestCase):
    def run_main(self, *results):
        with mock.patch.dict(os.environ, {mirror_to_ado.ADO_USERNAME_ENV: "octocat"}), \
             mock.patch.object(mirror_to_ado.subprocess, "run", side_effect=results) as run, \
             mock.patch.object(mirror_to_ado.time, "sleep") as sleep, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            status = mirror_to_ado.main()
        return status, run, sleep, output.getvalue()

    def test_push_command_is_scoped_to_the_ado_mirror(self):
        command = mirror_to_ado.push_command("octocat")
        self.assertEqual(command, [
            "git", "-c", "credential.helper=", "-c", mirror_to_ado.credential_helper("octocat"),
            "push", mirror_to_ado.MIRROR_URL, "main",
        ])
        self.assertTrue(
            mirror_to_ado.credential_helper("octocat").startswith(
                "credential.https://dev.azure.com.helper="
            )
        )

    def test_credential_helper_uses_configured_github_account(self):
        self.assertEqual(
            mirror_to_ado.credential_helper("octocat"),
            'credential.https://dev.azure.com.helper=!f() { echo "username=octocat"; '
            'echo "password=$ADO_PAT"; }; f',
        )

    def test_github_account_comes_from_environment(self):
        for username in ("octocat", "my-org-1", "a", "a" * 39):
            with self.subTest(username=username), \
                 mock.patch.dict(os.environ, {mirror_to_ado.ADO_USERNAME_ENV: username}, clear=True):
                self.assertEqual(mirror_to_ado.ado_username(), username)

    def test_missing_or_invalid_github_username_fails_before_push(self):
        for value in (
            None, "", "bad user", "-leading", "trailing-", "double--hyphen", "user;echo", "a" * 40,
        ):
            env = {} if value is None else {mirror_to_ado.ADO_USERNAME_ENV: value}
            with self.subTest(value=value), mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(mirror_to_ado.subprocess, "run") as run, \
                 contextlib.redirect_stderr(io.StringIO()) as error:
                status = mirror_to_ado.main()
            self.assertEqual(status, mirror_to_ado.CONFIGURATION_EXIT_CODE)
            self.assertEqual(
                error.getvalue().strip(),
                "ADO_USERNAME must be a valid GitHub account login",
            )
            run.assert_not_called()

    def test_credential_helper_rejects_unsafe_username(self):
        with self.assertRaisesRegex(ValueError, "ADO_USERNAME must be a valid GitHub account login"):
            mirror_to_ado.credential_helper('octocat"; echo injected')

    def test_successful_push_prints_output_without_retrying(self):
        status, run, sleep, output = self.run_main(completed(0, "Everything up-to-date\n"))
        self.assertEqual(status, 0)
        self.assertEqual(output, "Everything up-to-date\n")
        run.assert_called_once()
        sleep.assert_not_called()
        args, kwargs = run.call_args
        self.assertEqual(args[0], mirror_to_ado.push_command("octocat"))
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        self.assertIs(kwargs["text"], True)
        self.assertIs(kwargs["check"], False)
        self.assertEqual(kwargs["timeout"], mirror_to_ado.PUSH_TIMEOUT_SECONDS)

    def test_retry_only_one_concurrent_update(self):
        for first, second, pushes in (
            (completed(1, CONFLICT), completed(0, "pushed\n"), 2),
            (completed(1, CONFLICT), completed(1, CONFLICT), 2),
            (completed(1, CONFLICT), completed(1, "authentication failed\n"), 2),
            (completed(1, "authentication failed\n"), None, 1),
            (completed(1, "non-fast-forward\n"), None, 1),
            (completed(0, ""), None, 1),
        ):
            results = [first] if second is None else [first, second]
            with self.subTest(first=first.stdout, second=second.stdout if second else None):
                status, run, sleep, output = self.run_main(*results)
                final = second if pushes == 2 else first
                self.assertEqual(status, final.returncode, output)
                self.assertEqual(run.call_count, pushes)
                self.assertEqual(sleep.call_count, 1 if pushes == 2 else 0)
                self.assertIn(first.stdout, output)
                if pushes == 2:
                    sleep.assert_called_once_with(mirror_to_ado.RETRY_DELAY_SECONDS)
                    self.assertIn(RETRY_MESSAGE, output)
                    self.assertIn(second.stdout, output)

    def test_push_timeout_is_reported_without_retrying(self):
        timeout = subprocess.TimeoutExpired(["git", "push"], mirror_to_ado.PUSH_TIMEOUT_SECONDS)
        status, run, sleep, output = self.run_main(timeout)
        self.assertEqual(status, mirror_to_ado.TIMEOUT_EXIT_CODE)
        self.assertNotEqual(status, 0)
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()
        self.assertIn("timed out", output)

    def test_credential_helper_only_answers_for_the_ado_mirror(self):
        for url, allowed in (
            ("https://other.invalid/repo", False),
            (mirror_to_ado.MIRROR_URL, True),
        ):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    ["git", "-c", "credential.helper=", "-c", mirror_to_ado.credential_helper("octocat"),
                     "credential", "fill"],
                    input=f"url={url}\n\n", cwd=directory, text=True, capture_output=True,
                    env=dict(PATH=os.environ["PATH"], HOME=directory, GIT_CONFIG_NOSYSTEM="1",
                             GIT_TERMINAL_PROMPT="0", ADO_PAT="fixture"),
                    timeout=10, check=False,
                )
                if allowed:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("username=octocat", result.stdout.splitlines())
                    self.assertIn("password=fixture", result.stdout.splitlines())
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("username=octocat", result.stdout)
                    self.assertNotIn("password=fixture", result.stdout)
                self.assertFalse((Path(directory) / ".gitconfig").exists())

    def test_module_entrypoint_propagates_push_status(self):
        for returncode in (0, 1):
            with self.subTest(returncode=returncode), \
                 mock.patch.dict(os.environ, {mirror_to_ado.ADO_USERNAME_ENV: "octocat"}), \
                 mock.patch.object(subprocess, "run", return_value=completed(returncode)), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_info:
                    runpy.run_path(str(mirror_to_ado.__file__), run_name="__main__")
                self.assertEqual(exit_info.exception.code, returncode)


if __name__ == "__main__":
    unittest.main()
