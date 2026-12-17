"""Layout spacing and bounded text measurement for rendered pages."""
import os
import platform
import struct
import threading
from functools import lru_cache
from pathlib import Path
from PIL import ImageFont
from collections import OrderedDict


# Layout gaps
GROUPS = ('func', 'xy', 'one', 'unit', 'magnifier')
DEFAULT_FUNC_GAP = (10, 10)


def normalize_gaps(values):
    """Keep old XY/One/Unit/magnifier values when adding the Func pair."""
    if isinstance(values, str):
        values = values.split(',')
    values = [int(value) for value in values]
    if len(values) == 8:
        values = list(DEFAULT_FUNC_GAP) + values
    if len(values) != 10:
        raise ValueError('Gap requires five X/Y pairs: Func, XY, One, Unit, magnifier')
    return values


def gap_pair(values, group):
    start = GROUPS.index(group) * 2
    return normalize_gaps(values)[start:start + 2]


def _windows_font_families():
    # EnumFontFamiliesExW returns the localized face names used in saved wx choices.
    import ctypes as ct
    from ctypes import wintypes as wt

    class LogFont(ct.Structure):
        _fields_ = [(name, wt.LONG) for name in ('height', 'width', 'escapement', 'orientation', 'weight')] + [
            (name, wt.BYTE) for name in ('italic', 'underline', 'strikeout', 'charset', 'out_precision',
                                        'clip_precision', 'quality', 'pitch_and_family')] + [('face', wt.WCHAR * 32)]

    callback = ct.WINFUNCTYPE(ct.c_int, ct.POINTER(LogFont), ct.c_void_p, wt.DWORD, wt.LPARAM)
    names = set()

    @callback
    def collect(font, metrics, font_type, param):
        names.add(font.contents.face.casefold())
        return 1

    user = ct.WinDLL('user32')
    user.GetDC.argtypes, user.GetDC.restype = [wt.HWND], wt.HDC
    user.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    enum = ct.WinDLL('gdi32').EnumFontFamiliesExW
    enum.argtypes = [wt.HDC, ct.POINTER(LogFont), callback, wt.LPARAM, wt.DWORD]
    dc = user.GetDC(None)
    if dc:
        try:
            query = LogFont()
            query.charset = 1  # DEFAULT_CHARSET includes all installed writing systems.
            enum(dc, ct.byref(query), collect, 0, 0)
        finally:
            user.ReleaseDC(None, dc)
    return names



def _get_system_font_display_name(font_path):
    try:
        font = ImageFont.truetype(str(font_path), 12)
        family, style = font.getname()
    except Exception:
        return None
    family = family.strip() if family else ""
    style = style.strip() if style else ""
    if not family:
        family = font_path.stem.replace("-", " ").replace("_", " ")
    if style and style.lower() not in ["regular", "normal", "roman"]:
        return f"{family} {style}"
    return family

def _collect_font_items_from_dirs(font_dirs):
    font_items = []
    seen_names = set()
    seen_paths = set()
    valid_suffixes = {".ttf", ".otf", ".ttc"}
    for font_dir in font_dirs:
        font_dir = Path(font_dir)
        if not font_dir.exists():
            continue
        try:
            for font_path in font_dir.rglob("*"):
                if not font_path.is_file():
                    continue
                if font_path.suffix.lower() not in valid_suffixes:
                    continue
                path_str = str(font_path)
                path_key = path_str.lower()
                if path_key in seen_paths:
                    continue
                display_name = _get_system_font_display_name(font_path)
                if not display_name:
                    continue
                name_key = display_name.lower()
                if name_key in seen_names:
                    continue
                seen_paths.add(path_key)
                seen_names.add(name_key)
                font_items.append((display_name, path_str))
        except Exception:
            continue
    return sorted(font_items, key=lambda item: item[0].lower())


