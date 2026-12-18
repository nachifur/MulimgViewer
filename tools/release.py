"""Prepare release-facing files and verify a release candidate before tagging."""
import argparse
import os
import re
import subprocess
import sys
from email.parser import BytesParser
from pathlib import Path
from runpy import run_path
from zipfile import ZipFile
import tarfile

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_CONFIGS = ('userdef_config.json', 'session_config.json', '.config_roles_migration.json')
LICENSE_FILES = ("LICENSE.md", "LICENSES/GPL-3.0.txt")


def verify_wheel(wheel, version):
    with ZipFile(wheel) as archive:
        info = f"mulimgviewer-{version}.dist-info"
        metadata = BytesParser().parsebytes(archive.read(f"{info}/METADATA"))
        for path in LICENSE_FILES:
            name = f"{info}/licenses/{path}"
            if (name not in archive.namelist() or
                    archive.read(name).splitlines() != (ROOT / path).read_bytes().splitlines()):
                raise ValueError(f"Missing or stale license in wheel: {path}")
        package = ROOT / "src/mulimgviewer"
        # Confirm the wheel carries the same offline catalogs tested from source.
        for source in (package / "src/locales").glob("*.json"):
            name = "mulimgviewer/" + source.relative_to(package).as_posix()
            if archive.read(name).splitlines() != source.read_bytes().splitlines():
                raise ValueError(f"Wheel translation differs: {name}")
        resources = ["browser/ui/layouts/main_gui.html", "browser/ui/layouts/main_gui.json",
                     "browser/ui/layouts/about_gui.html", "browser/ui/layouts/index_table_gui.html",
                     "browser/ui/layouts/source_selection_gui.html",
                     "mulimgviewer.png", "mulimgviewer.svg", "configs/setting_limits.json", "configs/default_config.json",
                     "configs/config_schema.json"]
        for pattern in ("src/custom_func/*/main.py", "src/custom_func/*/plugin.json",
                        "font/using/*", "images/*.png", "browser/ui/**/*.css", "browser/ui/**/*.js",
                        "desktop/ui/layouts/*.fbp"):
            resources.extend(path.relative_to(package).as_posix()
                             for path in package.glob(pattern) if path.is_file())
        packaged = set(archive.namelist())
        font_prefix = "mulimgviewer/font/using/"
        expected_fonts = {font_prefix + name for name in (
            "07_Fira-Code.ttf", "10_WenQuanYi-Micro-Hei.ttf")}
        required_font_notices = {font_prefix + name for name in (
            "Fira-Code-OFL.txt", "WenQuanYi-Apache-2.0.txt", "NOTICE.txt")}
        actual_fonts = {name for name in packaged if name.startswith(font_prefix)
                        and Path(name).suffix.lower() in {".ttf", ".otf", ".ttc"}}
        if actual_fonts != expected_fonts:
            raise ValueError(f"Unexpected packaged title fonts: {actual_fonts ^ expected_fonts}")
        if not required_font_notices <= packaged:
            raise ValueError("Missing title font notices in wheel")
        for private in PRIVATE_CONFIGS:
            if f'mulimgviewer/configs/{private}' in packaged:
                raise ValueError(f'Personal configuration must not be bundled in a wheel: {private}')
        # Validate Python modules as well as static assets; a successful source
        # checkout test must not conceal missing or stale files in a wheel.
        maintained = subprocess.check_output(
            ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z', '--', 'src/mulimgviewer'], cwd=ROOT
        ).decode('utf-8').split('\0')
        for relative in maintained:
            source = ROOT / relative
            if source.suffix != '.py' or not source.is_file():
                continue
            if 'custom_func' in source.parts and source.parent.name != 'custom_func':
                tracked = subprocess.check_output(['git', 'ls-files', '--', str(source)], cwd=ROOT)
                if not tracked.strip():
                    continue
            name = 'mulimgviewer/' + source.relative_to(package).as_posix()
            if name not in packaged or archive.read(name).splitlines() != source.read_bytes().splitlines():
                raise ValueError(f'Missing or stale Python module in wheel: {name}')
        missing = sorted(name for name in resources if f"mulimgviewer/{name}" not in packaged)
        if missing:
            raise ValueError(f"Missing runtime resources in {wheel.name}: {', '.join(missing)}")
        frontend_prefixes = ("mulimgviewer/browser/", "mulimgviewer/desktop/")
        stale = sorted(name for name in packaged if name.startswith(frontend_prefixes)
                       and not name.endswith("/") and not (package.parent / name).is_file())
        if stale:
            raise ValueError(f"Stale frontend files in {wheel.name}. Rebuild from a clean directory: {', '.join(stale)}")
        version_file = "src/mulimgviewer/release_version.py"
        if (metadata["Version"] != version or
                archive.read("mulimgviewer/release_version.py").splitlines() !=
                (ROOT / version_file).read_bytes().splitlines()):
            raise ValueError(f"Wheel metadata or packaged application version differs: {wheel}")


