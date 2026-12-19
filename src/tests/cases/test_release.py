"""Release versioning, update channels, packaging inputs and writable profiles."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from mulimgviewer import __version__, __version_tuple__
from mulimgviewer.release_version import version_key, is_prerelease
from mulimgviewer.src.config_values import ConfigurationStore, SessionProfile, write_config
from mulimgviewer.src.utils import latest_release_tag
from mulimgviewer.src import updates

ROOT = Path(__file__).resolve().parents[3]


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.data = b"installer fixture"
        self.asset = dict(name="MulimgViewer-4.0.0b2-Windows-x86_64-Setup.exe",
                          digest="sha256:" + hashlib.sha256(self.data).hexdigest(), size=len(self.data))
        self.release = dict(tag_name="v4.0.0b2", assets=[self.asset])

    @patch("os.startfile", create=True)
    @patch("requests.get")
    def test_verified_cached_download_needs_explicit_launch_and_rechecks_bytes(self, get, start):
        get.return_value.__enter__.return_value.iter_content.return_value = [self.data[:5], self.data[5:]]
        installer = updates.download_installer(self.release, self.directory)
        self.assertEqual(installer.path.read_bytes(), self.data)
        if sys.platform == "win32":
            with open(str(installer.path) + ":Zone.Identifier", "rb") as zone:
                self.assertIn(b"ZoneId=3", zone.read())
        self.assertEqual(updates.download_installer(self.release, self.directory), installer)
        get.assert_called_once_with(updates.RELEASES + "/download/v4.0.0b2/" + self.asset["name"],
                                    timeout=(5, 30), stream=True)
        start.assert_not_called()
        installer.launch()
        start.assert_called_once_with(str(installer.path))
        installer.path.write_bytes(b"x" * len(self.data))
        with self.assertRaises(OSError):
            installer.launch()
        self.assertEqual(start.call_count, 1)

    @patch("requests.get")
    def test_invalid_metadata_cannot_select_another_asset(self, get):
        for field, invalid in (("name", "../malware.exe"), ("digest", None), ("size", -1)):
            release = dict(self.release, assets=[dict(self.asset, **{field: invalid})])
            self.assertIsNone(updates.download_installer(release, self.directory))
        get.assert_not_called()

    @patch("requests.get")
    def test_corrupt_or_interrupted_download_leaves_no_executable(self, get):
        response = get.return_value.__enter__.return_value
        for data in (self.data[:-1], self.data + b"x", b"x" * len(self.data)):
            response.iter_content.return_value = [data]
            with self.assertRaises(ValueError):
                updates.download_installer(self.release, self.directory)
            self.assertFalse(list(self.directory.iterdir()))
        response.iter_content.side_effect = OSError("offline")
        with patch.object(updates, "latest_release", return_value=self.release), \
                patch.object(updates, "supports_installer", return_value=True), \
                patch.dict(os.environ, LOCALAPPDATA=str(self.directory)):
            self.assertEqual(updates.check_update("4.0.0b1"), ("v4.0.0b2", None))
        self.assertFalse(list(self.directory.rglob("*.exe")))

    def test_non_windows_or_source_build_does_not_download(self):
        with patch.object(updates, "latest_release", return_value=self.release), \
                patch.object(updates, "supports_installer", return_value=False), \
                patch.object(updates, "download_installer") as download:
            self.assertEqual(updates.check_update("4.0.0b1"), ("v4.0.0b2", None))
            download.assert_not_called()


class ReleaseTests(unittest.TestCase):
    def test_windows_bundle_keeps_vc_runtime_but_excludes_system_api_sets(self):
        spec = importlib.util.spec_from_file_location('release_freeze', ROOT / 'src/tools/packaging/freeze_desktop.py')
        package = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(package)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            system = ('api-ms-win-core-console-l1-1-0.dll', 'api-ms-win-crt-runtime-l1-1-0.dll', 'ucrtbase.dll')
            required = ('vcruntime140.dll', 'msvcp140.dll', 'aom.dll')
            for name in system + required:
                (directory / name).write_bytes(b'test fixture')
            package.remove_windows_system_runtime(directory)
            self.assertEqual(sorted(p.name for p in directory.iterdir()), sorted(required))
            self.assertTrue(package.is_windows_system_runtime('API-MS-WIN-CORE-CONSOLE-L1-1-0.DLL'))

    def test_prereleases_sort_before_final_and_after_previous_release(self):
        versions = ['3.9.7', '4.0.0a1', '4.0.0b1', '4.0.0b2', '4.0.0b10', '4.0.0rc1', '4.0.0', '4.0.1']
        self.assertEqual(sorted(reversed(versions), key=version_key), versions)
        self.assertEqual(__version_tuple__, version_key(__version__)[:3])
        self.assertTrue(is_prerelease('4.0.0b1'))
        self.assertFalse(is_prerelease('4.0.0'))
        for invalid in ('v4.0.0', '4.0', '04.0.0', '4.0.0b01', '4.0.0-final', '../4.0.0'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                version_key(invalid)

    def test_preview_update_ignores_drafts_invalid_tags_and_downgrades(self):
        response = Mock(status_code=200)
        response.json.return_value = [
            {'tag_name': '3.9.7'}, {'tag_name': 'nightly'},
            {'tag_name': 'v4.0.0b2', 'prerelease': True},
            {'tag_name': 'v4.0.0b9', 'prerelease': True, 'draft': True}]
        with patch('requests.get', return_value=response) as request:
            self.assertEqual(latest_release_tag('4.0.0b1'), 'v4.0.0b2')
            self.assertIsNone(latest_release_tag('4.0.0b2'))
            self.assertIn('releases?per_page=', request.call_args.args[0])
        response.json.return_value.append({'tag_name': 'v4.0.0'})
        with patch('requests.get', return_value=response):
            self.assertEqual(latest_release_tag('4.0.0b1'), 'v4.0.0')

    def test_stable_update_does_not_opt_into_beta(self):
        response = Mock(status_code=200)
        with patch('requests.get', return_value=response) as request:
            response.json.return_value = {'tag_name': 'v4.0.0b1', 'prerelease': True}
            self.assertIsNone(latest_release_tag('3.9.7'))
            response.json.return_value = {'tag_name': 'v4.0.0'}
            self.assertEqual(latest_release_tag('3.9.7'), 'v4.0.0')
            self.assertIsNone(latest_release_tag('4.0.0'))
            self.assertTrue(request.call_args.args[0].endswith('/releases/latest'))

    def test_frozen_settings_and_test_profiles_do_not_write_bundled_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed = root / 'readonly-install'
            seed.mkdir()
            write_config(seed / 'session_config.json', {'language': 'ja'})
            before = (seed / 'session_config.json').read_bytes()
            with patch.dict(os.environ, {'MULIMGVIEWER_PROFILE_DIR': str(root / 'user')}):
                profile = SessionProfile.for_application(seed)
                self.assertEqual(profile.configuration_directory(seed), root / 'user')
                self.assertEqual(profile.read()['language'], 'ja')
                profile.save({'language': 'en'})
                self.assertEqual((seed / 'session_config.json').read_bytes(), before)
            with patch.object(sys, 'frozen', True, create=True):
                self.assertEqual(profile.configuration_directory(seed), root / 'user')

    def test_staged_runtime_contains_new_command_receipts_and_both_clients(self):
        spec = importlib.util.spec_from_file_location('release_package', ROOT / 'src/tools/package_desktop.py')
        package = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(package)
        with tempfile.TemporaryDirectory() as temp:
            package.stage(Path(temp))
            staged = Path(temp) / 'viewer/src/mulimgviewer'
            for relative in ('browser/command_receipts.py', 'browser/ui/client.js', 'desktop/ui/client.py',
                             'browser/ui/layouts/main_gui.html', 'src/viewer_session.py'):
                self.assertEqual((staged / relative).read_bytes(), (ROOT / 'src/mulimgviewer' / relative).read_bytes())
            self.assertFalse((staged / 'configs/session_config.json').exists())
            self.assertFalse((staged / 'configs/userdef_config.json').exists())

    def test_wheel_configuration_saves_outside_installed_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed = root / 'installed/mulimgviewer/configs'
            write_config(seed / 'default_config.json', {'language': 'en'})
            before = (seed / 'default_config.json').read_bytes()
            profile = SessionProfile(root / 'user/session_config.json')
            package = Mock()
            package.files = [Path('mulimgviewer/configs/default_config.json')]
            package.locate_file.return_value = seed / 'default_config.json'
            with patch.dict(os.environ, {'MULIMGVIEWER_PROFILE_DIR': ''}), \
                    patch('mulimgviewer.src.config_values.distribution', return_value=package):
                directory = profile.configuration_directory(seed)
                self.assertEqual(directory, root / 'user')
                store = ConfigurationStore(directory, seed=seed, profile=profile)
                store.save('save', {'language': 'ja'})
                self.assertEqual(store.load('load')['language'], 'ja')
                self.assertFalse((seed / 'userdef_config.json').exists())
                self.assertEqual((seed / 'default_config.json').read_bytes(), before)
                # A source checkout may coexist with an installed wheel.
                self.assertEqual(profile.configuration_directory(root / 'checkout'), root / 'checkout')

    def test_command_line_version_does_not_launch_gui_or_browser(self):
        process = subprocess.run([sys.executable, str(ROOT / 'MulimgViewer.py'), '--version'],
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stdout.strip(), 'MulimgViewer ' + __version__)


if __name__ == '__main__':
    unittest.main()
