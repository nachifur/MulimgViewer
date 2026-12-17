"""Configuration keys, atomic writes and shortcut labels shared by clients."""
import copy
import json
import os
import shutil
import time
import tempfile
import sys
from importlib.metadata import distribution, PackageNotFoundError
from pathlib import Path
from contextlib import contextmanager
from functools import lru_cache

from .image_encoding import LEGACY_TO_CURRENT, ORDER
from .languages import DEFAULT_LANGUAGE
from .render_layout import normalize_gaps
from .utils import local_file_destination, publish_local_file


CONFIGURATION_DRAFT_DELAY_MS = 300
COMMAND_ERROR_DURATION_MS = 3000
EDITOR_NAVIGATION_KEYS = ('LEFT', 'RIGHT', 'UP', 'DOWN', 'HOME', 'END',
                          'PAGEUP', 'PAGEDOWN', 'DELETE', 'BACKSPACE')


# Order is the tie-breaker for a saved document with both choices enabled.
EXCLUSIVE_VIEW_SETTINGS = {
    'parallel': ('parallel_to_sequential', 'parallel_sequential'),
    'algorithms': ('show_all_func', 'show_custom_func'),
}
STAGED_VIEW_CONTROLS = {
    field: {'group': group, 'uncheck': other}
    for group, (first, second) in EXCLUSIVE_VIEW_SETTINGS.items()
    for field, other in ((first, second), (second, first))
}

# Editor values that can change the canvas when Refresh applies them.
DISPLAY_SETTINGS = frozenset({
    'cache_save_format', 'cache_quality_follow_save', 'cache_jpg_quality',
    'cache_png_compression_follow_save', 'cache_png_compression', 'video_defer_original_frames',
    'skip_frames', 'parallel_sequential', 'parallel_to_sequential',
    'choice_normalized_size', 'image_interp', 'auto_layout_check',
    'show_all_func_layout', 'func_layout_vertical', 'row_col', 'img_vertical',
    'row_col_one_img', 'one_img_vertical', 'row_col_img_unit', 'img_unit_vertical',
    'magnifer_row_col', 'magnifer_vertical', 'gap', 'show_original', 'show_magnifer',
    'title_show', 'one_img', 'onetitle', 'show_scale', 'magnifier_show_scale',
    'img_resolution', 'magnifer_resolution', 'zoom_match_aspect', 'follow_system_scale',
    'customfunc_choice', 'show_custom_func', 'show_all_func', 'show_original_panel',
    'show_box', 'show_box_in_crop', 'line_width', 'box_position', 'Magnifier_format',
    'checkBox_auto_draw_color',
    'title_auto', 'title_down_up', 'title_show_parent', 'title_show_name',
    'title_show_prefix', 'title_show_suffix', 'title_position', 'title_exif',
    'title_show_rename', 'title_rename_text', 'title_font', 'title_font_size', 'font_color',
    'colourPicker_gap', 'background_slider', 'foreground_slider',
})
PENDING_DISPLAY_SETTINGS = 'Settings changed; refresh to apply'


def normalize_staged_view_settings(options, submitted=()):
    for first, second in EXCLUSIVE_VIEW_SETTINGS.values():
        if options.get(first) and options.get(second):
            loser = first if second in submitted and first not in submitted else second
            options[loser] = False
    return options


CONTROL_NAMES = {'rename': 'title_show_rename', 'rename_edit_txt': 'title_rename_text',
                 'row_col13': 'skip_frames'}


@lru_cache(maxsize=1)
def setting_limits():
    """The numeric bounds generated from the control definitions."""
    path = Path(__file__).resolve().parents[1] / 'configs' / 'setting_limits.json'
    with path.open(encoding='utf-8') as source:
        return json.load(source)


def configuration_export_path(directory, name):
    return local_file_destination(directory, name, '.json', 'JSON (*.json)')


def write_config(path, data, *, overwrite=True, create_parent=True):
    if isinstance(data.get('output'),dict) and 'save_format' in data['output']:
        data=copy.deepcopy(data)
        data['save_format_order']=ORDER
    path = Path(path)
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name, suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=1, allow_nan=False)
            stream.write('\n')
        publish_local_file(temporary, path, overwrite=overwrite)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