def verify_distributions(dist, version):
    wheels = list(dist.glob(f"mulimgviewer-{version}-*.whl"))
    if len(wheels) != 1 or not (dist / f"mulimgviewer-{version}.tar.gz").is_file():
        raise ValueError(f"Expected one v{version} wheel and its source archive under {dist}")
    verify_wheel(wheels[0], version)
    with tarfile.open(dist / f'mulimgviewer-{version}.tar.gz') as source_archive:
        for private in PRIVATE_CONFIGS:
            name = f'mulimgviewer-{version}/src/mulimgviewer/configs/{private}'
            if name in source_archive.getnames():
                raise ValueError(f'Personal configuration must not be bundled in a source archive: {private}')
        for name in (*LICENSE_FILES, '.github/README.md', 'pyproject.toml',
                     'requirements.txt', 'src/mulimgviewer/release_version.py',
                     'src/mulimgviewer/browser/command_receipts.py'):
            member = source_archive.extractfile(f'mulimgviewer-{version}/{name}')
            if member is None or member.read().splitlines() != (ROOT / name).read_bytes().splitlines():
                raise ValueError(f'Missing or stale source archive file: {name}')


def release_version():
    namespace = run_path(str(ROOT / "src/mulimgviewer/release_version.py"))
    version = namespace["__version__"]
    namespace["version_key"](version)
    return version


