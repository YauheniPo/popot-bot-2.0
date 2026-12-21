"""Exercise the mirror workflow without contacting Azure DevOps."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class MirrorToAdoTests(unittest.TestCase):
    def setUp(self):
        workflow = Path(__file__).parents[1] / "workflows/mirror-to-ado.yml"
        self.workflow = yaml.safe_load(workflow.read_text())
        self.steps = self.workflow["jobs"]["mirror"]["steps"]
        self.script = self.steps[-1]["run"]

    def test_queued_runs_mirror_current_main_serially(self):
        concurrency = self.workflow["concurrency"]
        self.assertTrue(concurrency["group"])
        self.assertNotIn("${{", concurrency["group"])
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(self.steps[0]["with"]["ref"], "refs/heads/main")

    def test_retry_only_one_concurrent_update(self):
        conflict = "! [remote rejected] main -> main (TF401028: The reference has already been updated)"
        probe = r"""
        sleep() { :; }
        git() {
          while [[ "$1" == -c ]]; do shift 2; done
          [[ "$1" == push && "$3" == main && "$#" == 3 ]] || return 2
          local error="$FIRST_ERROR"
          if [[ -f pushes ]]; then error="$SECOND_ERROR"; fi
          echo push >> pushes
          if [[ -n "$error" ]]; then echo "$error" >&2; return 1; fi
        }
        """
        for first, second, pushes in (
            (conflict, "", 2),
            (conflict, conflict, 2),
            (conflict, "authentication failed", 2),
            ("authentication failed", "", 1),
            ("non-fast-forward", "", 1),
            ("", "", 1),
        ):
            with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    ["bash", "-ec", probe + self.script], cwd=directory, text=True, capture_output=True,
                    env=dict(PATH=os.environ["PATH"], FIRST_ERROR=first, SECOND_ERROR=second), timeout=5,
                )
                final_error = second if pushes == 2 else first
                self.assertEqual(result.returncode, 1 if final_error else 0, result.stderr)
                if final_error:
                    self.assertIn(final_error, result.stdout + result.stderr)
                self.assertEqual((Path(directory) / "pushes").read_text().splitlines(), ["push"] * pushes)

    def test_only_the_mirror_push_has_an_azure_helper(self):
        # Replace the push with a local lookup using the same Git options.
        probe = r"""
        git() {
          local opts=()
          while [[ "$1" == -c ]]; do opts+=("$1" "$2"); shift 2; done
          if [[ "$1" == push ]]; then
            if printf 'url=https://other.invalid/repo\n\n' |
                command git "${opts[@]}" credential fill >/dev/null 2>&1; then
              echo "Unexpected credentials for another host" >&2
              return 1
            fi
            printf 'url=%s\n\n' "$2" | command git "${opts[@]}" credential fill
          elif [[ "$1" == config ]]; then
            command git config "${@:2}"
          else
            return 1
          fi
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                ["bash", "-ec", probe + self.script], cwd=directory, text=True, capture_output=True, timeout=10,
                env=dict(PATH=os.environ["PATH"], HOME=directory, GIT_CONFIG_NOSYSTEM="1",
                         GIT_TERMINAL_PROMPT="0", ADO_PAT="fixture"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("password=fixture", result.stdout.splitlines())
            self.assertFalse((Path(directory) / ".gitconfig").exists())