EDIT_MENU_ACTIONS = {
    "next_img": ("menu_next", "Next"),
    "last_img": ("menu_last", "Last"),
    "save_img": ("menu_save", "Save"),
    "pause_tasks": ("menu_pause_tasks", "Pause saving / playback"),
    "refresh": ("menu_refresh", "Refresh"),
    "hidden": ("menu_hidden", "Hidden"),
    "accelerate_canvas": ("menu_accelerate_canvas", "Canvas acceleration"),
    "move_up": ("menu_up", "Up"),
    "move_down": ("menu_down", "Down"),
    "move_left": ("menu_left", "Left"),
    "move_right": ("menu_right", "Right"),
    "delete_box": ("menu_delete_box", "Delete box"),
}


STATIC_MENU_HOTKEYS = {
    'menu_open_sequential': 'CTRL+E',
    'menu_open_auto': 'CTRL+A',
    'menu_open_manual': 'CTRL+M',
    'menu_open_filelist': 'CTRL+F',
    'menu_output': 'CTRL+O',
    'load_parallel_file_list_menu_item': 'CTRL+I',
    'save_parallel_file_list_menu_item': 'CTRL+P',
    'index_table': 'F2',
    'menu_about': 'F1',
    'menu_fullscreen': 'F11',
}


def hotkey_parts(value):
    """Parse a platform-neutral key binding for both the browser and wx."""
    if not isinstance(value, str):
        return None
    tokens = [token.strip().upper() for token in value.split('+') if token.strip()]
    if not tokens:
        return None
    aliases = {
        'CONTROL': 'CTRL', 'ARROWUP': 'UP', 'ARROWDOWN': 'DOWN',
        'ARROWLEFT': 'LEFT', 'ARROWRIGHT': 'RIGHT', 'ESCAPE': 'ESC',
    }
    *modifiers, key = [aliases.get(token, token) for token in tokens]
    if len(set(modifiers)) != len(modifiers) or not set(modifiers) <= {'CTRL', 'ALT', 'SHIFT'}:
        return None
    valid_key = (
        len(key) == 1 and 'A' <= key <= 'Z'
        or key in {'UP', 'DOWN', 'LEFT', 'RIGHT', 'DELETE', 'ESC'}
        or key in {f'F{number}' for number in range(1, 25)}
    )
    return (tuple(sorted(modifiers)), key) if valid_key else None


def shortcut_editor_scope(modifiers, key):
    if key in EDITOR_NAVIGATION_KEYS:
        return 'editor'
    if (len(key) == 1 and modifiers in ((), ('SHIFT',))) or (key == 'A' and modifiers == ('CTRL',)):
        return 'text'
    return None


INVALID_SHORTCUT = 'Invalid shortcut. Use a valid, unique shortcut that is not reserved.'


def normalize_hotkeys(hotkeys, defaults, *, strict=False):
    """Recover old configuration files, but never silently repair a submitted edit."""
    candidate = dict(defaults)
    reserved = {hotkey_parts(key) for key in STATIC_MENU_HOTKEYS.values()}
    if strict and (not isinstance(hotkeys, dict) or hotkeys.keys() - defaults.keys()):
        raise ValueError(INVALID_SHORTCUT)
    if isinstance(hotkeys, dict):
        for action in defaults:
            if action not in hotkeys:
                continue
            value = hotkeys[action]
            if not isinstance(value, str) or not value.strip() or hotkey_parts(value) in reserved:
                if strict:
                    raise ValueError(INVALID_SHORTCUT)
                continue
            if strict and not all(token.strip() for token in value.split('+')):
                raise ValueError(INVALID_SHORTCUT)
            candidate[action] = value.strip().upper()
    bindings = [hotkey_parts(name) for name in candidate.values()]
    if None in bindings or len(set(bindings)) != len(bindings):
        if strict:
            raise ValueError(INVALID_SHORTCUT)
        return dict(defaults)
    return candidate


