"""Download a verified Windows release without starting the installer unattended."""
import hashlib
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
from typing import NamedTuple

from ..release_version import version_key
from .utils import latest_release

RELEASES = "https://github.com/nachifur/MulimgViewer/releases"


class Installer(NamedTuple):
    path: Path
    size: int
    digest: str

    def valid(self):
        if not self.path.is_file() or self.path.stat().st_size != self.size:
            return False
        sha = hashlib.sha256()
        with self.path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(block)
        return sha.hexdigest() == self.digest

    def launch(self):
        # Check again after the user has had time to respond to the prompt.
        if not self.valid():
            raise OSError("Installer verification failed")
        os.startfile(str(self.path))


def prompt_message(tag, installer, translate):
    title = translate("New version available: {version}").format(version=tag)
    if installer:
        return title + "\n\n" + translate(
            "Open the verified installer? Close MulimgViewer before continuing setup.") + "\n" + str(installer.path)
    return title + "\n\n" + translate("Get new version") + "?"


def supports_installer():
    return (sys.platform == "win32" and getattr(sys, "frozen", False)
            and platform.machine().lower() in ("amd64", "x86_64")
            and bool(os.environ.get("LOCALAPPDATA")))


def download_installer(release, directory):
    import requests

    tag = release["tag_name"]
    version = tag.removeprefix("v")
    version_key(version)
    name = f"MulimgViewer-{version}-Windows-x86_64-Setup.exe"
    asset = next((a for a in release.get("assets", []) if a.get("name") == name), None)
    if not asset:
        return None
    size = asset.get("size")
    digest = re.fullmatch(r"sha256:([a-f0-9]{64})", asset.get("digest") or "")
    if not digest or type(size) is not int or not 0 < size <= 1024 ** 3:
        return None

    directory.mkdir(parents=True, exist_ok=True)
    target = Installer(directory / name, size, digest[1])
    if target.valid():
        return target
    # Keep partial files private to each download, even with both clients open.
    url = f"{RELEASES}/download/{tag}/{name}"
    with requests.get(url, timeout=(5, 30), stream=True) as response:
        response.raise_for_status()
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            partial = Installer(Path(staging) / (name + ".part"), size, digest[1])
            with partial.path.open("xb") as stream:
                for block in response.iter_content(256 * 1024):
                    if stream.tell() + len(block) > size:
                        raise ValueError("Unexpected installer size")
                    stream.write(block)
            if not partial.valid():
                raise ValueError("Installer verification failed")
            # Preserve Windows Internet-zone handling for an executable fetched
            # outside a browser. If tagging fails, fall back to the release page.
            if sys.platform == "win32":
                with open(str(partial.path) + ":Zone.Identifier", "wb") as zone:
                    zone.write(b"[ZoneTransfer]\r\nZoneId=3\r\n")
            partial.path.replace(target.path)
    return target


def check_update(current_version):
    release = latest_release(current_version)
    if not release:
        return None, None
    installer = None
    if supports_installer():
        try:
            directory = Path(os.environ["LOCALAPPDATA"]) / "MulimgViewer" / "Updates"
            installer = download_installer(release, directory)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # requests.RequestException also inherits OSError.
            print(f"[Update] Download unavailable: {exc}")
    return release["tag_name"], installer
