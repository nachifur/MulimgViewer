"""Browser preferences, form metadata and presentation for a viewer session."""
from ..src.viewer_session import ViewerSession
import json
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from ..src.status_bar import STATUS_WIDTH_POLICY
from ..src.config_values import (COMMAND_ERROR_DURATION_MS, CONFIGURATION_DRAFT_DELAY_MS, EDIT_MENU_ACTIONS, FIT_WINDOW_MINIMUM, configuration_export_path, format_hotkey_for_menu,
                                 SIDEBAR_AUTO_WIDTH, SIDEBAR_KEYBOARD_STEP_DIP, SIDEBAR_RESIZE_KEYS, SIDEBAR_RESIZE_MODIFIERS,
                                 SIDEBAR_SHORTCUT_HINT, STAGED_VIEW_CONTROLS, STATIC_MENU_HOTKEYS, hotkey_parts,
                                 shortcut_editor_scope, shortcut_help, sidebar_width_dip)
from ..src.config_values import SessionProfile
from ..src.custom_func.main import get_available_algorithms
from ..src.index_model import INDEX_CACHE_PROBE_INTERVAL_MS, INDEX_CACHE_PROBE_LIMIT, INDEX_COPY_ERROR, INDEX_PANE_MINIMUM_DIP
from ..src.image_encoding import CACHE_POLICY_FIELDS, SAVE_CONTROL_CONDITIONS
from ..src.render_layout import legacy_browser_title_fonts
from ..src.utils import browse_local_sources
from .command_receipts import CommandReceipts

PACKAGE = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=1)
def _browser_form():
    with (Path(__file__).with_name('ui') / 'layouts/main_gui.json').open(encoding='utf-8') as source:
        return json.load(source)