def check_release(prepare=False, full=False, tag=None):
    version = release_version()
    if tag and tag != f"v{version}":
        raise ValueError(f"Tag {tag} does not match v{version}")

    # Older install instructions still point to install.yaml.
    environment = (ROOT / "environment.yml").read_bytes().replace(b"\r\n", b"\n")
    legacy = ROOT / "install.yaml"
    expected_environment = b"# Generated from environment.yml by tools/release.py --prepare.\n" + environment
    if not legacy.is_file() or legacy.read_bytes().replace(b"\r\n", b"\n") != expected_environment:
        if not prepare:
            raise ValueError("install.yaml is stale. Run tools/release.py --prepare")
        legacy.write_bytes(expected_environment)

    languages = run_path(str(ROOT / "src/mulimgviewer/src/languages.py"))["LANGUAGE_INFO"]
    links = []
    for name, target in languages.values():
        if not target.startswith("https://") and not (ROOT / "docs" / target).is_file():
            raise ValueError(f"Missing manual: {target}")
        links.append(f"[{name}]({target})")
    directory = ROOT / "docs/languages.md"
    expected = "# Documentation · 语言\n\n" + "\n\n".join(links) + "\n"
    if not directory.exists() or directory.read_text(encoding="utf-8") != expected:
        if not prepare:
            raise ValueError("Documentation language links are stale. Run tools/release.py --prepare")
        directory.write_text(expected, encoding="utf-8")

    readme = ROOT / ".github/README.md"
    template_path = ROOT / "tools/README.template.md"
    template = template_path.read_text(encoding="utf-8")
    begin, end = "<!-- manual-links -->", "<!-- /manual-links -->"
    if template.count(begin) != 1 or template.count(end) != 1 or template.index(begin) >= template.index(end):
        raise ValueError("tools/README.template.md needs one marked block for manual links")
    before, block = template.split(begin)
    _, after = block.split(end)
    direct_links = [
        f"[{name}]({target if target.startswith('https://') else '../docs/' + target})"
        for name, target in languages.values()
    ]
    updated = before + begin + "\n\n" + " · ".join(direct_links) + "\n\n" + end + after
    if template != updated:
        if not prepare:
            raise ValueError("README language links are stale. Run tools/release.py --prepare")
        template_path.write_text(updated, encoding="utf-8")
        template = updated
    targets = re.findall(r"\]\(([^ )]+)\)", template)
    targets += re.findall(r'(?:src|href)="([^"]+)"', template)
    for target in targets:
        if "://" in target:
            if "mulimgviewer.readthedocs.io/" in target and target not in {url for _, url in languages.values()}:
                raise ValueError(f"Link to the matching document in docs/ instead: {target}")
            continue
        path, _, anchor = target.partition("#")
        document = readme.parent / path
        if not document.exists() or (anchor and not document.is_file()):
            raise ValueError(f"Missing README target: {target}")
        if anchor and f'<a name="{anchor}"></a>' not in document.read_text(encoding="utf-8"):
            raise ValueError(f"Missing README section: {target}")
    if int(version.split(".")[0]) >= 4:
        expected = template.replace("{{version}}", version)
        for _, url in languages.values():
            expected = expected.replace(url, url.replace("/latest/", f"/v{version}/"))
        if readme.read_text(encoding="utf-8") != expected:
            if not prepare:
                raise ValueError("README.md is stale. Run python tools/release.py --prepare")
            readme.write_bytes(expected.encode("utf-8"))
            print("Updated .github/README.md. Include it in the release commit.")

    changelog = ROOT / "docs/misc/changelog.md"
    changes = changelog.read_text(encoding="utf-8")
    section = re.search(rf"^## {re.escape(version)}[ \t]*\n(.*?)(?=^## |\Z)",
                        changes, re.M | re.S)
    if prepare and not section:
        pending = re.search(r"^## 未发布[ \t]*\n(.*?)(?=^## |\Z)", changes, re.M | re.S)
        if pending and pending[1].strip():
            changes = changes[:pending.start(1)] + f"\n## {version}\n" + changes[pending.start(1):]
            changelog.write_bytes(changes.encode("utf-8"))
            section = re.search(rf"^## {re.escape(version)}\n(.*?)(?=^## |\Z)", changes, re.M | re.S)
    if not section or not section[1].strip():
        raise ValueError("Add release notes under '## 未发布' in docs/misc/changelog.md and run --prepare")
    if tag:
        notes = ROOT / "build/CHANGELOG.md"
        notes.parent.mkdir(exist_ok=True)
        notes.write_bytes(section[1].strip().encode("utf-8") + b"\n")
    if full:
        if subprocess.check_output(["git", "tag", "--list", f"v{version}"], cwd=ROOT).strip():
            raise ValueError(f"v{version} already exists locally. Choose a new release version.")
        subprocess.run([os.environ.get("SPHINX_PYTHON", sys.executable),
                        "tools/build_translations.py", "--check-only"], cwd=ROOT, check=True)
        for language in languages:
            subprocess.run([os.environ.get("SPHINX_PYTHON", sys.executable), "-m",
                            "sphinx", "-E", "-W", "-b", "html", "-D",
                            f"language={language}", "docs", f"docs/_build/release-{language}"],
                           cwd=ROOT, check=True)
        subprocess.run([sys.executable, "tools/auto_test_scripts/run_tests.py", "--strict-skips"],
                       cwd=ROOT, check=True)
        dist = ROOT / "build" / f"release-{version}" / "dist"
        subprocess.run([sys.executable, "-m", "build", "--outdir", str(dist)],
                       cwd=ROOT, check=True, env={**os.environ, "PYTHONUTF8": "1"})
        verify_distributions(dist, version)
        print(f"Local checks passed for v{version}. Commit the reviewed files and verify CI before tagging.")
    else:
        print(f"Release metadata verified: {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", help="Update the root README for v4 and later")
    parser.add_argument("--full", action="store_true", help="Check local tag availability, docs, tests and distributions")
    parser.add_argument("--tag", help="Verify a release tag and write GitHub release notes")
    parser.add_argument("--dist", type=Path, help="Check the built wheel, runtime resources and source archive")
    parser.add_argument("--print-tag", action="store_true", help="Print the tag for the configured version")
    parser.add_argument("--github-output", action="store_true", help="Write validated version/channel outputs for Actions")
    args = parser.parse_args()
    try:
        if args.github_output:
            version = release_version()
            preview = run_path(str(ROOT / 'src/mulimgviewer/release_version.py'))['is_prerelease'](version)
            with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
                output.write(f'version={version}\nprerelease={str(preview).lower()}\n')
        elif args.print_tag:
            print(f"v{release_version()}")
        elif args.dist:
            verify_distributions(args.dist, release_version())
        else:
            check_release(args.prepare, args.full, args.tag)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
