import copy
import os
import platform
import re
import stat
import sys
from pathlib import Path

import numpy as np
from importlib.metadata import PackageNotFoundError, version as package_version
from importlib.util import find_spec

ROOT = os.path.dirname(os.path.dirname(__file__))


def about_details(version):
    """Product and runtime information shown by both interfaces."""
    wx_version = getattr(sys.modules.get("wx"), "VERSION_STRING", None)
    if wx_version is None:
        try:
            wx_version = package_version("wxPython")
        except PackageNotFoundError:
            wx_version = "Unknown" if find_spec("wx") else "Not installed"
    return (
        ("Version", str(version)),
        ("Maintainer", "nachifur"),
        ("Contact", "nachifur@qq.com"),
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
    release = latest_release(current_version)
    return release["tag_name"] if release else None


def latest_release(current_version):
    """Keep the selected release and its asset digests from the same API response."""
    try:
        import requests
    except ImportError:
        return None

    from ..release_version import is_prerelease, version_key

    try:
        preview = is_prerelease(current_version)
        endpoint = "releases?per_page=30" if preview else "releases/latest"
        response = requests.get(f"https://api.github.com/repos/nachifur/MulimgViewer/{endpoint}", timeout=5)
        if response.status_code == 200:
            releases = response.json() if preview else [response.json()]
            newer = []
            for release in releases:
                if release.get("draft") or (release.get("prerelease") and not preview):
                    continue
                tag = release.get("tag_name", "")
                try:
                    value = tag.removeprefix("v")
                    key = version_key(value)
                    if (preview or not is_prerelease(value)) and key > version_key(current_version):
                        newer.append((key, release))
                except (ValueError, TypeError, AttributeError):
                    continue
            if newer:
                return max(newer, key=lambda item: item[0])[1]
    except (requests.exceptions.RequestException, OSError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def local_file_destination(directory, name, suffix, invalid_name):
    if not isinstance(name, str) or not name or any(character in name for character in '/\\:'):
        raise ValueError(invalid_name)
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('Choose output dir')
    path = directory / name
    if not path.suffix and not name.endswith('.'):
        return path.with_suffix(suffix)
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


_PICKER_NUMBER = re.compile(r'([0-9]+)')


def _picker_path(base, text, *, allow_new_file=False):
    literal = base / Path(text).expanduser()
    expanded_text = os.path.expandvars(text)
    if expanded_text == text or literal.exists():
        return literal
    # Resolve real filesystem paths while preserving names containing a literal variable.
    expanded = base / Path(expanded_text).expanduser()
    if expanded.exists():
        return expanded
    if allow_new_file and expanded.parent != literal.parent and expanded.parent.is_dir():
        return expanded
    return literal


class PickerLocations:
    """Remember the last confirmed folder per picker and input type."""

    def __init__(self):
        self._locations = {}

    @staticmethod
    def _key(purpose, mode, video):
        if purpose == 'export':
            purpose = 'output'
        if purpose in ('open', 'manual', 'parallel-list'):
            return purpose, mode, video
        return purpose,

    def initial(self, purpose, mode=None, video=None, preferred=''):
        remembered = self._locations.get(self._key(purpose, mode, video))
        for candidate in (preferred, remembered):
            if candidate:
                try:
                    folder = _picker_path(Path.cwd(), str(candidate))
                    if folder.is_dir():
                        return str(folder.resolve())
                except (OSError, ValueError, RuntimeError):
                    pass
        return str(Path.home())

    def remember(self, purpose, path, mode=None, video=None):
        try:
            selected = Path(path).expanduser()
            folder = selected if selected.is_dir() else selected.parent
            if folder.is_dir():
                self._locations[self._key(purpose, mode, video)] = str(folder.resolve())
        except (OSError, ValueError, RuntimeError):
            pass


def resolve_picker_save_target(path, base, filename):
    if not path:
        raise ValueError('Enter a path')
    target = _picker_path(base, path, allow_new_file=True)
    typed = path
    if target.is_dir():
        if not filename:
            return {'directory': str(target.resolve(strict=True)), 'name': ''}
        target = _picker_path(target, filename, allow_new_file=True)
        if target.is_dir():
            return {'directory': str(target.resolve(strict=True)), 'name': '', 'navigate': True}
        typed = filename
    if typed.endswith(os.sep) or (os.altsep and typed.endswith(os.altsep)):
        raise ValueError('Choose a folder')
    directory = target.parent.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError('Choose a folder')
    return {'directory': str(directory), 'name': target.name}


def create_picker_folder(directory, name):
    if (not isinstance(name, str) or not name.strip() or name in ('.', '..')
            or (os.name == 'nt' and name.endswith((' ', '.')))
            or any(character in name for character in '/\\:\0')):
        raise ValueError('Invalid folder name')
    if not directory.is_dir():
        raise ValueError('Choose a folder')
    child = directory / name
    try:
        child.mkdir()
    except FileExistsError:
        raise ValueError('Folder already exists') from None
    return {'path': str(child)}


def browse_local_sources(data):
    from heapq import nlargest, nsmallest
    from .video_source import VIDEO_EXTENSIONS
    raw = str(data.get('path') or '').strip().strip('"')
    base = Path(data.get('base') or Path.cwd())
    if data.get('save_target') is True:
        filename = str(data.get('name') or '').strip().strip('"')
        return resolve_picker_save_target(raw, base, filename)
    target = (_picker_path(base, raw) if raw else Path.home()).resolve(strict=True)
    if 'create_folder' in data:
        return create_picker_folder(target, data['create_folder'])
    is_folder = target.is_dir()
    kind = data.get('kind', 'all')
    if data.get('resolve_only') or not is_folder:
        if not is_folder and not target.is_file():
            raise ValueError('Choose a regular file or folder')
        return dict(path=str(target), directory=is_folder)
    directory = target
    offset = max(0, int(data.get('offset', 0)))
    order = data.get('sort', 'name-asc')
    if order not in ('name-asc', 'name-desc', 'modified-asc', 'modified-desc'):
        raise ValueError('Invalid file sort order')
    by_modified = order.startswith('modified')
    descending = order.endswith('desc')

    search_key = 'name_search' if 'name_search' in data else 'folder_search'
    name_search = data.get(search_key, '')
    if not isinstance(name_search, str):
        raise ValueError('Invalid file search')
    name_search = name_search.strip()
    search_term = name_search.casefold()
    folders_only = kind == 'folder' or bool(search_term and search_key == 'folder_search')
    extensions = {'list': ('.txt', '.csv'), 'video': VIDEO_EXTENSIONS,
                  'config': ('.json',), 'workbook': ('.xlsx',)}.get(kind)

    def visible_entries():
        pending = [directory]
        while pending:
            parent = pending.pop()
            try:
                with os.scandir(parent) as listing:
                    for entry in listing:
                        try:
                            folder = entry.is_dir()
                            if not folder and (folders_only or
                                               extensions is not None and not entry.name.lower().endswith(extensions)):
                                continue
                            attributes = entry.stat(follow_symlinks=False).st_file_attributes if os.name == 'nt' else 0
                            if (attributes & stat.FILE_ATTRIBUTE_HIDDEN or
                                    os.name != 'nt' and entry.name.startswith('.')):
                                continue
                            if search_term:
                                if folder and not entry.is_symlink() and not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                                    pending.append(entry.path)
                                if search_term not in entry.name.casefold():
                                    continue
                            modified = entry.stat().st_mtime_ns if by_modified else 0
                        except OSError:
                            continue
                        name = os.path.relpath(entry.path, directory) if search_term else entry.name
                        yield name, folder, modified
            except OSError:
                if parent == directory:
                    raise

    def sort_key(item):
        name, folder, modified = item
        group = folder if descending else not folder
        folded = os.path.basename(name).casefold()
        parts = _PICKER_NUMBER.split(folded)
        natural = tuple(int(part) if index % 2 else part for index, part in enumerate(parts))
        return group, modified, natural, folded, name

    selection = data.get('select_files') is True
    remaining = data.get('remaining') is True
    seek = data.get('seek')
    match = None
    more = None
    if selection or remaining or seek:
        entries = sorted(visible_entries(), key=sort_key, reverse=descending)
        if selection:
            return {'paths': [str(directory / name) for name, folder, _ in entries if not folder]}
        if seek:
            if seek == 'last':
                match = len(entries) - 1 if entries else None
            elif seek == 'prefix':
                prefix = str(data.get('prefix', '')).casefold()
                after = data.get('after')
                start = next((i + 1 for i, row in enumerate(entries) if row[0] == after), 0)
                match = next((i for i in range(start, len(entries)) if entries[i][0].casefold().startswith(prefix)),
                             None)
                if match is None:
                    match = next((i for i in range(start) if entries[i][0].casefold().startswith(prefix)), None)
            else:
                raise ValueError('Invalid directory navigation')
            if match is None:
                return {'match': None}
            offset = (match // 200) * 200
            match -= offset
        if remaining and data.get('through') is not None:
            end = max(offset, int(data['through']))
            more = end < len(entries)
            entries = entries[offset:end]
        else:
            entries = entries[offset:]
    elif descending:
        entries = nlargest(offset + 201, visible_entries(), key=sort_key)[offset:]
    else:
        entries = nsmallest(offset + 201, visible_entries(), key=sort_key)[offset:]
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
    if more is None:
        more = not remaining and len(entries) > 200
    result = dict(path=str(directory), parent=str(directory.parent), locations=list(dict.fromkeys(locations)),
                  more=more, previous_offset=max(0, offset - 200) if offset else None,
                  entries=[dict(name=name, path=str(directory / name), directory=is_dir)
                           for name, is_dir, _ in (entries if remaining else entries[:200])])
    if seek:
        result.update(offset=offset, match=match)
    if name_search:
        result[search_key] = name_search
    return result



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