class BrowserSession(ViewerSession):
    def __init__(self, config_path=None, *, asynchronous=False, configuration_directory=None, session_profile=None):
        super().__init__(asynchronous=asynchronous)
        base = json.loads((PACKAGE / 'configs/default_config.json').read_text(encoding='utf8'))
        self._session_profile = session_profile
        config_path = self.config_path = session_profile.path if session_profile is not None else config_path
        self.default_sections = base['settings_sections']
        self.sections = dict(self.default_sections)
        self.configuration_directory = (configuration_directory if configuration_directory is not None
                                        else config_path.parent if config_path else self.root)
        self.sidebar_width = None
        self.hotkeys = dict(self.default_hotkeys)
        self.default_exif = self.exif_configuration()['exif_display']
        self.language = 'en'
        self._draft_revisions = {}
        self._configuration_restores = {}
        self.command_receipts = CommandReceipts()
        self._window_geometry_revision = 0
        self._automatic_page = None
        self._paint_report = self._pending_paint = None
        if config_path:
            try:
                self._restore_configuration('session')
            except (OSError,ValueError,KeyError,TypeError) as error:
                self.status = f'Could not restore settings: {error}'
        self.apply_budget(self.configuration_values()['power_mode'])


    def _configuration_store(self):
        legacy = self.config_path.parent / 'web-userdef.json' if self.config_path else None
        return self.configuration_store(self.configuration_directory, session_path=self.config_path,
                                        seed=PACKAGE / 'configs', legacy_saved=legacy, profile=self._session_profile)

    @staticmethod
    def _legacy_fonts():
        return legacy_browser_title_fonts()

    def call(self, callback):
        with self.lock:
            return callback()

    def _configuration_snapshot(self, options, *, role='session', hotkeys=None):
        return self.capture_configuration(
            self._configuration_store(), options, role=role, sidebar_width=self.sidebar_width,
            presentation=dict(language=self.language, hotkeys=self.hotkeys if hotkeys is None else hotkeys,
                              settings_sections=self.sections))

    def _restore_configuration(self, role, document=None, *, path=None):
        config, _ = self.restore_configuration(
            self._configuration_store(), role, document=document, path=path, legacy_fonts=self._legacy_fonts(),
            persist=bool(self.config_path))
        self.sidebar_width = sidebar_width_dip(config.get('window_state'))
        self.hotkeys = config['hotkeys']
        self.language = config['language']
        sections = config.get('settings_sections', {})
        self.sections = {key: sections.get(key, default) if type(sections.get(key)) is bool else default
                         for key, default in self.default_sections.items()} if isinstance(sections, dict) else dict(self.default_sections)
        return config

    def persist(self, hotkeys=None):
        if self.config_path:
            options = self.configuration_values()
            document = self._configuration_snapshot(options, hotkeys=hotkeys)
            self._configuration_store().save('session', document)

    def apply_settings_layout(self, data):
        requested = data.get('sidebar_width', self.sidebar_width)
        width = sidebar_width_dip({'sidebar_width_dip': requested})
        if requested is not None and width is None:
            raise ValueError('Invalid settings sidebar width')
        if 'settings_sections' in data:
            self.update_sections(data['settings_sections'])
        self.sidebar_width = width

    def update_sections(self, sections):
        if not isinstance(sections, dict) or any(
                key not in self.default_sections or type(value) is not bool for key, value in sections.items()):
            raise ValueError('Invalid settings sections')
        self.sections.update(sections)

    @staticmethod
    def normalize_browser_bounds(bounds):
        if not isinstance(bounds, dict):
            return None
        x, y, width, height = (bounds.get(key) for key in ('x', 'y', 'w', 'h'))
        if (any(type(value) is not int for value in (x, y, width, height))
                or abs(x) > 100000 or abs(y) > 100000
                or not 100 <= width <= 32767 or not 100 <= height <= 32767):
            return None
        return dict(x=x, y=y, w=width, h=height)

    def browser_window_state(self):
        if self.config_path is not None:
            profile = self._session_profile or SessionProfile(self.config_path)
            state = profile.read().get('window_state')
            if isinstance(state, dict):
                return self.normalize_browser_bounds(state.get('browser_bounds')), state.get('browser_maximized') is True
        return None, False

    def save_browser_window_bounds(self, message):
        revision = message.get('revision')
        maximized = message.get('maximized', False)
        bounds = self.normalize_browser_bounds(message.get('bounds'))
        if (type(revision) is not int or revision < 1 or type(maximized) is not bool
                or (not maximized and bounds is None) or (maximized and message.get('bounds') is not None)):
            raise ValueError('Invalid browser window geometry')
        if revision > self._window_geometry_revision and self.config_path is not None:
            profile = self._session_profile or SessionProfile(self.config_path)
            state = {'browser_maximized': maximized}
            if bounds is not None:
                state['browser_bounds'] = bounds
            profile.update_window_state(state)
            self._window_geometry_revision = revision

    def configuration(self, data, *, tab=None):
        if data.get('action') == 'restore-status':
            revision = data.get('revision')
            if not tab or type(revision) is not int or revision < 1:
                raise ValueError('Invalid configuration draft revision')
            receipt = self._configuration_restores.get(tab)
            if receipt is not None and receipt[0] == revision and self._draft_revisions.get(tab) == (revision, True):
                return dict(applied=True, configuration=receipt[1])
            return dict(applied=False)
        with self.configuration_feedback():
            return self._configuration_command(data, tab)

    def _configuration_command(self, data, tab):
        action = data.get('action')
        if action == 'browser-window':
            self.save_browser_window_bounds(data)
            return {}
        if action == 'sidebar-width':
            self.apply_settings_layout({'sidebar_width': data['width']})
            self.persist()
            return {}
        if action == 'sections':
            self.update_sections(data['sections'])
            self.persist()
            return {}
        if action == 'draft':
            revision = data.get('revision') if tab else None
            if revision is not None:
                if type(revision) is not int or revision < 1:
                    raise ValueError('Invalid configuration draft revision')
                latest, saved = self._draft_revisions.get(tab, (0, False))
                if revision < latest or (revision == latest and saved):
                    return {}
            options = self.configure(data['output'])
            self.apply_settings_layout(data)
            document = self._configuration_snapshot(options)
            if revision is not None:
                self._draft_revisions[tab] = (revision, False)
            self.save_configuration_draft(self._configuration_store(), document, persist=bool(self.config_path))
            if revision is not None:
                self._draft_revisions[tab] = (revision, True)
            return {}
        store = self._configuration_store()
        if action in ('save', 'export', 'export-file'):
            options = self.configure(data['output'])
            self.apply_settings_layout(data)
            document = self._configuration_snapshot(options, role='load' if action == 'save' else 'session')
            if action == 'export-file':
                path = configuration_export_path(data['directory'], data['name'])
                try:
                    self.export_configuration_file(store, path, document, overwrite=data.get('overwrite') is True)
                except FileExistsError:
                    return {'path': str(path), 'exists': True}
                return {'path': str(path), 'exists': False}
            if action == 'export':
                return document
            self.save_manual_configuration(store, document)
            return {}
        if action in ('load', 'reset', 'import', 'import-file'):
            revision = data.get('revision') if tab else None
            if revision is not None:
                latest, _ = self._draft_revisions.get(tab, (0, False))
                if type(revision) is not int or revision <= latest:
                    raise ValueError('Invalid configuration draft revision')
            if action == 'import-file':
                config = self._restore_configuration('import', path=data['path'])
            else:
                config = self._restore_configuration(action, data.get('document'))
            if revision is not None:
                self._draft_revisions[tab] = revision, True
                self._configuration_restores[tab] = revision, config
            return config
        raise ValueError('Unknown configuration action')

    def preferences(self,data):
        verification = None
        if 'verify' in data:
            if set(data) != {'verify'}:
                raise ValueError('Invalid preferences verification')
            verification = self.prepare_preferences(data['verify'], self.hotkeys, self.default_hotkeys)
        elif data:
            self.hotkeys = self.update_preferences(data, self.hotkeys, self.default_hotkeys, persist=self.persist)
        menu = {}
        for action, (name, label) in EDIT_MENU_ACTIONS.items():
            modifiers, key = hotkey_parts(self.hotkeys[action])
            menu[name] = dict(action=action, label=label, shortcut=format_hotkey_for_menu(self.hotkeys[action]),
                              modifiers=modifiers, key=key, editor_scope=shortcut_editor_scope(modifiers, key))
        result = dict(hotkeys=self.hotkeys, edit_menu=menu, shortcut_help=shortcut_help(self.hotkeys, self._translate()), settings_sections=self.sections, sidebar_width=self.sidebar_width, exif_display=self.exif_configuration()['exif_display'], defaults=dict(hotkeys=self.default_hotkeys,exif_display=self.default_exif))
        if verification is not None:
            result['matches'] = all(result[key] == value for key, value in verification.items())
        return result

    def translations(self,code=None):
        from ..src.languages import LANGUAGE_INFO
        from ..src.localization import CANVAS_MENU_LABELS, catalog, unlabelled_control_names
        if code is not None:
            if code not in LANGUAGE_INFO:
                raise ValueError('Unknown language')
            previous = self.language
            with self.configuration_feedback():
                self.language = code
                try:
                    self.persist()
                except (OSError, TypeError, ValueError):
                    self.language = previous
                    raise
        code = self.language if self.language in LANGUAGE_INFO else 'en'
        messages = catalog(code)
        canvas_menu = {action: messages.get(label, label) for action, label in CANVAS_MENU_LABELS.items()}
        return dict(code=code,languages={k:v[0] for k,v in LANGUAGE_INFO.items()},
                    messages=messages,canvas_menu=canvas_menu,manual=LANGUAGE_INFO[code][1],
                    control_names=unlabelled_control_names(self._translate()),
                    shortcut_help=shortcut_help(self.hotkeys, self._translate()),
                    cache_error_templates={
                        key: self.cache_validation_message(key, '{effective}', self._translate())
                        for key in ('cache_frames', 'cache_multiplier')
                    })

    def files(self, data):
        picker = data.get('picker')
        if picker is not None:
            path = self.picker_locations.initial(picker['purpose'], picker.get('mode'), picker.get('video'),
                                                 preferred=data.get('path', ''))
            data = {**data, 'path': path}
        return browse_local_sources(data)

    @staticmethod
    def form_layout():
        from .. import __version__
        from ..src.utils import about_details

        shortcuts = {}
        for name, shortcut in STATIC_MENU_HOTKEYS.items():
            modifiers, key = hotkey_parts(shortcut)
            binding = shortcuts[name] = dict(modifiers=modifiers, key=key)
            scope = shortcut_editor_scope(modifiers, key)
            if scope:
                binding['editor_scope'] = scope
        form = _browser_form()
        return dict(panes=form['panes'], menus=form['menus'], draft_delay_ms=CONFIGURATION_DRAFT_DELAY_MS,
                    command_error_duration_ms=COMMAND_ERROR_DURATION_MS,
                    menu_shortcuts=shortcuts, sidebar_keyboard_step=SIDEBAR_KEYBOARD_STEP_DIP,
                    sidebar_resize=dict(keys=SIDEBAR_RESIZE_KEYS, modifiers=SIDEBAR_RESIZE_MODIFIERS,
                                        hint=SIDEBAR_SHORTCUT_HINT, automatic=SIDEBAR_AUTO_WIDTH),
                    index_probe={'interval_ms': INDEX_CACHE_PROBE_INTERVAL_MS, 'limit': INDEX_CACHE_PROBE_LIMIT},
                    index_pane_minimum=INDEX_PANE_MINIMUM_DIP,
                    index_copy_error=INDEX_COPY_ERROR, staged_view_controls=STAGED_VIEW_CONTROLS,
                    save_control_conditions=SAVE_CONTROL_CONDITIONS, cache_policy_fields=CACHE_POLICY_FIELDS,
                    fit_window_minimum=FIT_WINDOW_MINIMUM,
                    status_width_policy=STATUS_WIDTH_POLICY,
                    viewport_steps={'normal': ViewerSession.canvas_viewport_step(),
                                    'accelerated': ViewerSession.canvas_viewport_step(True),
                                    'vertical_wheel': {
                                        'normal': ViewerSession.canvas_vertical_wheel_step(),
                                        'accelerated': ViewerSession.canvas_vertical_wheel_step(True),
                                    }},
                    about=dict(details=about_details(__version__), links=form['links']))

    def fields(self):
        options = self.configuration_values()
        fields = []
        for field in _browser_form()['fields']:
            name = field['name']
            choices = field['choices']
            if name == 'customfunc_choice':
                choices = get_available_algorithms()
            if name == 'title_font':
                choices = [title for title, _ in self.font_catalog]
            fields.append(dict(field, choices=choices, value=options[name], default=self.defaults[name]))
        return fields

    def playback_feedback(self, result, translate=None):
        from ..src.localization import catalog

        messages = catalog(self.language)
        return super().playback_feedback(result, translate or (lambda text: messages.get(text, text)))

    def resource_tip(self):
        from ..src.localization import catalog

        messages = catalog(self.language)
        return self.performance_tooltip(lambda key: messages.get(key, key))

    def _translate(self):
        from ..src.localization import catalog

        messages = catalog(self.language)
        return lambda text: messages.get(text, text)

    def status_fields(self, translate=None):
        return super().status_fields(translate or self._translate())

    def localized_export_state(self):
        return self.export_feedback(self._translate())

    def index(self, data, *, export_directory=None, cancel=None):
        return super().index(data, export_directory=export_directory, translate=self._translate(), cancel=cancel)

    def snapshot(self):
        state = self.presentation_snapshot(self._translate())
        return state, self.published_canvas_file(str(state['revision']))

    def presented_state(self, revision, *, display_seconds=None):
        return self.poll_presentation(revision, self._translate(), display_seconds=display_seconds)

    def current_presentation(self, revision):
        return self.read_presentation(revision, self._translate())

    def report_browser_paint(self, header):
        """Match a rendering opportunity to its original page, never the next one."""
        if header is None:
            # Older clients acknowledge the completed DOM replacement.
            self._paint_report = self._pending_paint = None
            return
        try:
            revision, age = header.split(',', 1)
            age = float(age)
            if not 0 <= age <= 60:
                raise ValueError
        except ValueError:
            revision, age = '', 0.
        self._paint_report = revision, perf_counter() - age
        self._consume_paint()

    def _record_presented_frame(self):
        if self._paint_report is None or not self.video_mode:
            return super()._record_presented_frame()
        # Only one image can be decoding while its predecessor is visible.
        # A superseded page without a paint confirmation contributes no FPS.
        self._pending_paint = (str(self.revision), self.presented_batch, self.direction,
                               self.input_revision, self._navigation_revision)
        self._consume_paint()

    def _consume_paint(self):
        if self._pending_paint is None or self._pending_paint[0] != self._paint_report[0]:
            return
        _, batch, direction, source, navigation = self._pending_paint
        self._pending_paint = None
        if (source, navigation) == (self.input_revision, self._navigation_revision):
            self.resource_monitor.frame_presented(batch, direction, now=self._paint_report[1])

    def toggle_playback(self):
        self._pending_paint = None
        return super().toggle_playback()

    def advance(self, direction, *, timer=False):
        advanced = super().advance(direction, timer=timer)
        if advanced and timer:
            self._automatic_page = self.input_revision, self._navigation_revision, self.requested_page() + 1
        return advanced

    def presentation_snapshot(self, translate):
        state = super().presentation_snapshot(translate)
        state['automatic_page'] = self._automatic_page == (
            self.input_revision, self._navigation_revision, state['page'])
        state['presented_page'] = None if self.presented_batch is None else self.presented_batch + 1
        return state

    def submit_refresh_command(self, data, *, check_sources=True):
        with self.lock:
            if (data['action'] == 'zoom-display' and 'input_revision' in data
                    and data['input_revision'] != self.input_revision):
                return None
            return super().submit_refresh_command(data, check_sources=check_sources)

    def settings_changed(self, *fields):
        super().settings_changed(*fields)
        self.persist()
