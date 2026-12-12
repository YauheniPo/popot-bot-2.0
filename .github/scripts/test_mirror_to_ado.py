"""Check Git credential scope without contacting Azure DevOps."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class MirrorToAdoTests(unittest.TestCase):
    def test_only_the_mirror_push_has_an_azure_helper(self):
        workflow = Path(__file__).parents[1] / "workflows/mirror-to-ado.yml"
        script = yaml.safe_load(workflow.read_text())["jobs"]["mirror"]["steps"][-1]["run"]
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
                ["bash", "-ec", probe + script], cwd=directory, text=True, capture_output=True, timeout=10,
                env=dict(PATH=os.environ["PATH"], HOME=directory, GIT_CONFIG_NOSYSTEM="1",
                         GIT_TERMINAL_PROMPT="0", ADO_PAT="fixture"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("password=fixture", result.stdout.splitlines())
            self.assertFalse((Path(directory) / ".gitconfig").exists())
