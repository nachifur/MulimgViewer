"""Lossless RGB and RGBA cache encoding with a bounded PNG Up filter."""
from io import BytesIO
from struct import pack

import numpy as np
from PIL.PngImagePlugin import putchunk

try:
    from isal import isal_zlib
except (ImportError, OSError):
    isal_zlib = None


def _write_data(output, data):
    """Keep large IDAT checksums on the accelerated compression path."""
    output.write(pack('>I4s', len(data), b'IDAT'))
    output.write(data)
    output.write(pack('>I', isal_zlib.crc32(data, isal_zlib.crc32(b'IDAT'))))


def _encode(output, width, height, channels, pixels, checkpoint=None, *, limit):
    """Filter strips so scratch space does not grow with the frame height."""
    row_bytes = width * channels
    block = max(1, limit // row_bytes)
    compressor = isal_zlib.compressobj(1) if height > block else None
    output.write(b'\x89PNG\r\n\x1a\n')
    putchunk(output, b'IHDR', pack('>IIBBBBB', width, height, 8, 2 if channels == 3 else 6, 0, 0, 0))
    previous = None
    storage = np.empty((min(height, block), row_bytes + 1), dtype=np.uint8)
    storage[:, 0] = 2  # Up, with a zero predecessor on the first row.
    for top in range(0, height, block):
        if checkpoint is not None:
            checkpoint()
        stop = min(height, top + block)
        raw = pixels(top, stop)
        filtered = storage[:stop - top]
        if previous is None:
            filtered[0, 1:] = raw[0]
        else:
            np.subtract(raw[0], previous, out=filtered[0, 1:])
        np.subtract(raw[1:], raw[:-1], out=filtered[1:, 1:])
        if compressor is None:
            putchunk(output, b'IDAT', isal_zlib.compress(filtered, 1))
        else:
            previous = raw[-1].copy()
            data = compressor.compress(filtered)
            if data:
                _write_data(output, data)
    if compressor is not None:
        _write_data(output, compressor.flush())
    putchunk(output, b'IEND')


def encode_rgb_plane(frame):
    """Read PyAV's padded rows directly, without packing a second RGB copy."""
    if isal_zlib is None:
        return None
    plane = frame.planes[0]
    try:
        rows = np.ndarray((frame.height, frame.width * 3), dtype=np.uint8,
                          buffer=plane, strides=(plane.line_size, 1))
    except (ValueError, TypeError, BufferError):
        return None
    with BytesIO() as output:
        try:
            # A strided view already owns no additional input pixels. Larger
            # strips reduce Python callbacks when many 4K streams compete.
            _encode(output, frame.width, frame.height, 3, lambda a, b: rows[a:b],
                    limit=16 * 1024**2)
        except isal_zlib.error:
            return None
        return output.getvalue()


def save_preview_png(image, output, checkpoint=None):
    """Leave palettes, metadata, uncommon modes and small icons to Pillow."""
    if (isal_zlib is None or image.mode not in ('RGB', 'RGBA') or image.info
            or image.width * image.height < 128 * 128):
        return False

    rows = image._packed_rows() if hasattr(image, '_packed_rows') else None

    def pixels(top, stop):
        if rows is not None:
            return rows[top:stop]
        with image.crop((0, top, image.width, stop)) as strip:
            return np.frombuffer(strip.tobytes(), dtype=np.uint8).reshape(stop - top, -1)

    if not hasattr(output, 'write'):
        with open(output, 'wb') as stream:
            return save_preview_png(image, stream, checkpoint)
    if not getattr(output, 'seekable', lambda: False)():
        return False
    start = output.tell()
    try:
        limit = 4 * 1024**2 if checkpoint is None else 1024**2
        _encode(output, image.width, image.height, len(image.mode), pixels, checkpoint, limit=limit)
    except isal_zlib.error:
        # Our cache files are write-only destinations. Discard partial
        # chunks before Pillow retries, preserving cancellation and I/O errors.
        output.seek(start)
        output.truncate()
        return False
    return True