def format_hotkey_for_menu(key_name):
    tokens = [token.strip().upper() for token in str(key_name).split("+") if token.strip()]
    display_map = {
        "CTRL": "Ctrl",
        "CONTROL": "Ctrl",
        "ALT": "Alt",
        "SHIFT": "Shift",
        "UP": "Up",
        "ARROWUP": "Up",
        "DOWN": "Down",
        "ARROWDOWN": "Down",
        "LEFT": "Left",
        "ARROWLEFT": "Left",
        "RIGHT": "Right",
        "ARROWRIGHT": "Right",
        "DELETE": "Delete",
    }
    return "+".join(display_map.get(token, token.title() if len(token) > 1 else token) for token in tokens)


def shortcut_help(hotkeys, translate):
    hints = {
        'previous': ('last_img', 'Previous page ({shortcut}).'),
        'next': ('next_img', 'Next page ({shortcut}).'),
        'apply': ('refresh', 'Apply display and cache edits together ({shortcut}).'),
        'settingsApplyHint': ('refresh', 'Refresh to apply settings ({shortcut})'),
        'play': ('pause_tasks', 'Play / pause. {shortcut} pauses playback.'),
    }
    result = {identifier: translate(label).format(shortcut=format_hotkey_for_menu(hotkeys[action]))
              for identifier, (action, label) in hints.items()}
    save = format_hotkey_for_menu(hotkeys['save_img'])
    pause = format_hotkey_for_menu(hotkeys['pause_tasks'])
    result['save'] = translate(
        'Save using Save Settings ({save}). {pause} pauses bulk saving; click Save to continue.'
    ).format(save=save, pause=pause)
    result['auto_save_all'] = translate(
        'Save every page in the background. {pause} pauses; click Save to continue. Changed parameters start a new export.'
    ).format(pause=pause)
    result['resumeSave'] = translate('Continue saving ({save}).').format(save=save)
    return result


ALIASES = {'keep_magnifer_size': 'zoom_match_aspect', 'show_unit': 'show_original_panel', 'm_checkBox33': 'video_mode', 'row_col12': 'cache_frames',
           'row_col1': 'interval', 'row_col13': 'skip_frames',
           'cache_multipliler': 'cache_multiplier', 'power_model': 'power_mode',
           'm_checkBox31': 'title_show_rename', 'm_textCtrl16': 'title_rename_text',
           'rename': 'title_show_rename', 'rename_edit_txt': 'title_rename_text'}


def merge_missing(values, defaults):
    result = copy.deepcopy(values) if isinstance(values, dict) else {}
    for key, value in defaults.items():
        if key not in result:
            result[key] = copy.deepcopy(value)
        elif isinstance(value, dict):
            result[key] = merge_missing(result[key], value)
    return result


def read_config(path):
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('Configuration must be an object')
    except (ValueError, UnicodeError):
        # Retain malformed user data before repairing it from GUI/defaults.
        shutil.copy2(path, path.with_name(path.name + f'.invalid-{time.time_ns()}.bak'))
        return {}
    return normalize_config(data)


FIT_WINDOW_MINIMUM = (1000, 600)
SIDEBAR_AUTO_WIDTH = dict(minimum=290, maximum=300, window_share=.45, padding=8)
SIDEBAR_KEYBOARD_STEP_DIP = 16
SIDEBAR_RESIZE_MODIFIERS = ('ALT', 'SHIFT')
SIDEBAR_RESIZE_KEYS = ('LEFT', 'RIGHT', 'HOME')
SIDEBAR_SHORTCUT_HINT = 'Alt+Shift+← / → / Home'


def sidebar_width_dip(window_state):
    """Read the same saved sidebar preference in either frontend."""
    width = window_state.get('sidebar_width_dip') if isinstance(window_state, dict) else None
    return width if type(width) is int and 0 < width <= 32767 else None


