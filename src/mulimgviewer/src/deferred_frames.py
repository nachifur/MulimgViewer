"""Bounded, immutable native-video thumbnails for an unedited preview window."""
import os
import threading
import weakref
from dataclasses import dataclass
from uuid import uuid4

from PIL import Image

from .canvas import CachedImageInfo


def source_version(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def require_source_version(path, expected):
    if expected is not None and source_version(path) != expected:
        raise ValueError(f'Video file changed. Reopen the video before using this frame: {path}')


@dataclass(frozen=True)
class DeferredFrame:
    header: CachedImageInfo
    preview: Image.Image
    signature: str
    video: int
    index: int
    token: tuple


class DeferredPage:
    """Own references until a page finishes, even after its window retires."""
    def __init__(self, frames, fallback):
        self.frames = frames
        self.fallback = fallback

    def signature(self, path):
        frame = self.frames.get(os.path.normpath(path))
        return frame.signature if frame else None

    def pixel(self, key):
        if isinstance(key, tuple) and len(key) >= 2:
            frame = self.frames.get(os.path.normpath(key[1]))
            if frame:
                if key[0] == 'header':
                    return frame.header
                if key[0] == 'preview' and key[2:] == (frame.preview.size, int(Image.BICUBIC)):
                    return frame.preview
        return self.fallback(key)


class DeferredFrames:
    def __init__(self):
        self.lock = threading.RLock()
        self.frames = {}
        self.limit = self.bytes = 0

    def configure(self, limit):
        with self.lock:
            self.limit = limit
            if self.bytes > limit:
                self.frames.clear()
                return True
            return False

    @staticmethod
    def _release(owner, weight):
        cache = owner()
        if cache is not None:
            with cache.lock:
                cache.bytes -= weight

    def put(self, path, image, preview, video, index, token):
        path = os.path.normpath(path)
        weight = 1024 + 2 * len(path) + 4 * preview.width * preview.height
        with self.lock:
            if self.bytes + weight > self.limit:
                return False
            frame = DeferredFrame(CachedImageInfo(image.size, image.mode), preview,
                                  uuid4().hex, video, index, token)
            # Retired pages may still own a reference. Charge those pixels
            # until the last reader releases its immutable frame.
            self.bytes += weight
            weakref.finalize(frame, self._release, weakref.ref(self), weight)
            self.frames[path] = frame
            return True

    def get(self, path):
        with self.lock:
            return self.frames.get(os.path.normpath(path))

    def discard(self, path):
        with self.lock:
            self.frames.pop(os.path.normpath(path), None)

    def prune(self, allowed):
        with self.lock:
            for path in self.frames.keys() - allowed:
                del self.frames[path]

    def page(self, paths, token, fallback):
        with self.lock:
            frames = {}
            for path in paths:
                path = os.path.normpath(path)
                frame = self.frames.get(path)
                if frame and frame.token == token:
                    frames[path] = frame
            return DeferredPage(frames, fallback) if frames else None