@lru_cache(maxsize=1)
def title_font_catalog():
    """Ordered display names and font files shared by controls and renderers."""
    sys_platform = platform.system()
    font_items = []
    if sys_platform == "Windows":
        import winreg
        font_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
        font_names = sorted(_windows_font_families())
        registry_fonts = {}
        reg_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
        user_fonts = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Microsoft/Windows/Fonts"
        for hive, directory in ((winreg.HKEY_LOCAL_MACHINE, font_dir),
                                (winreg.HKEY_CURRENT_USER, user_fonts)):
            try:
                with winreg.OpenKey(hive, reg_path) as key:
                    i = 0
                    while True:
                        try:
                            display_name, font_file, _ = winreg.EnumValue(key, i)
                        except OSError:
                            break
                        i += 1
                        if not isinstance(font_file, str):
                            continue
                        font_path = directory / os.path.expandvars(font_file)
                        if not font_path.is_file() or font_path.suffix.lower() not in {".ttf", ".otf", ".ttc"}:
                            continue
                        clean_name = display_name.replace(" (TrueType)", "").replace(" (OpenType)", "")
                        registry_fonts[clean_name.lower()] = (clean_name, str(font_path))
            except OSError:
                continue
        for name in font_names:
            item = registry_fonts.get(name.lower())
            if item:
                font_items.append(item)
        # Keep the previous native order, but make local bold/italic styles
        # and per-user installations available even if GDI lists families only.
        seen = {label.casefold() for label, _ in font_items}
        font_items.extend(item for name, item in sorted(registry_fonts.items()) if name not in seen)
        seen = {label.casefold() for label, _ in font_items}
        font_items.extend(item for item in _collect_font_items_from_dirs((user_fonts,))
                          if item[0].casefold() not in seen)
    elif sys_platform == "Linux":
        font_dirs = [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".fonts",
            Path.home() / ".local" / "share" / "fonts",
        ]
        font_items = _collect_font_items_from_dirs(font_dirs)
    elif sys_platform == "Darwin":
        font_dirs = [
            Path("/System/Library/Fonts"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
        ]
        font_items = _collect_font_items_from_dirs(font_dirs)
    # Keep native indices stable. Append bundled files for older browser preferences.
    known_paths = {os.path.normcase(path) for _, path in font_items}
    names = {label.casefold() for label, _ in font_items}
    for path in bundled_title_fonts():
        if os.path.normcase(str(path)) in known_paths:
            continue
        prefix, _, name = path.stem.partition('_')
        label = (name if prefix.isdecimal() and name else path.stem).replace('-', ' ')
        if label.casefold() in names:
            label += ' (bundled)'
        names.add(label.casefold())
        font_items.append((label, str(path)))
    return tuple(font_items)


def bundled_title_fonts():
    directory = Path(__file__).resolve().parents[1] / 'font' / 'using'
    # Only the separately licensed, documented fallback fonts are distributed.
    return [directory / name for name in ('07_Fira-Code.ttf', '10_WenQuanYi-Micro-Hei.ttf')
            if (directory / name).is_file()]


def legacy_browser_title_fonts():
    """Preserve the numeric order of browser preferences saved before v4."""
    directory = Path(__file__).resolve().parents[1] / 'font' / 'using'
    return [directory / name for name in (
        '01_Arial.ttf', '02_Arial-Bold.ttf', '03_Arial-Italic.ttf',
        '04_Calibri-Light.ttf', '05_Calibri-Italic.ttf', '06_Calibri-Bold.ttf',
        '07_Fira-Code.ttf', '09_Times-New-Roman.ttf', '10_WenQuanYi-Micro-Hei.ttf')]


def title_font_index(fonts, label, path=None):
    """Resolve saved names and old bundled filenames against installed fonts."""
    if not fonts:
        return 0
    if path is not None:
        for index, (_, installed) in enumerate(fonts):
            if os.path.normcase(str(path)) == os.path.normcase(str(installed)):
                return index
        label = Path(path).stem.partition('_')[2] or label
    def key(name):
        return ''.join(c for c in str(name).casefold().removesuffix(' (bundled)') if c.isalnum())
    wanted = key(label)
    aliases = {'song': 'simsun', 'calibriitalic': 'calibrilightitalic'}
    wanted = aliases.get(wanted, wanted)
    for index, (name, _) in enumerate(fonts):
        if aliases.get(key(name), key(name)) == wanted:
            return index
    # An unavailable font must not select an unrelated historical index.
    for index, (name, _) in enumerate(fonts):
        if key(name) == 'wenquanyimicrohei':
            return index
    return 0


def load_title_font(paths, index, size):
    """Load the preferred local font, then try known offline fallbacks."""
    selected = paths[index] if 0 <= index < len(paths) else None
    candidates = ([selected] if selected else []) + bundled_title_fonts() + list(paths)
    for path in dict.fromkeys(map(str, candidates)):
        try:
            return ImageFont.truetype(path, size), path
        except (OSError, ValueError):
            continue
    try:
        return ImageFont.load_default(size=size), ''
    except TypeError:  # Pillow before scalable default fonts.
        return ImageFont.load_default(), ''


def pdf_font_embedding_allowed(path):
    """Check the selected face's OpenType embedding flags before subsetting."""
    try:
        with Path(path).open('rb') as source:
            header = source.read(12)
            if header[:4] == b'ttcf':
                offset = struct.unpack('>I', source.read(4))[0]
                source.seek(offset)
                header = source.read(12)
            count = struct.unpack_from('>H', header, 4)[0]
            for _ in range(count):
                tag, _, offset, length = struct.unpack('>4sIII', source.read(16))
                if tag != b'OS/2':
                    continue
                if length < 10:
                    return False
                source.seek(offset + 8)
                flags = struct.unpack('>H', source.read(2))[0]
                # Only installable, preview/print or editable embedding.
                # ReportLab subsets fonts, so reject no-subsetting/bitmap-only.
                return flags in (0, 4, 8, 12)
    except (OSError, ValueError, struct.error):
        pass
    return False


# Font measurements and masks
_lock=threading.Lock()
_metrics=OrderedDict()
_limit=1024
_masks=OrderedDict()
_mask_bytes=0
_mask_limit=8*1024**2


def _key(value):
    if isinstance(value,(list,tuple)):return tuple(_key(v) for v in value)
    return value


class MeasuredFont(ImageFont.FreeTypeFont):
    def __setstate__(self,state):
        super().__setstate__(state)
        self._metric_identity=(str(self.path),self.size,self.index,self.encoding,self.layout_engine)

    @classmethod
    def wrap(cls,font):
        if not isinstance(font,ImageFont.FreeTypeFont):return font
        result=object.__new__(cls)
        result.__dict__.update(font.__dict__)
        result._metric_identity=(str(font.path),font.size,font.index,font.encoding,font.layout_engine)
        return result

    def _measure(self,method,text,args,kwargs):
        original=getattr(super(),method)
        if not isinstance(text,str) or len(text)>512:
            return original(text,*args,**kwargs)
        key=(self._metric_identity,method,text,args,tuple(sorted(kwargs.items())))
        try:hash(key)
        except TypeError:return original(text,*args,**kwargs)
        with _lock:
            if key in _metrics:
                _metrics.move_to_end(key)
                return _metrics[key]
        value=original(text,*args,**kwargs)
        with _lock:
            _metrics[key]=value
            while len(_metrics)>_limit:_metrics.popitem(last=False)
        return value

    def getbbox(self,text,*args,**kwargs):
        return self._measure('getbbox',text,args,kwargs)

    def getlength(self,text,*args,**kwargs):
        return self._measure('getlength',text,args,kwargs)

    def getmask2(self,text,*args,**kwargs):
        # Pillow mutates color glyphs after getmask2; only share read-only
        # monochrome masks. Limit both byte retention and dictionary entries.
        global _mask_bytes
        mode=args[0] if args else kwargs.get('mode','')
        if mode=='RGBA' or not isinstance(text,str) or len(text)>512:
            return super().getmask2(text,*args,**kwargs)
        key=(self._metric_identity,text,_key(args),tuple((k,_key(v)) for k,v in sorted(kwargs.items())))
        try:hash(key)
        except TypeError:return super().getmask2(text,*args,**kwargs)
        with _lock:
            if key in _masks:
                _masks.move_to_end(key)
                return _masks[key][0]
        result=super().getmask2(text,*args,**kwargs)
        weight=result[0].size[0]*result[0].size[1]*4
        if weight>_mask_limit:return result
        with _lock:
            previous=_masks.pop(key,None)
            if previous is not None:_mask_bytes-=previous[1]
            _masks[key]=(result,weight);_mask_bytes+=weight
            while _mask_bytes>_mask_limit or len(_masks)>_limit:
                _,(_,removed)=_masks.popitem(last=False);_mask_bytes-=removed
        return result


def layout_parameters(value, manager, config, points, colors, fonts, output, make_colour, *, magnifier):
    """Build the common image layout from either frontend's setting values."""
    import math
    from .data import auto_title_fields

    def pair(name, convert):
        text = value(name)
        try:
            values = [convert(value) for value in text.split(',')]
            if len(values) != 2 or not all(math.isfinite(value) for value in values):
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f'{name}: expected two comma-separated numbers; received {text!r}') from None
        return values
    row_col = pair('row_col', int)
    row_col_one_img = pair('row_col_one_img', int)

    automatic_row_col=row_col==[-1,-1]
    if automatic_row_col:row_col=list(manager.layout_advice())
    if len(row_col)!=2 or any(value<=0 for value in row_col):
        raise ValueError('row_col: use two positive integers or -1,-1 for automatic layout')
    if any(value<=0 for value in row_col_one_img):
        raise ValueError('row_col_one_img: use two positive integers')

    row_col_img_unit = pair('row_col_img_unit', int)
    magnifer_row_col = pair('magnifer_row_col', int)

    gap = normalize_gaps(value('gap'))

    show_scale = pair('show_scale', float)
    output_scale = pair('output_scale', float)
    img_resolution = pair('img_resolution', int)
    magnifer_resolution = pair('magnifer_resolution', int)
    magnifier_show_scale = pair('magnifier_show_scale', float)
    magnifier_out_scale = pair('magnifier_out_scale', float)

    if value('checkBox_auto_draw_color'):
        # 10 colors built into the software
        color_list = [
            make_colour(217, 26, 42, int(85/100*255)),
            make_colour(147, 81, 166, int(65/100*255)),
            make_colour(85, 166, 73, int(65/100*255)),
            make_colour(242, 229, 48, int(95/100*255)),
            make_colour(242, 116, 5, int(95/100*255)),
            make_colour(242, 201, 224, int(95/100*255)),
            make_colour(36, 132, 191, int(75/100*255)),
            make_colour(65, 166, 90, int(65/100*255)),
            make_colour(214, 242, 206, int(95/100*255)),
            make_colour(242, 163, 94, int(95/100*255))]
        num_box = len(points)
        if num_box <= len(color_list):
            colors = color_list[0:num_box]
        else:
            colors = [color_list[i % len(color_list)] for i in range(num_box)]

    color = colors

    line_width = pair('line_width', int)

    title_setting = [value('title_auto'),                     # 0
                     value('title_show'),                     # 1
                     value('title_down_up'),                  # 2
                     value('title_show_parent'),              # 3
                     value('title_show_prefix'),              # 4
                     value('title_show_name'),                # 5
                     value('title_show_suffix'),              # 6
                     value('title_font'),            # 7
                     value('title_font_size'),                # 8
                     fonts,                           # 9
                     value('title_position'),        # 10
                     value('title_exif'),                     # 11
                     value('title_show_rename'),              # 12
                     list(value('font_color'))] # 13

    if title_setting[0]:
        title_setting[2:7] = auto_title_fields(
            manager.type, config.video_mode,
            len(config.real_video_path),
            value('parallel_to_sequential'), value('parallel_sequential'))
    params=[row_col,                                # 0
            row_col_one_img,                        # 1
            row_col_img_unit,                       # 2
            gap,                                    # 3
            show_scale,                             # 4
            output_scale,                           # 5
            img_resolution,                         # 6
            int(magnifier),       # 7
            magnifier_show_scale,                   # 8
            color,                                  # 9
            line_width,                             # 10
            value('move_file') and not config.video_mode, # 11: video export always copies
            value('zoom_match_aspect'),          # 12
            value('image_interp'),       # 13
            value('show_box'),                    # 14
            value('show_box_in_crop'),            # 15
            value('show_original'),               # 16
            title_setting,                          # 17
            value('show_magnifer'),               # 18
            value('parallel_to_sequential'),      # 19
            value('one_img'),                     # 20
            value('box_position'),       # 21
            value('parallel_sequential'),         # 22
            value('auto_save_all'),               # 23
            value('img_vertical'),                # 24
            value('one_img_vertical'),            # 25
            value('img_unit_vertical'),           # 26
            value('magnifer_vertical'),           # 27
            magnifer_resolution,                    # 28
            magnifer_row_col,                       # 29
            value('onetitle'),                    # 30
            magnifier_out_scale,                    # 31
            value('show_custom_func'),            # 32
            output,                      # 33
            value('Magnifier_format'),   # 34
            value('save_format'),        # 35
            value('show_original_panel'),                   # 36
            value('customfunc_choice'),  # 37
            value('show_all_func'),               # 38
            value('show_all_func_layout'),        # 39
            value('func_layout_vertical'),        # 40
            value('cache_save_format'), # 41
            value('save_quality')] # 42
    return params