def normalize_config(data):
    if not isinstance(data, dict):
        raise ValueError('Configuration must be an object')
    data = copy.deepcopy(data)
    if 'output' not in data:
        sections = {key: data.pop(key) for key in
                    ('hotkeys', 'exif_display', 'exif_tag_mappings', 'window_state', 'save_format_order',
                     'settings_sections', 'language', 'title_font_name') if key in data}
        data = dict(sections, output=data)
    output = data.get('output')
    if not isinstance(output, dict):
        output = data['output'] = {}
    for old, new in ALIASES.items():
        if old in output and new not in output:
            output[new] = output[old]
    # Retire the ambiguous old name after preserving its value.
    output.pop('show_unit',None)
    if isinstance(output.get('gap'), str):
        try:
            output['gap'] = ','.join(map(str, normalize_gaps(output['gap'])))
        except (ValueError, TypeError):
            # Keep malformed user input editable; Refresh reports invalid settings.
            pass
    if output.get('magnifier_show_scale') == '-1.-1':
        # Repair the known malformed spelling of the automatic-size sentinel.
        output['magnifier_show_scale'] = '-1,-1'
    hotkeys=data.get('hotkeys')
    if isinstance(hotkeys,dict) and ('pause_save' in hotkeys or 'cancel_save' in hotkeys):
        hotkeys.pop('pause_save',None)
        hotkeys.pop('cancel_save',None)
        hotkeys.setdefault('pause_tasks','ESC')
    if 'save_format' in output and data.get('save_format_order')!=ORDER:
        value=output['save_format']
        if isinstance(value,int) and not isinstance(value,bool):
            output['save_format']=LEGACY_TO_CURRENT.get(value,0)
        data['save_format_order']=ORDER
    return data


def migrate_config_roles(directory):
    """Swap legacy file roles once; a journal makes interrupted swaps resumable."""
    directory = Path(directory)
    marker = directory / 'config_schema.json'
    journal = directory / '.config_roles_migration.json'
    if marker.is_file() and not journal.exists() and read_config(marker).get('roles_version') == 2:
        return
    with _session_file_lock(marker):
        _migrate_config_roles(marker, journal)


def _migrate_config_roles(marker, journal):
    directory = marker.parent
    if marker.exists() and json.loads(marker.read_text(encoding='utf-8')).get('roles_version') == 2:
        # A previous swap finished but may have stopped before journal removal.
        journal.unlink(missing_ok=True)
        return
    if journal.exists():
        documents = json.loads(journal.read_text(encoding='utf-8'))
    else:
        # Before version 2, default held user settings and userdef held defaults.
        documents = {'factory': read_config(directory / 'userdef_config.json'),
                     'user': read_config(directory / 'default_config.json')}
        write_config(journal, documents)
    write_config(directory / 'default_config.json', documents['factory'])
    write_config(directory / 'userdef_config.json', documents['user'])
    write_config(marker, {'roles_version': 2})
    journal.unlink(missing_ok=True)


def merge_config_document(values, defaults):
    document = merge_missing(values, defaults)
    # Older profiles may list only the EXIF fields the user wants exposed.
    if isinstance(values, dict) and isinstance(values.get('exif_display'), dict):
        document['exif_display'] = copy.deepcopy(values['exif_display'])
    return document


