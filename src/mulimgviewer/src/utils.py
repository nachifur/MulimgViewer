import copy
import os
import platform
import sys
from pathlib import Path

import numpy as np
from importlib.metadata import PackageNotFoundError, version as package_version

ROOT = os.path.dirname(os.path.dirname(__file__))


def about_details(version):
    """Product and runtime information shown by both interfaces."""
    try:
        wx_version = package_version("wxPython")
    except PackageNotFoundError:
        wx_version = "Not installed"
    return (
        ("Version", str(version)),
        ("Maintainer", "nachifur"),
        ("Contact", "1476879092@qq.com"),
        ("Python", platform.python_version()),
        ("System", f"{platform.system()} {platform.release()}"),
        ("Architecture", platform.machine() or "Unknown"),
        ("wxPython", wx_version),
        ("Description", "Image/video comparison, magnifiers, custom algorithms and stitch export."),
        ("Image formats", "PNG, JPG, BMP and TIFF."),
        ("Video decoding", "FFmpeg."),
    )


def latest_release_tag(current_version):
    """Return the latest release tag only if it is newer than the running version."""
    try:
        import requests
    except ImportError:
        return None

    try:
        response = requests.get("https://api.github.com/repos/nachifur/MulimgViewer/releases/latest", timeout=5)
        if response.status_code == 200:
            tag = response.json()["tag_name"]
            published = tag.lstrip("v").split(".")
            if (len(published) == 3 and all(part.isdecimal() for part in published)
                    and tuple(map(int, published)) > tuple(map(int, current_version.split(".")))):
                return tag
    except (requests.exceptions.RequestException, AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def local_file_destination(directory, name, suffix, invalid_name):
    if not isinstance(name, str) or not name or any(character in name for character in '/\\:'):
        raise ValueError(invalid_name)
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('Choose output dir')
    path = directory / name
    if path.suffix.lower() != suffix:
        raise ValueError(invalid_name)
    return path


def publish_local_file(temporary, destination, *, overwrite):
    if overwrite:
        os.replace(temporary, destination)
        return
    # Reserve the name so no other writer can create it before publication.
    with destination.open('xb'):
        pass
    try:
        os.replace(temporary, destination)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def browse_local_sources(data):
    from heapq import nsmallest
    from .video_source import VIDEO_EXTENSIONS
    raw = str(data.get('path') or '').strip().strip('"')
    base = Path(data.get('base') or Path.cwd())
    target = (base / Path(raw).expanduser() if raw else Path.home()).resolve(strict=True)
    is_folder = target.is_dir()
    kind = data.get('kind', 'all')
    if data.get('resolve_only') or not is_folder:
        if not is_folder and not target.is_file():
            raise ValueError('Choose a regular file or folder')
        return dict(path=str(target), directory=is_folder)
    directory = target
    offset = max(0, int(data.get('offset', 0)))

    extensions = {'list': ('.txt', '.csv'), 'video': VIDEO_EXTENSIONS, 'config': ('.json',)}.get(kind)

    def visible_entries(listing):
        for entry in listing:
            try:
                folder = entry.is_dir()
            except OSError:
                continue
            if not folder and (kind == 'folder' or
                               extensions is not None and not entry.name.lower().endswith(extensions)):
                continue
            yield entry.name, folder

    with os.scandir(directory) as listing:
        entries = nsmallest(offset + 201, visible_entries(listing),
                           key=lambda item: (not item[1], item[0].casefold(), item[0]))[offset:]
    locations = [str(Path.home()), str(Path.cwd()), directory.anchor]
    if os.name == 'nt':
        from ctypes import create_unicode_buffer, windll
        desktop = create_unicode_buffer(260)
        if windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, desktop) == 0:
            locations.insert(1, desktop.value)
        mask = windll.kernel32.GetLogicalDrives()
        locations.extend(f"{chr(65+i)}:{os.sep}" for i in range(26) if mask & (1 << i))
    else:
        desktop = Path.home() / 'Desktop'
        if desktop.is_dir():
            locations.insert(1, str(desktop))
    return dict(path=str(directory),parent=str(directory.parent),locations=list(dict.fromkeys(locations)),more=len(entries)>200,
                entries=[dict(name=name,path=str(directory/name),directory=is_dir)
                         for name,is_dir in entries[:200]])



def startup_image_source(path):
    """Resolve an optional launch argument to a sequential image directory."""
    if not path:
        return None
    source = Path(path).expanduser()
    return source.parent if source.is_file() else source


def get_resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return str(Path(sys._MEIPASS)/'src'/'mulimgviewer'/relative_path)
    return str(Path(os.path.join(ROOT, relative_path)).absolute())


def solve_factor(num):
    # solve factors for a number
    list_factor = []
    i = 1
    if num > 2:
        while i <= num:
            i += 1
            if num % i == 0:
                list_factor.append(i)
            else:
                pass
    else:
        pass

    list_factor = list(set(list_factor))
    list_factor = np.sort(list_factor)
    return list_factor


def change_order(list_):
    if isinstance(list_[1], list):
        temp = copy.deepcopy(list_[0])
    else:
        temp = list_[0]
    list_[0] = list_[1]
    list_[1] = temp
    return list_


def rgb2hex(rgbcolor):
    # https://blog.csdn.net/Forter_J/article/details/89145794
    rgb = rgbcolor.split(',')
    strs = '#'
    for i in rgb:
        num = int(i)
        strs += str(hex(num))[-2:].replace('x', '0').upper()
    return strs
