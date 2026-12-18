"""Build and verify a native PyInstaller onedir archive."""
import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import json
from importlib.metadata import distributions
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_desktop import ROOT, report_archive, stage, package_name


def write_build_info(directory, app):
    """Record the actual build environment and carry its available license texts."""
    records = []
    licenses = directory / 'licenses'
    licenses.mkdir()
    for record in sorted((Path(sys.prefix) / 'conda-meta').glob('*.json')):
        data = json.loads(record.read_text(encoding='utf-8'))
        records.append({key: data.get(key) for key in ('name', 'version', 'build', 'license', 'url', 'sha256')})
        # Conda keeps many licenses (including FFmpeg's GPL text) in its
        # extracted package cache, not in the linked runtime environment.
        cached = data.get('link', {}).get('source')
        if cached:
            info = Path(cached) / 'info'
            for folder in ('licenses', 'recipe'):
                source = info / folder
                if source.is_dir():
                    shutil.copytree(source, licenses / data['name'] / folder, dirs_exist_ok=True)
            if (info / 'about.json').is_file():
                target = licenses / data['name'] / 'about.json'
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(info / 'about.json', target)
        for name in data.get('files', []):
            if '/licenses/' in name.replace('\\', '/').lower():
                source = Path(sys.prefix) / name
                if source.is_file():
                    target = licenses / data['name'] / Path(name).name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
    python_packages = []
    for distribution in distributions():
        name = distribution.metadata.get('Name', 'unknown')
        python_packages.append({'name': name, 'version': distribution.version})
        for item in distribution.files or ():
            if any(word in item.name.lower() for word in ('license', 'copying', 'notice')):
                source = distribution.locate_file(item)
                if source.is_file() and source.suffix not in ('.py', '.pyc', '.exe', '.dll'):
                    target = licenses / name / item.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
    source_hashes = {
        path.relative_to(app).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(app.rglob('*'))
        if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc'
    }
    data = {'python': sys.version, 'platform': platform.platform(),
            'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
            'dirty': bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)),
            'source_sha256': source_hashes,
            'conda_build_environment': records, 'python_build_environment': python_packages}
    (directory / 'build-info.json').write_text(json.dumps(data, indent=2), encoding='utf-8')
    (licenses / 'README.txt').write_text(
        'Third-party license texts available in the build environment. See build-info.json for exact '
        'versions and Conda package URLs. Cached licenses and build recipes include upstream source URLs.\n'
        'This inventory includes build tools, not only bundled runtime modules.\n'
        'MulimgViewer source: https://github.com/nachifur/MulimgViewer\n'
        'FFmpeg source: https://ffmpeg.org/download.html\n'
        'Conda build recipes: https://github.com/conda-forge/ffmpeg-feedstock\n', encoding='utf-8')


def is_windows_system_runtime(name):
    name = name.lower()
    # The native Windows package targets Windows 10+, where API sets and
    # UCRT are provided and serviced by Windows. Keep the VC++ runtime.
    return name.endswith('.dll') and (
        name.startswith(('api-ms-win-', 'ext-ms-win-')) or name == 'ucrtbase.dll')


def remove_windows_system_runtime(directory):
    for path in directory.rglob('*.dll'):
        if is_windows_system_runtime(path.name):
            path.unlink()