def synchronize(directory, gui_defaults, hotkeys, section_defaults=None, *, initialize_session=True):
    directory = Path(directory)
    migrate_config_roles(directory)
    baseline_path, saved_path = directory / 'default_config.json', directory / 'userdef_config.json'
    fallback = {'output': gui_defaults, 'hotkeys': hotkeys, 'language': DEFAULT_LANGUAGE}
    if section_defaults is not None:
        fallback['settings_sections']=section_defaults
        fallback['window_state']={'sidebar_width_dip':None}
    if 'save_format' in gui_defaults:fallback['save_format_order']=ORDER
    baseline = read_config(baseline_path)
    baseline = merge_config_document(baseline, fallback)
    if 'exif_display' not in baseline or 'exif_tag_mappings' not in baseline:
        seed = read_config(Path(__file__).resolve().parents[1] / 'configs' / 'default_config.json')
        for key in ('exif_display', 'exif_tag_mappings'):
            baseline.setdefault(key, seed.get(key, {}))
    baseline["language"] = DEFAULT_LANGUAGE
    if section_defaults is not None:
        # Reset follows the current FBP; saved and session fold preferences
        # remain independent and are only backfilled for newly added groups.
        baseline['settings_sections']=copy.deepcopy(section_defaults)
    if 'save_format' in gui_defaults:
        baseline['output']['save_format']=gui_defaults['save_format']
        baseline['save_format_order']=ORDER
    saved = read_config(saved_path)
    saved = merge_config_document(saved, baseline)
    for path, after in ((baseline_path, baseline), (saved_path, saved)):
        try:
            on_disk = json.loads(path.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError, UnicodeError):
            on_disk = None
        if on_disk != after:
            write_config(path, after)
    if not initialize_session:
        return saved, baseline
    # The latest session is independent of the explicit Save/Load snapshot.
    session_path = directory / 'session_config.json'
    session = merge_config_document(read_config(session_path), saved)
    try:
        on_disk = json.loads(session_path.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError, UnicodeError):
        on_disk = None
    if on_disk != session:
        write_config(session_path, session)
    return saved, baseline


@contextmanager
def _session_file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a+b') as lock_file:
        if os.name == 'nt':
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield  # Closing the handle releases the lock on both platforms.


def _session_edits(current, previous):
    edits = {}
    for name, value in current.items():
        old = previous.get(name)
        if isinstance(value, dict) and isinstance(old, dict):
            nested = _session_edits(value, old)
            if nested:
                edits[name] = nested
        elif name not in previous or old != value:
            edits[name] = value
    return edits


class SessionProfile:
    """Share the last preferences across application windows and processes."""

    def __init__(self, path):
        self.path = Path(path)
        self._baseline = None

    @classmethod
    def for_application(cls, configuration_directory, *, user_directory=None):
        user_directory = Path(user_directory) if user_directory is not None else Path(
            os.environ.get('MULIMGVIEWER_PROFILE_DIR') or Path.home() / '.mulimgviewer')
        profile = cls(user_directory / 'session_config.json')
        legacy = (Path(configuration_directory) / 'session_config.json', user_directory / 'web-session.json')
        with _session_file_lock(profile.path):
            if not profile.path.exists():
                for source in sorted((path for path in legacy if path.is_file()),
                                     key=lambda path: path.stat().st_mtime_ns, reverse=True):
                    document = read_config(source)
                    if document:
                        if source == legacy[1]:
                            # Only the old browser-specific file used the bundled-only font order.
                            from .render_layout import legacy_browser_title_fonts, title_font_catalog
                            fonts = title_font_catalog()
                            store = ConfigurationStore(configuration_directory, fonts=fonts)
                            document = store._resolve_font(document, legacy_browser_title_fonts())
                            index = document.get('output', {}).get('title_font')
                            if type(index) is int and 0 <= index < len(fonts):
                                document['title_font_name'] = fonts[index][0]
                        write_config(profile.path, document)
                        break
        return profile

    def configuration_directory(self, seed):
        """Installed resources can be read-only; mutable settings belong to the user."""
        if getattr(sys, 'frozen', False) or os.environ.get('MULIMGVIEWER_PROFILE_DIR'):
            return self.path.parent
        # A wheel is an installed application too. Match its recorded resource
        # to this module's seed so an unrelated installed copy or an editable
        # source checkout does not change the checkout's configuration paths.
        try:
            package = distribution('mulimgviewer')
            for resource in package.files or ():
                if (resource.as_posix() == 'mulimgviewer/configs/default_config.json'
                        and Path(package.locate_file(resource)).resolve() ==
                        (Path(seed) / 'default_config.json').resolve()):
                    return self.path.parent
        except PackageNotFoundError:
            pass
        return Path(seed)

    def read(self):
        with _session_file_lock(self.path):
            return read_config(self.path)

    def remember(self, document):
        self._baseline = copy.deepcopy(document)

    def save(self, document, *, replace=False):
        with _session_file_lock(self.path):
            current = read_config(self.path)
            if replace or self._baseline is None or not current:
                merged = document
            else:
                edits = _session_edits(document, self._baseline)
                merged = merge_missing(edits, current)
            if merged != current or not self.path.is_file():
                write_config(self.path, merged)
            self.remember(document)

    def update_window_state(self, state):
        with _session_file_lock(self.path):
            document = read_config(self.path)
            current = document.get('window_state')
            document['window_state'] = {**(current if isinstance(current, dict) else {}), **state}
            write_config(self.path, document)


