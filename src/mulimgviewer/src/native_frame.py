"""Short-lived decoder frames and read-only RGBX preview buffers."""
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum

from PIL import Image

try:
    from av.sidedata.sidedata import SideDataContainer
except (ImportError, OSError):
    SideDataContainer = None


def frame_side_data(frame):
    # PyAV caches frame.side_data on the frame. The container owns the
    # frame in turn, pinning its full decoder surface until cyclic GC.
    # A short-lived view reads the same data without creating that cycle.
    if SideDataContainer is not None:
        try:
            return SideDataContainer(frame)
        except (TypeError, AttributeError):
            pass
    return frame.side_data


def iter_frame_side_data(frame):
    """Iterate payloads on PyAV versions returning either data or type keys."""
    container = frame_side_data(frame)
    for item in container:
        yield container[item] if isinstance(item, Enum) else item


@dataclass(frozen=True)
class NativeSource:
    path: str
    version: tuple
    stream_index: int
    aspect_ratio: object
    colors: tuple

    @staticmethod
    def signature(path):
        stat = os.stat(path)
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    @classmethod
    def capture(cls, path, stream):
        try:
            version = cls.signature(path)
        except OSError:
            return None  # A non-file input cannot be validated for reuse.
        codec = stream.codec_context
        if getattr(codec, 'is_hwaccel', False):
            return None  # Never pin hardware surfaces in the software cache.
        return cls(path, version, stream.index, stream.sample_aspect_ratio,
                   tuple(getattr(codec, name, None) for name in _COLOR_FIELDS))


_COLOR_FIELDS = ('colorspace', 'color_range', 'color_primaries', 'color_trc', 'chroma_location')


@dataclass(frozen=True)
class NativeFrame:
    """Own the AVFrame, including its original planes, PTS and side data."""
    source: NativeSource
    index: int
    frame: object
    size_bytes: int

    @property
    def planes(self):
        return tuple(memoryview(p).toreadonly() for p in self.frame.planes)

    @property
    def metadata(self):
        # Extract on demand. Stream defaults stay separate from frame tags.
        f = self.frame
        return dict(
            format=f.format.name, size=(f.width, f.height), pts=f.pts, dts=f.dts,
            time_base=f.time_base, rotation=getattr(f, 'rotation', None),
            aspect_ratio=getattr(f, 'sample_aspect_ratio', None),
            components=tuple((c.plane, c.width, c.height, c.bits, c.is_alpha)
                             for c in f.format.components),
            strides=tuple(p.line_size for p in f.planes),
            colors={name: getattr(f, name, None) for name in _COLOR_FIELDS},
            stream_colors=dict(zip(_COLOR_FIELDS, self.source.colors)),
            side_data=tuple((item.type.name, bytes(item)) for item in iter_frame_side_data(f)))


class NativeFrames:
    """Byte-limited recent software frames, partitioned by decoder instance."""

    def __init__(self):
        self._lock = threading.Lock()
        self._recent = OrderedDict()
        self.limit = self.bytes = 0

    def configure(self, limit):
        with self._lock:
            self.limit = max(0, int(limit))
            self._trim()

    def _trim(self):
        while self.bytes > self.limit:
            owner = next(iter(self._recent))
            frames = self._recent[owner]
            self.bytes -= frames.popitem(last=False)[1].size_bytes
            if not frames:
                del self._recent[owner]

    def discard(self, owner):
        with self._lock:
            for frame in self._recent.pop(owner, {}).values():
                self.bytes -= frame.size_bytes

    def put(self, owner, source, index, frame):
        if source is None or not self.limit:
            return
        # Count padded rows and attached payloads, not width*height*bpp.
        weight = sum(p.buffer_size for p in frame.planes)
        if not weight:
            return
        weight += 1024 + sum(item.buffer_size for item in iter_frame_side_data(frame))
        with self._lock:
            if weight > self.limit:
                return
            frames = self._recent.setdefault(owner, OrderedDict())
            self._recent.move_to_end(owner)
            if index in frames:
                self.bytes -= frames.pop(index).size_bytes
            elif len(frames) >= 2:
                self.bytes -= frames.popitem(last=False)[1].size_bytes
            frames[index] = NativeFrame(source, index, frame, weight)
            self.bytes += weight
            self._trim()

    def get(self, owner, index):
        with self._lock:
            frames = self._recent.get(owner)
            if not frames or index not in frames:
                return None
            frames.move_to_end(index)
            self._recent.move_to_end(owner)
            native = frames[index]
        if native.source.signature(native.source.path) != native.source.version:
            raise ValueError('Video changed while a decoded frame was retained')
        return native


class NativePreview:
    """Map a padded RGBX plane for resizing. X is padding, never alpha."""
    mode = 'RGB'

    def __init__(self, rgbx):
        self._owner = rgbx
        self.size = self.width, self.height = rgbx.width, rgbx.height
        plane = rgbx.planes[0]
        stride = plane.line_size
        if stride < 4 * self.width or plane.buffer_size < stride * self.height:
            raise ValueError('Unsupported RGBX stride')
        self._view = Image.frombuffer(
            'RGBX', self.size, memoryview(plane).toreadonly(), 'raw', 'RGBX', stride, 1)
        if not self._view.readonly:
            raise ValueError('Pillow cannot share this RGBX plane')

    def resize(self, *args, **kwargs):
        return self._view.resize(*args, **kwargs).convert('RGB')

    def to_image(self):
        return self._view.convert('RGB')