def video_binaries():
    prefix = Path(sys.prefix)
    if os.name != "nt":
        # PyInstaller follows Mach-O/ELF shared library dependencies.
        return [prefix / "bin" / name for name in ("ffmpeg", "ffprobe")]

    import pefile

    directory = prefix / "Library/bin"
    pending = [directory / "ffmpeg.exe", directory / "ffprobe.exe"]
    files = {}
    tables = [pefile.DIRECTORY_ENTRY[key] for key in (
        "IMAGE_DIRECTORY_ENTRY_IMPORT", "IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT")]
    while pending:
        path = pending.pop()
        if path in files:
            continue
        files[path] = None
        with pefile.PE(str(path), fast_load=True) as binary:
            binary.parse_data_directories(directories=tables)
            for table in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
                for item in getattr(binary, table, []):
                    dependency = directory / item.dll.decode("ascii")
                    if dependency.is_file() and not is_windows_system_runtime(dependency.name):
                        pending.append(dependency)
    return list(files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--installer", action="store_true", help="Also build the Windows per-user installer with Inno Setup")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mulimg-freeze-") as tmp:
        work = Path(tmp)
        stage(work)
        app = work / "viewer"
        entry = app / "frozen_entry.py"
        shutil.copy2(Path(__file__).with_name(entry.name), entry)
        command = [sys.executable, "-m", "PyInstaller", "--onedir", "--noupx",
                   "--name", "MulimgViewer", "--distpath", str(work / "dist"),
                   "--workpath", str(work / "work"), "--specpath", str(work),
                   "--paths", str(app)]
        if os.name == 'nt' or sys.platform == 'darwin':
            command.append('--windowed')
        icon = work / ('MulimgViewer.ico' if os.name == 'nt' else 'MulimgViewer.icns')
        if os.name == 'nt' or sys.platform == 'darwin':
            from PIL import Image
            with Image.open(ROOT / 'src/mulimgviewer/mulimgviewer.png') as image:
                image.save(icon)
            command.extend(['--icon', str(icon)])
        # On Unix, a top-level ffmpeg executable shadows the Python ffmpeg package.
        video_destination = "." if os.name == "nt" else "video-tools"
        for path in video_binaries():
            command.extend(["--add-binary", f"{path}{os.pathsep}{video_destination}"])
        import certifi
        command.extend(['--add-data', f'{certifi.where()}{os.pathsep}ssl'])
        for path in sorted((app / "src/mulimgviewer").rglob("*")):
            plugin_source = "custom_func" in path.parts and path.parent.name != "custom_func"
            if path.is_file() and (path.suffix != ".py" or plugin_source):
                destination = path.parent.relative_to(app)
                command.extend(["--add-data", f"{path}{os.pathsep}{destination}"])
        subprocess.run([*command, str(entry)], cwd=app, check=True)
        directory = work / "dist/MulimgViewer"
        if os.name == 'nt':
            # PyInstaller may also collect UCRT through Python/numpy hooks.
            remove_windows_system_runtime(directory)
        if sys.platform == 'darwin':
            directory = work / 'dist/MulimgViewer-release'
            directory.mkdir()
            shutil.move(str(work / 'dist/MulimgViewer.app'), directory / 'MulimgViewer.app')
        shutil.copy2(app / "LICENSE", directory)
        if os.name == 'nt':
            # Identical launchers share _internal; the executable name selects the UI.
            shutil.copy2(directory / 'MulimgViewer.exe', directory / 'MulimgViewer-Web.exe')
        elif sys.platform == 'darwin':
            # The app bundle contains the native launcher; both interfaces share it.
            (directory / 'MulimgViewer-Web.command').write_text(
                '#!/bin/sh\ncd "$(dirname "$0")"\nexec ./MulimgViewer.app/Contents/MacOS/MulimgViewer --web "$@"\n', encoding='utf-8')
            (directory / 'MulimgViewer-Web.command').chmod(0o755)
        else:
            (directory / 'MulimgViewer-Web').write_text(
                '#!/bin/sh\ncd "$(dirname "$0")"\nexec ./MulimgViewer --web "$@"\n', encoding='utf-8')
            (directory / 'MulimgViewer-Web').chmod(0o755)
        write_build_info(directory, app)
        (directory / 'START-HERE.txt').write_text(
            'MulimgViewer: desktop interface. MulimgViewer-Web: browser interface.\n'
            'Extract the entire folder before launching. Keep _internal with the launchers.\n'
            'No Python installation is needed. The web interface uses your installed browser.\n'
            'Windows packages require Windows 10 or later.\n'
            'Settings and startup logs: ~/.mulimgviewer/ (both interfaces).\n'
            'Manual: https://mulimgviewer.readthedocs.io/zh-cn/latest/\n', encoding='utf-8')
        basename = package_name()
        if args.compact:
            archive = work / (basename + ".tar.xz")
            with tarfile.open(archive, "w:xz", preset=6) as tar:
                tar.add(directory, arcname="MulimgViewer")
        else:
            fmt = "zip" if os.name == "nt" else "gztar"
            archive = Path(shutil.make_archive(str(work / basename), fmt, directory.parent, directory.name))
        extracted = work / "clean install"
        shutil.unpack_archive(archive, extracted)
        root = extracted / ("MulimgViewer" if args.compact else directory.name)
        exe = root / ("MulimgViewer.exe" if os.name == "nt" else "MulimgViewer")
        if sys.platform == 'darwin':
            exe = root / 'MulimgViewer.app/Contents/MacOS/MulimgViewer'
        env = dict(os.environ)
        for key in ("CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH", "FFMPEG_BINARY", "FFPROBE_BINARY"):
            env.pop(key, None)
        env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32") if os.name == "nt" else os.defpath
        env['MULIMGVIEWER_PROFILE_DIR'] = str(work / 'verification-profile')
        try:
            subprocess.run([str(exe), "--self-check"], cwd=root, env=env, timeout=180, check=True)
            if os.name == 'nt':
                subprocess.run([str(root / 'MulimgViewer-Web.exe'), '--self-check'], cwd=root, env=env, timeout=180, check=True)
        except (subprocess.SubprocessError, OSError):
            log = work / 'verification-profile/application.log'
            if log.is_file():
                print(log.read_text(encoding='utf-8'), flush=True)
                shutil.copy2(log, output / 'self-check-failure.log')
            raise
        if args.installer:
            if os.name != 'nt':
                parser.error('--installer requires Windows')
            compiler = os.environ.get('ISCC') or shutil.which('ISCC')
            if not compiler:
                raise RuntimeError('Install Inno Setup and set ISCC to its ISCC.exe')
            version = __import__('runpy').run_path(str(ROOT / 'src/mulimgviewer/release_version.py'))['__version__']
            installer_staging = work / 'verified-installer'
            installer_staging.mkdir()
            installer_report = work / 'installer-verification.json'
            candidate = installer_staging / f'{basename}-Setup.exe'
            subprocess.run([compiler, f'/DSourceDir={root}', f'/DOutputDir={installer_staging}',
                            f'/DAppVersion={version}', f'/DOutputName={basename}-Setup',
                            str(Path(__file__).with_name('windows.iss'))], check=True)
            subprocess.run([sys.executable, str(Path(__file__).with_name('verify_windows_installer.py')),
                            str(candidate), '--report', str(installer_report)], check=True)
            if not installer_report.is_file() or json.loads(installer_report.read_text(encoding='utf-8')).get('status') != 'passed':
                raise RuntimeError('Installer verification did not complete; refusing to publish the installer')
            shutil.copy2(candidate, output / candidate.name)
        with tempfile.TemporaryDirectory(dir=output) as staging:
            staged = Path(staging) / archive.name
            shutil.copyfile(archive, staged)
            staged.replace(output / archive.name)
        report_archive(output / archive.name)


if __name__ == "__main__":
    main()