class ConfigurationStore:
    """Persist the same manual, factory and session documents for both clients."""

    def __init__(self, directory, *, session_path=None, seed=None, fonts=(), legacy_saved=None, profile=None):
        self.directory = Path(directory)
        self.profile = profile
        self.session_path = (profile.path if profile is not None else
                             self.directory / 'session_config.json' if session_path is None else Path(session_path))
        self.seed = self.directory if seed is None else Path(seed)
        self.fonts = tuple(fonts)
        self.legacy_saved = legacy_saved

    def read(self, path, *, legacy_fonts=()):
        return self._resolve_font(read_config(path), legacy_fonts)

    @staticmethod
    def export_file(path, document, *, overwrite=True):
        path = Path(path)
        path = configuration_export_path(path.parent, path.name)
        if not overwrite and path.exists():
            raise FileExistsError(path)
        write_config(path, document, overwrite=overwrite, create_parent=False)

    def import_file(self, path):
        with Path(path).open(encoding='utf-8-sig') as source:
            return self.import_document(json.load(source))

    def import_document(self, data):
        document = self._resolve_font(normalize_config(data), ())
        return merge_config_document(document, self.load('reset'))

    def _resolve_font(self, document, legacy_fonts):
        from .render_layout import title_font_index
        output = document.get('output', {})
        font_names = [label for label, _ in self.fonts]
        if 'title_font_name' in document and font_names:
            label = document['title_font_name']
            output['title_font'] = title_font_index(self.fonts, label)
        elif legacy_fonts and type(output.get('title_font')) is int:
            index = output['title_font']
            if 0 <= index < len(legacy_fonts):
                output['title_font'] = title_font_index(self.fonts, '', legacy_fonts[index])
        return document

    def load(self, role, *, legacy_fonts=()):
        default = self.directory / 'default_config.json'
        if default.is_file() or (self.directory / '.config_roles_migration.json').exists():
            migrate_config_roles(self.directory)
        seed = self.seed / default.name
        factory = self.read(seed)
        if default != seed and default.is_file():
            factory = merge_config_document(self.read(default), factory)
        if role == 'reset':
            return factory
        saved = self.directory / 'userdef_config.json'
        if saved.is_file():
            manual = self.read(saved)
        elif self.legacy_saved is not None and self.legacy_saved.is_file():
            manual = self.read(self.legacy_saved, legacy_fonts=legacy_fonts)
        else:
            manual = self.read(self.seed / saved.name)
        manual = merge_config_document(manual, factory)
        if role == 'load':
            return manual
        if role == 'session':
            if self.profile is None:
                session = self.read(self.session_path, legacy_fonts=legacy_fonts)
            else:
                session = self._resolve_font(self.profile.read(), ())
            return merge_config_document(session, manual)
        raise ValueError('Unknown configuration role')

    def capture(self, output, *, role='session', **preferences):
        document = self.load(role)
        document.setdefault('output', {}).update(output)
        document.update(preferences)
        document['save_format_order'] = ORDER
        index = document['output'].get('title_font')
        if type(index) is int and 0 <= index < len(self.fonts):
            document['title_font_name'] = self.fonts[index][0]
        return document

    def save(self, role, document, *, replace_session=False):
        if role == 'session' and self.profile is not None:
            self.profile.save(document, replace=replace_session)
            return
        paths = {'save': self.directory / 'userdef_config.json', 'session': self.session_path}
        write_config(paths[role], document)
