"""Build a native offline desktop archive and test its extracted launcher."""
import argparse
import lzma
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from runpy import run_path

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
LAUNCHER = "MulimgViewer.cmd" if WINDOWS else "MulimgViewer.command"


def package_name():
    version = run_path(str(ROOT / "src/mulimgviewer/release_version.py"))["__version__"]
    arch = platform.machine().lower().replace("amd64", "x86_64").replace("aarch64", "arm64")
    return f"MulimgViewer-{version}-{'macOS' if MAC else platform.system()}-{arch}"


def report_archive(path):
    path = path.resolve()
    print(f"Verified desktop package ({path.stat().st_size / 2**20:.2f} MiB)\n"
          f"Path: {path}\n"
          f"Link: {path.as_uri()}", flush=True)


def stage(prefix):
    app = prefix / "viewer"
    app.mkdir()
    # Ship maintained runtime files, excluding private algorithms, settings and caches.
    package = Path("src/mulimgviewer")
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", package.as_posix()], cwd=ROOT
    ).decode("utf-8").split("\0")
    new_sources = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--",
         package.as_posix()], cwd=ROOT
    ).decode("utf-8").split("\0")
    # New runtime modules must be testable before committing. Never include local
    # custom algorithms or configuration files simply because they exist on disk.
    new_sources = [name for name in new_sources if name and
                   ('custom_func' not in Path(name).parts and 'configs' not in Path(name).parts)]
    resources = {Path(name) for name in (*tracked, *new_sources) if name}
    resources.update(package / name for name in ("mulimgviewer.png", "mulimgviewer.svg", "browser/app.py", "desktop/app.py"))
    for path in sorted(resources):
        source = ROOT / path
        font_notice = path.parent == package / "font" / "using" and path.suffix == ".txt"
        if path.parent == package / "font" / "using" and path.suffix.lower() in {".ttf", ".otf", ".ttc"}:
            if path.name not in {"07_Fira-Code.ttf", "10_WenQuanYi-Micro-Hei.ttf"}:
                continue
        if not source.is_file() or (not font_notice and path.suffix not in {".py", ".json", ".png", ".svg", ".ttf", ".ttc", ".html", ".css", ".js"}):
            continue
        if path.name in {"session_config.json", "userdef_config.json"}:
            continue
        target = app / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    shutil.copy2(ROOT / "MulimgViewer.py", app)
    # The public desktop archive and Windows installer use the full GPL text.
    shutil.copy2(ROOT / "LICENSES/GPL-3.0.txt", app / "LICENSE")
    shutil.copy2(ROOT / "src/tools/packaging/self_check.py", app)



def pack_and_verify(prefix, work, output, compact=False):
    import conda_pack

    stage(prefix)
    shutil.copy2(ROOT / "src/tools/packaging" / LAUNCHER, prefix)
    (prefix / LAUNCHER).chmod(0o755)
    suffix = ".tar.xz" if compact else (".zip" if WINDOWS else ".tar.gz")
    archive = work / f"{package_name()}{suffix}"
    env = conda_pack.CondaEnv.from_prefix(str(prefix))
    # Exclude build-time SDK files only in native SDK directories. Keep Python
    # packages intact: plugins can import modules the viewer does not import.
    for pattern in ("*.pyc", "include/*", "lib/*.a", "Library/include/*",
                    "Library/lib/*.lib", "libs/*.lib"):
        env = env.exclude(pattern)
    if WINDOWS:
        env = env.exclude("*.pdb")
    if compact:
        # Compress one tar stream so similar files share a dictionary.
        raw = work / "runtime.tar"
        env.pack(output=str(raw), format="tar")
        with raw.open("rb") as source, lzma.open(archive, "wb", preset=6) as target:
            shutil.copyfileobj(source, target)
        raw.unlink()
    else:
        env.pack(output=str(archive), compress_level=9)
    extracted = work / "verification copy"
    shutil.unpack_archive(archive, extracted)
    clean = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "FFMPEG_BINARY", "FFPROBE_BINARY", "CONDA_PREFIX"):
        clean.pop(key, None)
    # A missing DLL or codec must not be supplied by the developer's environment.
    clean["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32") if WINDOWS else os.defpath
    cmd = ["cmd.exe", "/d", "/c", LAUNCHER] if WINDOWS else ["./" + LAUNCHER]
    subprocess.run([*cmd, "--self-check"], cwd=extracted, env=clean, check=True, timeout=180)
    output.mkdir(parents=True, exist_ok=True)
    archive.replace(output / archive.name)
    report_archive(output / archive.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/desktop")
    parser.add_argument("--compact", action="store_true", help="Build a solid-compressed tar.xz archive")
    parser.add_argument("--backend", choices=("pyinstaller", "conda"), default="pyinstaller")
    parser.add_argument("--installer", action="store_true", help="Also build the Windows installer (requires Inno Setup)")
    args = parser.parse_args()
    if args.installer and (not WINDOWS or args.backend != 'pyinstaller'):
        parser.error('--installer requires Windows and the PyInstaller backend')
    conda = os.environ.get("CONDA_EXE") or shutil.which("conda")
    if not conda:
        parser.error("Activate Conda before running this script.")
    from importlib.util import find_spec
    if args.backend == "conda" and find_spec("conda_pack") is None:
        parser.error(f'Install the build dependency first: conda install -p "{sys.prefix}" -c conda-forge conda-pack')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output if args.backend == "conda" else None,
                                     prefix="miv-build-") as tmp:
        work = Path(tmp)
        prefix = work / "runtime"
        solve_env = dict(os.environ, CONDA_ADD_PIP_AS_PYTHON_DEPENDENCY="false")
        if WINDOWS:
            # Avoid sharing locked Python DLLs with the active builder environment.
            solve_env["CONDA_ALWAYS_COPY"] = "true"
        spec = ROOT / "src/tools/packaging/environment.yml"
        if args.backend == "pyinstaller":
            spec = work / "environment.yml"
            spec.write_text((ROOT / "src/tools/packaging/environment.yml").read_text(encoding="utf-8").rstrip()
                            + "\n  - pip\n  - pip:\n      - pyinstaller==6.22.3\n", encoding="utf-8")
            solve_env["PYTHONNOUSERSITE"] = "1"
            solve_env.pop("PYTHONPATH", None)
            solve_env.pop("PYTHONHOME", None)
        subprocess.run([conda, "env", "create", "--no-default-packages", "-p", str(prefix), "-f",
                        str(spec)], cwd=ROOT, env=solve_env, check=True)
        if args.backend == "pyinstaller":
            command = [conda, "run", "--no-capture-output", "-p", str(prefix), "python",
                       str(ROOT / "src/tools/packaging/freeze_desktop.py"), "--output", str(output)]
            if args.compact:
                command.append("--compact")
            if args.installer:
                command.append('--installer')
            subprocess.run(command, cwd=ROOT, env=solve_env, check=True)
            return
        if MAC:
            subprocess.run([conda, "install", "-y", "-p", str(prefix),
                            "-c", "conda-forge", "python.app"], env=solve_env, check=True)
        pack_and_verify(prefix, work, output, args.compact)


if __name__ == "__main__":
    main()
