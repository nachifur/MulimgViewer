"""Map dropped filesystem paths to the existing source modes."""
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .video_source import VIDEO_EXTENSIONS


def dropped_source(paths, mode, video):
    paths = [Path(path).expanduser() for path in paths]
    if not paths or any(not path.is_absolute() for path in paths):
        raise ValueError('Enter one local path per line')
    paths = [path.resolve(strict=True) for path in paths]
    folders = [path for path in paths if path.is_dir()]
    videos = [path for path in paths if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS]
    lists = [path for path in paths if path.is_file() and path.suffix.lower() in ('.txt', '.csv')]
    if len(paths) == 1 and lists:
        return 3, video, paths
    if len(videos) == len(paths):
        return (0 if len(paths) == 1 else 2), True, paths
    if len(folders) == len(paths):
        if video:
            # Keep roots for background discovery and subsequent refreshes.
            return 1, True, paths
        if len(paths) > 1 or mode == 2:
            return 2, False, paths
        return (1 if mode == 1 else 0), False, paths
    if all(path.is_file() and path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff')
           for path in paths):
        # Image browsing uses source directories, including when launched with an image path.
        directories = list(dict.fromkeys(path.parent for path in paths))
        return (0 if len(directories) == 1 else 2), False, directories
    raise ValueError('Drop only folders, only images, only videos, or one file list.')


def dropped_path_text(text, *, uri_list):
    paths = []
    for line in text.splitlines():
        line = line.strip().removeprefix('\ufeff')
        if not line or (uri_list and line.startswith('#')):
            continue
        if len(line) > 1 and line[0] == line[-1] and line[0] in ('"', "'"):
            line = line[1:-1]
        if uri_list or line.lower().startswith('file:'):
            uri = urlsplit(line)
            if uri.scheme != 'file' or uri.netloc.lower() not in ('', 'localhost') or uri.query or uri.fragment:
                raise ValueError('Enter one local path per line')
            line = url2pathname(uri.path)
        paths.append(line)
    return paths
