"""Execute real Ansible tasks locally, replacing only VPS-facing commands."""
from copy import deepcopy
import grp
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

import yaml

ANSIBLE = Path(__file__).resolve().parent


def run_play(root, tasks, variables, handlers=None):
    path = root / 'play.yml'
    path.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                    'vars': {'ansible_python_interpreter': sys.executable, **variables},
                                    'tasks': tasks, 'handlers': handlers or []}]))
    return subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(path)],
                          text=True, capture_output=True, timeout=40,
                          env={**os.environ, 'ANSIBLE_CONFIG': str(ANSIBLE / 'ansible.cfg'),
                               'ANSIBLE_INJECT_FACT_VARS': 'false',
                               'ANSIBLE_DISPLAY_TRACEBACK': 'deprecated',
                               'ANSIBLE_FILTER_PLUGINS': str(ANSIBLE / 'filter_plugins')})


@unittest.skipUnless(shutil.which('ansible-playbook'), 'Ansible is required')
class ReconciliationPlaybookTests(unittest.TestCase):
    def test_deployment_preflight_accepts_defaults_and_validates_release_tags(self):
        play = yaml.safe_load((ANSIBLE / 'playbook.yml').read_text())[0]
        validation = next(t for t in play['pre_tasks']
                          if t.get('name', '').startswith('Validate supported operating system'))
        variables = {**yaml.safe_load((ANSIBLE.parent / 'config/vps-defaults.yml').read_text()),
                     **yaml.safe_load((ANSIBLE / 'group_vars/all/vars.yml').read_text()),
                     'ansible_facts': {'system': 'Linux', 'distribution': 'Ubuntu'}}
        cases = [
            ({}, None),
            ({'ansible_facts': {'system': 'Linux', 'distribution': 'Debian'}}, None),
            ({'hermes_release': 'v2026.9.21'}, None),
            ({'hermes_release': 'v1.123.456'}, None),
            *[({'hermes_release': release}, 'hermes_release') for release in
              ('', 'main', '1.2.3', 'v1.2', 'v1.2.3-rc.1', '../v1.2.3', 'v1.2.3\n')],
            ({'hermes_user': 'root'}, 'hermes_user'),
            ({'ansible_facts': {'system': 'Darwin', 'distribution': 'MacOSX'}}, 'system'),
        ]
        for overrides, rejected_field in cases:
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as directory:
                result = run_play(Path(directory), [validation], {**variables, **overrides})
                log = result.stdout + result.stderr
                if rejected_field is None:
                    self.assertEqual(result.returncode, 0, log)
                    self.assertIn('changed=0', result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0, log)
                    self.assertIn('"evaluated_to": false', log)
                    self.assertIn(rejected_field, log)

    def test_mcp_filter_does_not_copy_ansible_plugin_loaders(self):
        with tempfile.TemporaryDirectory() as directory:
            result = run_play(Path(directory), [
                {'ansible.builtin.set_fact': {'configured': "{{ existing | hermes_mcp_stdio_runtime('/srv/hermes') }}"}},
                {'ansible.builtin.assert': {'that': ["configured.mcp_servers.fetch.env.UV_CACHE_DIR == '/srv/hermes/.cache/mcp/uv'"]}},
            ], {'existing': {'mcp_servers': {'fetch': {'command': 'uvx'}}}})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn('PluginLoader with aliases', result.stdout + result.stderr)

    def test_config_repeat_preserves_native_yaml_format_and_repairs_permissions(self):
        source = yaml.safe_load((ANSIBLE / 'tasks/runtime.yml').read_text())
        install = next(t for t in source if t.get('name') == 'Apply the managed Hermes model and voice configuration')
        install = deepcopy(install)
        install['no_log'] = False  # This fixture contains no credentials.
        install['register'] = 'configuration_write'
        # Use the actual local user's group, which need not match their username.
        install['ansible.builtin.copy']['group'] = grp.getgrgid(os.getgid()).gr_name
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.yaml'
            config.write_text('web: {search_backend: searxng}\nwebapp: {custom: keep}\npersonal: {keep: true}\n')
            config.chmod(0o600)
            reads = [
                {'ansible.builtin.stat': {'path': str(config)}, 'register': 'hermes_config_file'},
                {'ansible.builtin.slurp': {'src': str(config)}, 'register': 'hermes_config_contents'},
                {'ansible.builtin.set_fact': {'hermes_existing_config': '{{ hermes_config_contents.content | b64decode | from_yaml }}'}},
            ]
            # Match the production group comparison using a fixture-only group name.
            install['when'][-1] = install['when'][-1].replace(
                'hermes_config_file.stat.gr_name != hermes_user',
                'hermes_config_file.stat.gr_name != fixture_group')
            tasks = reads + [install, {'ansible.builtin.assert': {'that': ['configuration_write.changed']}}]
            tasks += reads + [
                {'ansible.builtin.copy': {'dest': str(config), 'mode': '0600',
                    'content': "# native formatting\n{{ hermes_existing_config | to_json }}\n"}},
            ] + reads + [install, {'ansible.builtin.assert': {'that': [
                'not configuration_write.changed', "hermes_existing_config.web.search_backend == 'searxng'",
                'hermes_existing_config.webapp.enabled',
                "hermes_existing_config.webapp.host == '127.0.0.1'",
                'hermes_existing_config.webapp.port == vps_gateway_webapp.port',
                'hermes_existing_config.webapp.public_url == hermes_webapp_public_url',
                "hermes_existing_config.webapp.custom == 'keep'",
                'hermes_existing_config.personal.keep',
            ]}}]
            tasks += [{'ansible.builtin.file': {'path': str(config), 'mode': '0644'}}] + reads + [install]
            tasks += [{'ansible.builtin.assert': {'that': ['configuration_write.changed']}}]
            variables = {'hermes_home': directory, 'hermes_user': pwd.getpwuid(os.getuid()).pw_name,
                         'fixture_group': grp.getgrgid(os.getgid()).gr_name,
                         'hermes_managed_config': {'model': {'provider': 'fixture', 'default': 'fixture'},
                                                   'web': {'search_backend': 'auto'}},
                         'hermes_external_skill_dirs': [], 'vps_hermes': {'config': {}},
                         'vps_deploy': {'features': {'workspace_ui': False}},
                         'vps_gateway_webapp': {'port': 19120},
                         'hermes_webapp_public_url': 'https://host.example.ts.net:19119',
                         'vps_runtime': {'capabilities': {'searxng_search': {'set': {'web.search_backend': 'searxng'}}}},
                         'hermes_runtime_capabilities': ['searxng_search']}
            result = run_play(root, tasks, variables, [
                {'name': 'restart Hermes gateway', 'ansible.builtin.debug': {'msg': 'restart requested'}}])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def test_failed_webapp_registration_keeps_the_existing_configuration(self):
        source = yaml.safe_load((ANSIBLE / 'tasks/runtime.yml').read_text())
        selected = {'Apply the managed Hermes model and voice configuration',
                    'Register the gateway Webapp separately from the Dashboard'}
        tasks = [task for task in source if task['name'] in selected]
        configure = next(task for task in tasks if task['name'].startswith('Apply '))
        configure['ansible.builtin.copy']['group'] = grp.getgrgid(os.getgid()).gr_name
        initial = 'webapp: {enabled: false}\npersonal: {keep: true}\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.yaml'
            config.write_text(initial)
            config.chmod(0o600)
            cli = root / 'hermes'
            cli.write_text('#!/bin/sh\n'
                           'if [ "$2" = register ]; then\n'
                           '  printf "%s\\n" "You\x27re not logged into Nous Portal." "sensitive-fixture-output"\n'
                           '  exit 1\n'
                           'fi\n'
                           'touch "$(dirname "$0")/build-attempted"\n')
            cli.chmod(0o700)
            tasks = [
                {'ansible.builtin.stat': {'path': str(config)}, 'register': 'hermes_config_file'},
                {'ansible.builtin.slurp': {'src': str(config)}, 'register': 'hermes_config_contents'},
            ] + tasks
            variables = {'hermes_home': directory, 'hermes_user_home': directory, 'hermes_bin': str(cli),
                         'hermes_user': pwd.getpwuid(os.getuid()).pw_name,
                         'hermes_managed_config': {'model': {'provider': 'fixture', 'default': 'fixture'}},
                         'hermes_existing_config': yaml.safe_load(initial), 'hermes_external_skill_dirs': [],
                         'hermes_runtime_capabilities': [], 'vps_runtime': {'capabilities': {}},
                         'vps_hermes': {'config': {}},
                         'vps_deploy': {'features': {'workspace_ui': False}}, 'vps_gateway_webapp': {'port': 19120},
                         'hermes_webapp_public_url': 'https://host.example.ts.net:19119'}
            result = run_play(root, tasks, variables, [
                {'name': 'restart Hermes gateway', 'ansible.builtin.debug': {'msg': 'restart requested'}}])
            log = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, log)
            self.assertEqual(config.read_text(), initial)
            self.assertIn('The Hermes service account has no usable Nous Portal login.', log)
            self.assertNotIn('sensitive-fixture-output', log)
            self.assertFalse((root / 'build-attempted').exists())

    def test_webapp_readiness_accepts_both_login_redirects_without_restarting(self):
        runtime = yaml.safe_load((ANSIBLE / 'tasks/runtime.yml').read_text())
        registration = next(task['block'] for task in runtime
                            if task['name'] == 'Register the gateway Webapp separately from the Dashboard')
        probe, restart = registration[-2:]
        restart['register'] = 'webapp_restart_requested'
        services = yaml.safe_load((ANSIBLE / 'tasks/services.yml').read_text())
        verify = next(task for task in services if task['name'] == 'Verify the Webapp login gate before publishing it')
        verify.update(retries=1, delay=0)

        class LoginResponse(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(self.server.response_status)
                self.send_header('Location', self.server.redirect_path)
                self.end_headers()

            def log_message(self, *_):
                pass

        unchanged_oauth = {'stat': {'checksum': 'unchanged'}}
        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(('127.0.0.1', 0), LoginResponse) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                variables = {'vps_gateway_webapp': {'port': server.server_address[1]},
                             'hermes_webapp_public_url': 'https://host.example.ts.net:19119',
                             'hermes_webapp_oauth_before': unchanged_oauth,
                             'hermes_webapp_oauth_after': unchanged_oauth}
                handlers = [{'name': 'restart Hermes gateway', 'ansible.builtin.debug': {'msg': 'restart requested'}}]
                for status, location, ready in ((302, '/login', True),
                                               (302, '/auth/login?provider=nous&next=%2F', True),
                                               (302, '/unrelated', False), (200, '/login', False)):
                    with self.subTest(status=status, location=location):
                        server.response_status, server.redirect_path = status, location
                        tasks = [probe, restart, verify]
                        if ready:
                            tasks.append({'ansible.builtin.assert': {'that': ['not webapp_restart_requested.changed']}})
                        result = run_play(Path(directory), tasks, variables, handlers)
                        log = result.stdout + result.stderr
                        self.assertEqual(result.returncode == 0, ready, log)
                        if not ready:
                            self.assertIn('FAILED!', log)
            finally:
                server.shutdown()
                thread.join()

    def test_serve_publishes_the_webapp_with_old_routes_and_is_idempotent(self):
        services = [{'name': 'dashboard', 'protocol': 'https', 'port': 443, 'target': 'http://127.0.0.1:9119'}]
        webapp = {'port': 19120, 'https_port': 19119}
        all_services = services + [
            {'protocol': 'https', 'port': 3002, 'target': 'http://127.0.0.1:3002'},
            {'protocol': 'https', 'port': webapp['https_port'], 'target': f"http://127.0.0.1:{webapp['port']}"},
        ]
        expected = {'TCP': {str(s['port']): {'HTTPS': True} for s in all_services},
                    'Web': {f"host.example.ts.net:{s['port']}": {'Handlers': {'/': {'Proxy': s['target']}}}
                            for s in all_services}}
        tasks = yaml.safe_load((ANSIBLE / 'tasks/tailscale-serve.yml').read_text())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = root / 'tailscale'
            state = root / 'serve.json'
            state.write_text(json.dumps({
                'TCP': {key: value for key, value in expected['TCP'].items() if key != str(webapp['https_port'])},
                'Web': {key: value for key, value in expected['Web'].items() if not key.endswith(f":{webapp['https_port']}")},
            }))
            command.write_text('#!' + sys.executable + '\n' +
                'import json, sys\nfrom pathlib import Path\n' +
                f'state = Path({str(state)!r})\n' +
                "match sys.argv[1:]:\n"
                "    case ['ip', '-4']: print('100.64.0.1')\n"
                "    case ['status', '--json']: print(json.dumps({'Self': {'DNSName': 'host.example.ts.net.'}}))\n"
                "    case ['serve', 'status', '--json']: print(state.read_text())\n"
                "    case ['serve', 'reset']: state.write_text(json.dumps({'TCP': {}, 'Web': {}}))\n"
                "    case ['serve', '--bg', flag, target]:\n"
                "        port = flag.removeprefix('--https=')\n"
                "        current = json.loads(state.read_text())\n"
                "        current['TCP'][port] = {'HTTPS': True}\n"
                "        current['Web'][f'host.example.ts.net:{port}'] = {'Handlers': {'/': {'Proxy': target}}}\n"
                "        state.write_text(json.dumps(current))\n"
                "    case _: sys.exit('Unexpected command')\n")
            command.chmod(0o700)
            for task in tasks:
                if 'ansible.builtin.command' in task:
                    task['environment'] = {'PATH': str(root) + os.pathsep + os.environ['PATH']}
            variables = {'hermes_enable_tailscale': True,
                'vps_tailscale': {'serve': {'enabled': True, 'services': services}},
                'vps_gateway_webapp': webapp, 'hermes_webapp_public_url': 'https://host.example.ts.net:19119',
                'vps_deploy': {'features': {'workspace_ui': True}}, 'vps_workspace_ui': {'port': 3002}}
            result = run_play(root, tasks, variables)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(state.read_text()), expected)
            result = run_play(root, tasks, variables)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('changed=0', result.stdout)

