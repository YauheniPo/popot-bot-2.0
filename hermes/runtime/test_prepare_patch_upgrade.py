"""Retire only exact recorded managed edits; preserve operator edits and recovery."""
import hashlib
import json
from pathlib import Path
import runpy
import unittest
from unittest import mock

from hermes.runtime import test_installer_pin


class PatchUpgradeTests(unittest.TestCase):
    source = test_installer_pin.FIXTURE
    setUp = test_installer_pin.InstallerPinTests.setUp
    git = test_installer_pin.InstallerPinTests.git
    prepare = test_installer_pin.InstallerPinTests.prepare
    run_prepare = test_installer_pin.InstallerPinTests.run_prepare
    run_install = test_installer_pin.InstallerPinTests.run_install

    def prepare_managed(self):
        return runpy.run_path(str(Path(__file__).with_name('prepare-patch-upgrade.py')))

    def managed_edit(self, *, operator=False):
        original = (self.repo / 'gateway.py').read_text()
        block = '# Local Hermes: fixture\nmanaged value\n'
        current = original.replace('default\n', '\n' + block)
        if operator:
            current = current.replace('old upstream', 'operator setting')
        (self.repo / 'gateway.py').write_text(current)
        (self.repo / '.local-hermes-patches.json').write_text(json.dumps({
            '# Local Hermes: fixture': {'source': block, 'digest': hashlib.sha256(block.encode()).hexdigest()}}))
        return original, current

    def test_upgrades_edge_tts_patch_across_provider_module_move(self):
        helper = Path(__file__).resolve().parents[1] / 'ops/apply-edge-tts-retry.py'
        tts = runpy.run_path(str(helper))
        relative = 'tools/tts_tool.py'
        self.git(self.origin, 'checkout', '--detach', self.pin)
        upstream_file = self.origin / relative
        upstream_file.parent.mkdir()
        context = '\n' + '# unrelated upstream context\n' * 12 + 'voice = "default"\n'
        upstream_file.write_text(tts['SPLIT_OLD'] + context)
        self.git(self.origin, 'add', relative)
        self.git(self.origin, 'commit', '-qm', 'old Edge provider')
        previous = self.git(self.origin, 'rev-parse', 'HEAD').strip()
        upstream_file.write_text(tts['SYNTHESIS_OLD'] + context)
        self.git(self.origin, 'commit', '-qam', 'move Edge provider')
        target = self.git(self.origin, 'rev-parse', 'HEAD').strip()
        self.git(self.repo, 'fetch', 'origin', target)
        self.git(self.repo, 'checkout', '--detach', previous)

        installed_file = self.repo / relative
        self.assertIn('installed', tts['patch_target'](installed_file))
        operator_context = context.replace('"default"', '"operator"')
        installed_file.write_text(installed_file.read_text().replace(context, operator_context))
        before = installed_file.read_text()
        self.env['HERMES_MANAGED_PATCH_PREPARER'] = str(Path(__file__).with_name('prepare-patch-upgrade.py'))

        self.assertEqual(self.prepare().returncode, 0)
        result = self.run_install(target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.repo, 'stash', 'list'), '')
        self.assertEqual(installed_file.read_text(), tts['SYNTHESIS_OLD'] + operator_context)
        ref = self.git(self.repo, 'for-each-ref', '--format=%(refname)', 'refs/hermes-managed/pre-upgrade').strip()
        self.assertEqual(self.git(self.repo, 'show', f'{ref}:{relative}'), before)
        self.assertIn('installed', tts['patch_target'](installed_file))
        self.assertEqual(installed_file.read_text(), tts['SYNTHESIS_NEW'] + operator_context)

    def test_retires_recorded_patch_preserves_operator_edit_and_recovery(self):
        original, current = self.managed_edit(operator=True)
        module = self.prepare_managed()
        with mock.patch.dict('os.environ', self.env):
            reference = module['prepare'](self.repo)
        self.assertEqual((self.repo / 'gateway.py').read_text(), original.replace('old upstream', 'operator setting'))
        self.assertEqual(self.git(self.repo, 'show', f'{reference}:gateway.py'), current)
        self.assertEqual(self.git(self.repo, 'diff', '--cached'), '')
        self.assertIsNone(module['prepare'](self.repo))

    def test_edge_tts_patch_is_retired_from_installed_checkout(self):
        helper = Path(__file__).resolve().parents[1] / 'ops/apply-edge-tts-retry.py'
        tts = runpy.run_path(str(helper))
        relative = 'tools/tts_tool.py'
        context = '\n' + '# unrelated upstream context\n' * 12 + 'voice = "default"\n'
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(tts['SYNTHESIS_OLD'] + context)
        self.git(self.repo, 'add', relative)
        self.git(self.repo, 'commit', '-qm', 'upstream moves the Edge provider')
        target.write_text(tts['SYNTHESIS_NEW'] + context)

        module = self.prepare_managed()
        writes = module['pending_writes'](self.repo, [relative.encode()], {})

        self.assertEqual(writes, [(target, tts['SYNTHESIS_OLD'] + context)])

    def test_modified_managed_block_is_preserved(self):
        _, current = self.managed_edit()
        current = current.replace('managed value', 'operator inside patch')
        (self.repo / 'gateway.py').write_text(current)
        self.assertIsNone(self.prepare_managed()['prepare'](self.repo))
        self.assertEqual((self.repo / 'gateway.py').read_text(), current)

    def test_overlapping_recorded_blocks_are_retired_as_one_change(self):
        retire = self.prepare_managed()['retire']
        first = '# Local Hermes: first\nfirst = True\n'
        second = '# Local Hermes: second\nsecond = True\n'
        original = 'before\nafter\n'
        current = 'before\n' + first + second + 'after\n'
        records = {marker: {'source': block, 'digest': hashlib.sha256(block.encode()).hexdigest()}
                   for marker, block in (('# Local Hermes: first', first + second[:10]),
                                         ('# Local Hermes: second', second))}
        self.assertEqual(retire(original, current, records), original)

    def test_multiple_retired_blocks_preserve_operator_edits_and_line_endings(self):
        retire = self.prepare_managed()['retire']
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                original, current, expected, records = '', '', '', {}
                for index in range(12):
                    marker = f'# Local Hermes: section {index}'
                    block = newline.join((marker, f'managed_{index} = True', ''))
                    setting = f'setting_{index} = "upstream"{newline}'
                    operator = f'setting_{index} = "operator — {index}"{newline}'
                    default = f'default_{index} = False{newline}'
                    separator = newline * 2
                    original += setting + default + separator
                    current += operator + block + separator
                    expected += operator + default + separator
                    records[marker] = {'source': block, 'digest': hashlib.sha256(block.encode()).hexdigest()}

                self.assertEqual(retire(original, current, records), expected)

    def test_failure_to_save_recovery_leaves_files_untouched(self):
        _, current = self.managed_edit()
        module = self.prepare_managed()
        real_git = module['git']
        def git(root, *args):
            if args[0] == 'update-ref':
                raise RuntimeError('cannot save recovery')
            return real_git(root, *args)
        with mock.patch.dict(module['prepare'].__globals__, {'git': git}), mock.patch.dict('os.environ', self.env):
            with self.assertRaisesRegex(RuntimeError, 'cannot save recovery'):
                module['prepare'](self.repo)
        self.assertEqual((self.repo / 'gateway.py').read_text(), current)

    def test_staged_edits_are_rejected_before_mutation(self):
        _, current = self.managed_edit()
        self.git(self.repo, 'add', 'gateway.py')
        prepare = self.prepare_managed()['prepare']
        with self.assertRaisesRegex(RuntimeError, 'staged'):
            prepare(self.repo)
        self.assertEqual((self.repo / 'gateway.py').read_text(), current)
