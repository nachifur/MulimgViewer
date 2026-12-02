"""Shared image format and compression policies for preview caches and export."""
from contextlib import contextmanager
from io import BytesIO
import math
from shutil import disk_usage
import zlib


JPG = 0
PNG = 1
PDF = 2
ORDER = 'jpg,png,pdf'

# Alternative input combinations that make each setting applicable.
SAVE_CONTROL_CONDITIONS = {
    'png_compression': ({'save_format': 1},),
    'pdf_compression': ({'save_format': 2},),
    'save_quality': ({'save_format': 0}, {'save_format': 2, 'pdf_compression': 1}),
    'move_file': ({'video_mode': False, 'loaded_video': False},),
}

LEGACY_TO_CURRENT = {0: PNG, 1: PDF, 2: JPG}


PNG_LEVELS = (1, 6, 9)
PNG_CHOICES = ('Fast', 'Balanced', 'Smaller file')
CACHE_FORMAT_CHOICES = ('JPG (lossy)', 'PNG (lossless)', 'Auto')
CACHE_POLICY_FIELDS = ('cache_save_format', 'cache_quality_follow_save', 'cache_jpg_quality',
                       'cache_png_compression_follow_save', 'cache_png_compression', 'png_compression',
                       'save_quality', 'cache_frames', 'cache_multiplier', 'parallel_sequential',
                       'parallel_to_sequential', 'row_col_one_img', 'row_col')


def cache_png_level(owner):
    return getattr(owner, 'cache_png_compression_level', PNG_LEVELS[0])


def cache_png_options(level):
    if level == PNG_LEVELS[0]:
        return dict(compress_level=level, compress_type=zlib.Z_RLE)
    return dict(compress_level=level)


def cache_policy(options, root, window_pixels):
    """Choose an on-disk cache policy from the estimated peak window."""
    selection = options['cache_save_format']
    if not 0 <= selection < len(CACHE_FORMAT_CHOICES):
        raise ValueError('Invalid setting: cache_save_format')
    if not 0 <= options['cache_png_compression'] < len(PNG_LEVELS):
        raise ValueError('Invalid setting: cache_png_compression')
    follow_jpg = options['cache_quality_follow_save']
    follow_png = options['cache_png_compression_follow_save']
    quality = options['save_quality'] if follow_jpg else options['cache_jpg_quality']
    level = PNG_LEVELS[options['png_compression'] if follow_png else options['cache_png_compression']]
    free = None
    fast_bytes = window_pixels * 3
    compact_bytes = window_pixels * 3 // 2
    if selection == 2:
        try:
            free = disk_usage(root).free
        except OSError:
            pass
        # Leave headroom for other sessions and temporary writes.
        budget = free // 4 if free is not None else 0
        if not follow_png:
            level = PNG_LEVELS[0] if fast_bytes <= budget else PNG_LEVELS[1]
        selection = int((fast_bytes if level == PNG_LEVELS[0] else compact_bytes) <= budget)
    size = (fast_bytes if level == PNG_LEVELS[0] else compact_bytes) if selection else (
        window_pixels * (100 + 3 * quality) // 400)
    return dict(format=selection, png_level=level, png_label=PNG_CHOICES[PNG_LEVELS.index(level)],
                jpg_quality=quality, auto=options['cache_save_format'] == 2,
                jpg_independent=not follow_jpg, png_independent=not follow_png,
                estimated_bytes=size, free_bytes=free)


# Cache format selection
def cache_extension(config):
    return 'png' if getattr(config,'cache_save_format',0)==1 else 'jpeg'


def resolve_cache_format(selection,save_format=0,output_scale=(1,1)):
    """Resolve export scratch encoding from the captured output settings."""
    if selection!=2:return 1 if selection==1 else 0
    try:
        scales=tuple(float(value) for value in output_scale)
        return int(save_format in (1,2) and len(scales)==2
                   and all(math.isfinite(value) and value>=1 for value in scales))
    except (TypeError,ValueError):return 0


def manager_cache_format(manager,save_format=None):
    if save_format is None and hasattr(manager, 'resolved_cache_format'):
        return manager.resolved_cache_format
    params=getattr(manager,'layout_params',())
    selection=params[41] if len(params)>41 else getattr(manager,'cache_save_format',0)
    output=(params[35] if len(params)>35 else 0) if save_format is None else save_format
    scale=params[5] if len(params)>5 else (1,1)
    return resolve_cache_format(selection,output,scale)


def lossless_export(manager,save_format=None):
    params=manager.layout_params
    return (manager_cache_format(manager,save_format)==1 and (params[35] if save_format is None else save_format) in (1,2)
        and all(float(scale)>=1 for scale in params[5]))


# JPEG quality for Pillow and FFmpeg
DEFAULT_QUALITY = 100


def jpeg_quality(owner):
    params=getattr(owner,'layout_params',())
    value=params[42] if len(params)>42 else getattr(owner,'save_quality',DEFAULT_QUALITY)
    try:return max(0,min(100,int(value)))
    except (TypeError,ValueError,OverflowError):return DEFAULT_QUALITY


def ffmpeg_jpeg_options(owner):
    # MJPEG uses a quantizer rather than Pillow's 0..100 quality scale.
    # Map monotonically; 1 is its best quality, 31 its lowest.
    return {'q:v':1+round(30*(100-jpeg_quality(owner))/100),'pix_fmt':'yuvj444p'}


def ffmpeg_jpeg_args(owner):
    return [part for key,value in ffmpeg_jpeg_options(owner).items() for part in ('-'+key,str(value))]


def cache_quality(owner):
    value=getattr(owner,'cache_jpeg_quality',None)
    if value is None:return jpeg_quality(owner)
    try:return max(0,min(100,int(value)))
    except (TypeError,ValueError,OverflowError):return jpeg_quality(owner)


# Export-only compression
def png_level(owner):
    return max(0,min(9,int(getattr(owner,'png_compression_level',6))))


@contextmanager
def pdf_raster(image,owner):
    from reportlab.lib.utils import ImageReader

    if getattr(owner,'pdf_compression',0)!=1:
        yield ImageReader(image)
        return
    from .cache_layout import save_cache_image
    with BytesIO() as stream:
        save_cache_image(image,stream,'jpeg',jpeg_quality=jpeg_quality(owner))
        stream.seek(0)
        reader=ImageReader(stream)
        try:yield reader
        finally:reader._image.close()


def capture_export_encoding(owner,manager):
    if hasattr(owner,'png_compression'):
        manager.png_compression_level=(1,6,9)[owner.png_compression.GetSelection()]
    if hasattr(owner,'pdf_compression'):
        manager.pdf_compression=owner.pdf_compression.GetSelection()
