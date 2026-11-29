"""Deployment contracts for the cron-backed AI digest."""

import json
from pathlib import Path
import unittest

try:
    from ansible.plugins.filter.core import FilterModule
    from jinja2 import Environment
except ImportError:  # pragma: no cover - full rendering needs Ansible's controller env
    FilterModule = None
    Environment = None

ANSIBLE = Path(__file__).parent
PLAYBOOK = (ANSIBLE / "playbook.yml").read_text()
RUNTIME = (ANSIBLE / "tasks" / "runtime.yml").read_text()
ENV = (ANSIBLE / "templates" / "hermes.env.j2").read_text()


class DigestDeployTests(unittest.TestCase):
    def test_cron_research_engine_uses_pinned_checkout(self):
        import yaml
        config = yaml.safe_load((ANSIBLE.parent / "config/vps-defaults.yml").read_text())
        engine = config["vps_external_skills"]["last30days"]
        self.assertRegex(engine["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(engine["repository"], "https://github.com/mvanhorn/last30days-skill.git")
        self.assertIn('version: "{{ vps_external_skills.last30days.revision }}"', RUNTIME)
        self.assertIn("AI_DIGEST_LAST30DAYS_SCRIPT=", ENV)

    def test_repository_skills_are_copied_and_existing_paths_preserved(self):
        self.assertIn('- --include=/skills/\n', PLAYBOOK)
        self.assertIn('- --include=/skills/**\n', PLAYBOOK)
        self.assertIn('- --exclude=/skills/__pycache__\n', PLAYBOOK)
        self.assertIn('- --exclude=/skills/**/__pycache__\n', PLAYBOOK)
        self.assertEqual(PLAYBOOK.count("rsync_opts:"), 1)
        for pattern in (".env", ".env.*", ".envrc", "dotenv", "env", "env.*",
                        "*.secret", "*.key", "*.pem", "credentials.yml",
                        "credentials.yaml", "vault.yml", "vault.yaml", "id_rsa",
                        "id_ed25519", "*.p12", "*.pfx", ".netrc", "node_modules"):
            for prefix in ('/skills/', '/skills/**/'):
                self.assertIn(f"- --exclude={prefix}{pattern}\n", PLAYBOOK)
        self.assertIn("hermes_bundle_dir ~ '/skills'", RUNTIME)
        self.assertIn("hermes_existing_config.get('skills', {}).get('external_dirs', [])", RUNTIME)

    def test_paths_follow_existing_identity_without_managing_cron_jobs(self):
        self.assertIn("hermes_home ~ '/ops/news'", ENV)
        self.assertIn("hermes_workspace ~ '/digests'", ENV)
        self.assertIn("hermes_bundle_dir ~ '/skills/ai_digest'", ENV)
        self.assertIn("hermes_searxng_url", ENV)
        self.assertNotIn("Ensure the repository-owned AI digest cron job", RUNTIME)

    def test_digest_search_url_is_rendered_once_when_configured(self):
        self.assertIn("AI_DIGEST_SEARCH_URL", ENV)
        self.assertEqual(ENV.count("AI_DIGEST_SEARCH_URL={{"), 2)
        runtime = (ANSIBLE / "tasks" / "runtime.yml").read_text()
        self.assertIn('owner: "{{ hermes_user }}"', runtime)
        self.assertIn('group: "{{ hermes_user }}"', runtime)
        self.assertIn('mode: "0600"', runtime)
        if Environment is None:
            self.skipTest("Ansible controller dependencies are not installed")
        template = Environment()
        template.filters.update(FilterModule().filters())
        rendered = template.from_string(ENV).render(
            hermes_secret_env={}, hermes_home="/home/hermes",
            hermes_workspace="/home/hermes/workspace", hermes_bundle_dir="/opt/hermes",
            hermes_searxng_url="https://search.example.test",
            vps_browser={"launch_args": ""},
            vps_deploy={"features": {"workspace_ui": False, "host_admin": False, "searxng": False}},
        )
        values = [line.partition("=")[2] for line in rendered.splitlines()
                  if line.startswith("AI_DIGEST_SEARCH_URL=")]
        self.assertEqual(len(values), 1)
        self.assertEqual(json.loads(values[0]), "https://search.example.test")

    def test_digest_uses_private_managed_searxng_without_changing_hermes_search(self):
        if Environment is None:
            self.skipTest("Ansible controller dependencies are not installed")
        template = Environment()
        template.filters.update(FilterModule().filters())
        rendered = template.from_string(ENV).render(
            hermes_secret_env={}, hermes_home="/home/hermes",
            hermes_workspace="/home/hermes/workspace", hermes_bundle_dir="/opt/hermes",
            hermes_searxng_url="", vps_browser={"launch_args": ""},
            vps_deploy={"features": {"workspace_ui": False, "host_admin": True, "searxng": True}},
            vps_searxng={"enabled": True, "host_port": 8888},
        )
        values = [line.partition("=")[2] for line in rendered.splitlines()
                  if line.startswith("AI_DIGEST_SEARCH_URL=")]
        self.assertEqual([json.loads(value) for value in values], ["http://127.0.0.1:8888"])
        self.assertFalse(any(line.startswith("SEARXNG_URL=") for line in rendered.splitlines()))

    def test_digest_paths_are_json_quoted_for_env_file(self):
        if Environment is None:
            self.skipTest("Ansible controller dependencies are not installed")
        template = Environment()
        template.filters.update(FilterModule().filters())
        rendered = template.from_string(ENV).render(
            hermes_secret_env={}, hermes_home="/home/hermes user",
            hermes_workspace="/home/hermes user/workspace",
            hermes_bundle_dir="/opt/hermes bundle", hermes_searxng_url="",
            vps_browser={"launch_args": ""},
            vps_deploy={"features": {"workspace_ui": False, "host_admin": False, "searxng": False}},
        )
        values = {key: json.loads(line.partition("=")[2])
                  for line in rendered.splitlines()
                  for key in ("AI_DIGEST_STATE_DIR", "AI_DIGEST_OUTPUT_DIR", "AI_DIGEST_SKILL_DIR")
                  if line.startswith(f"{key}=")}
        self.assertEqual(values, {
            "AI_DIGEST_STATE_DIR": "/home/hermes user/ops/news",
            "AI_DIGEST_OUTPUT_DIR": "/home/hermes user/workspace/digests",
            "AI_DIGEST_SKILL_DIR": "/opt/hermes bundle/skills/ai_digest",
        })


if __name__ == "__main__":
    unittest.main()
