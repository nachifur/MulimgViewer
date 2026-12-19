"""Install, launch both interfaces' self-checks and uninstall in an isolated location."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import winreg


def verify(installer, report=None):
    if report is not None:
        Path(report).unlink(missing_ok=True)
    key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\{35B65377-7D63-49E2-B461-3CAB45C4966C}_is1'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
            raise RuntimeError('An installed MulimgViewer Preview already exists; use a clean account for installer tests.')
    except FileNotFoundError:
        pass
    # TEMP can be exempt from endpoint protection. Verify on the actual build
    # volume too, rather than declaring a TEMP-only installation sufficient.
    checks = Path(__file__).resolve().parents[3] / 'build/installer-checks'
    checks.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='miv-install-test-', dir=checks) as temp:
        root = Path(temp)
        app = root / 'Installed application'
        profile = root / 'profile'
        profile.mkdir()
        marker = profile / 'keep-user-data.txt'
        marker.write_text('Must survive uninstall', encoding='utf-8')
        env = {**os.environ, 'MULIMGVIEWER_PROFILE_DIR': str(profile)}
        for name in ('CONDA_PREFIX', 'PYTHONHOME', 'PYTHONPATH', 'FFMPEG_BINARY', 'FFPROBE_BINARY'):
            env.pop(name, None)
        env['PATH'] = str(Path(os.environ['SystemRoot']) / 'System32')
        installed = False
        try:
            command = [str(Path(installer).resolve()), '/VERYSILENT', '/SUPPRESSMSGBOXES',
                       '/NORESTART', '/NOICONS', '/DIR=' + str(app)]
            subprocess.run(command + ['/LOG=' + str(checks / 'install.log')], env=env, check=True, timeout=180)
            installed = True
            runtime = app / '_internal' / 'concrt140.dll'
            before = runtime.stat()
            subprocess.run(command + ['/LOG=' + str(checks / 'upgrade.log')], env=env, check=True, timeout=180)
            if not os.path.samestat(before, runtime.stat()):
                raise RuntimeError('Reinstall replaced an unchanged VC runtime')
            for name in ('MulimgViewer.exe', 'MulimgViewer-Web.exe'):
                launcher_profile = profile / Path(name).stem
                launcher_env = {**env, 'MULIMGVIEWER_PROFILE_DIR': str(launcher_profile)}
                subprocess.run([str(app / name), '--self-check'], cwd=app, env=launcher_env,
                               check=True, timeout=180)
                log = launcher_profile / 'application.log'
                if not log.is_file() or 'PASS: desktop window, browser service/assets' not in log.read_text(encoding='utf-8'):
                    raise RuntimeError(f'{name} did not report a successful self-check')
        finally:
            if installed:
                subprocess.run([str(app / 'unins000.exe'), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'],
                               env=env, check=True, timeout=180)
        if marker.read_text(encoding='utf-8') != 'Must survive uninstall':
            raise RuntimeError('Uninstall modified user data')
        if any((app / name).exists() for name in ('MulimgViewer.exe', 'MulimgViewer-Web.exe')):
            raise RuntimeError('Uninstall left an application launcher behind')
    if report is not None:
        Path(report).write_text(json.dumps({'status': 'passed', 'installer': str(Path(installer).resolve())}), encoding='utf-8')
    print('PASS: per-user install, desktop/web self-checks, uninstall and preserved user data')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installer')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    verify(args.installer, args.report)
