"""Toolkit-independent playback session for programmatic clients."""
import copy
from dataclasses import dataclass, field, replace
from typing import Optional
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from .index_model import (INDEX_CACHE_PROBE_LIMIT, IndexCatalog, export_filename, index_cache_present, index_cache_status,
                          index_row_for_identifier,
                          index_display_entry, view_columns, write_index_xlsx)
from .export_controller import (EXPORT_SETTINGS, ExportControl, ExportPresentation, ExportRequest,
                                prepare_export, start_session_export)
import json
from io import BytesIO
import weakref
import shutil
import os
import math
import re
from pathlib import Path
from contextlib import contextmanager
from .canvas import CanvasTileReader, DISPLAY_TILE_SIZE, display_tile, tiled_display
from .config_values import DISPLAY_SETTINGS, PENDING_DISPLAY_SETTINGS
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Condition, RLock, Event
from time import monotonic, perf_counter as presentation_clock
from .custom_func.main import get_available_algorithms
from .custom_func.runtime import AlgorithmSession, capture_algorithms
from .cache_layout import MediaLayout
from .image_pipeline import ImagePipeline
from .playback_policy import AdaptiveThreadAllocator, available_memory_bytes
from .resources import MemoryReclaimer, ResourceMonitor, resource_budget, positive_cache_integer
from .render_layout import title_font_catalog
from .data import INPUT_NAMES, ImgData, SharedConfig, input_mode_label, loaded_input_mode
from .status_bar import display_grid_order, image_memory_tooltip, output_status_text, selection_fields, source_slot
from .viewer_backend import PageEncoding, ViewerBackend, ViewerParameters, PublishedPage, UnsupportedVideoFile
from .utils import PickerLocations
from .utils_img import ImgManager
from .video_source import folder_videos, page_count, read_video_file_list

PACKAGE = Path(__file__).resolve().parents[1]
NO_SUPPORTED_VIDEOS = 'No supported video files found in the selected input. Turn off Video mode to open image directories'


@dataclass(frozen=True)
class PlaybackControls:
    manual_interval: str
    interval: float
    interval_text: str
    cache_frames: int
    cache_multiplier: int
    skip_frames: int

    def values(self):
        return dict(interval=self.manual_interval, cache_frames=str(self.cache_frames),
                    cache_multiplier=str(self.cache_multiplier), skip_frames=str(self.skip_frames))


@dataclass(frozen=True)
class PlaybackSettingsResult:
    invalid_fields: tuple
    interval_changed: bool
    budget_changed: bool
    controls: PlaybackControls


@dataclass(frozen=True)
class RefreshResult:
    playback: PlaybackSettingsResult
    page: Optional[int] = None  # zero based
    layout_changed: bool = False
    request_frame: bool = False


@dataclass(frozen=True)
class RefreshOutcome:
    result: RefreshResult
    row_col: Optional[str]
    scale: Optional[str]
    scale_input: Optional[str] = None


@dataclass(frozen=True)
class RefreshJob:
    options: dict
    page: object
    magnifier: bool
    interval_edited: bool
    future: Optional[Future] = None
    live_values: tuple = ()
    draft: dict = field(default_factory=dict)
    navigation_revision: int = 0
    preserve_interval: bool = False


@dataclass(frozen=True)
class PreparedRefresh:
    index: Optional[tuple] = None
    metadata: tuple = ()
    replacement: Optional[tuple] = None
    images: Optional[ImgData] = None


@dataclass(frozen=True)
class CanvasBoxEdit:
    changed: bool
    box_position: Optional[int] = None
    manual_colour: bool = False

    def settings(self):
        if self.box_position is not None:
            return {'box_position': self.box_position}
        if self.manual_colour:
            return {'checkBox_auto_draw_color': False}
        return {}


class ViewerSession:
    """Own source managers, bounded pipelines and page publication for one client."""

    def __init__(self, *, cache_root=None, request_page=None,
                 dispatch=None, metrics_ready=None, asynchronous=False, frame_output="file"):
        if frame_output not in ("file", "pixels"):
            raise ValueError("frame_output must be file or pixels")
        self.frame_output = frame_output
        # The HTTP transport opts in separately. Programmatic file consumers
        # still get a real, pinned path even when they poll asynchronously.
        self.memory_frames = frame_output == 'pixels'
        self.picker_locations = PickerLocations()
        self.lock = RLock()
        self.directory = TemporaryDirectory(prefix="mulimg-session-") if cache_root is None else None
        self.root = Path(self.directory.name if self.directory else cache_root)
        self.image_notice = Event()
        self._dispatch = dispatch or (lambda callback, *args: callback(*args))
        self._paint_pixels = self._pixel_state_changed = self._pixel_interval_changed = None
        self._metrics_ready = metrics_ready
        self._performance_changed = Condition()
        self._performance_sequence = 0
        self.displayed_video_key = None
        self._display_error = None
        self.image_pipeline = ImagePipeline(
            MediaLayout(self.root).composed, self._image_ready, self._dispatch)
        self._batch_number = 0
        self._batch_cleanups = []
        self.image_context = None
        self.video_context = None
        self.processing = self.image_pipeline.processing
        self.font_catalog = title_font_catalog()
        self.fonts = [path for _, path in self.font_catalog]
        self.manager = None
        self.video_pipeline = None
        self.video_notice = Event()
        base = json.loads((PACKAGE / 'configs/default_config.json').read_text(encoding='utf8'))
        self.defaults = base['output']
        self.default_hotkeys = base['hotkeys']
        self.exif = dict(base['exif_display'])
        self.exif_mappings = base['exif_tag_mappings']
        self.options = dict(self.defaults)
        self._configuration_draft = None
        self.sources = []
        self._manual_sources = {}
        self.raw_files = {}
        self.boxes = []
        self.box_colours = []
        self.revision = 0
        self._fit_serial = 0
        self._fit_target = None
        self.frame = None
        self._canvas_tiles = CanvasTileReader()
        self.cfg = SharedConfig()
        self.request_page = request_page or (lambda: self.render(layout_ready=True))
        initial_manager = ImgManager(exif_settings=(self.exif, self.exif_mappings))
        self.backend = ViewerBackend(initial_manager, self.cfg, request_page=self.request_page)
        if frame_output == 'pixels':
            self.manager = initial_manager
        self._playback_started_at = None
        self._requested_playback_batch = None
        self._acknowledged_revision = None
        self._presented_video_token = None
        self.status = "Open an image or video source."
        self.slot = 0
        self.serial = 0
        self.input_revision = 0
        self.last_position = None
        self.canvas_info = None
        self.presented_batch = None
        self._recent_export_frames = {}
        self._recent_index_positions = {}
        self.input_feedback = None
        self.canvas_box_selection = None
        self.status_grid = 0
        self._index_selection = None
        self._index_visible = None
        self._index_signature = None
        self._index_version = 0
        self._pending_index_selection = None
        self.closed = Event()
        self.save_pool = None
        self.save_future = None
        self.asynchronous = asynchronous
        self._pending_file_page = None
        self._input_executor = None
        self._pending_input = None
        self._command_completion = None
        self._display_zoom_tail = None
        self._pending_refresh = None
        self._input_replacing = Event()
        self._preferred_video_mode = None
        self._navigation_revision = 0
        self.waiting_for_page = False
        self.export_resume = None
        self.export_control = None
        self.selected_box = -1
        self._canvas_selection_revision = 0
        self._export_lock = RLock()
        self._export_changed = Condition(self._export_lock)
        self._export_sequence = 0
        self._export_finished = True
        self._export_notify = None
        self._export_intent = None
        self._export_intent_serial = 0
        self.save_status = ''
        self._export_directory = None
        self.settings_notice = None
        self.action_notice = None
        self._configuration_failure = None
        self.memory_reclaimer = MemoryReclaimer()
        def sampled():
            if not self.closed.is_set():
                self._check_idle_memory_pressure()
                self._notify_performance_update()
        if frame_output == 'pixels':
            self.video_pipeline = self._new_video_pipeline(self.cfg, self.manager, cache_dir=self.root)
        self.resource_monitor = ResourceMonitor(start=False, notify=sampled)
        self.resource_monitor.start()

    @property
    def video_mode(self):
        return bool(self.cfg.video_mode)

    @property
    def playing(self):
        return self.cfg.is_playing

    @playing.setter
    def playing(self, value):
        self.cfg.is_playing = value

    @property
    def direction(self):
        return self.cfg.play_direction

    @direction.setter
    def direction(self, value):
        self.cfg.play_direction = value

    @property
    def is_closed(self):
        return self.closed.is_set()

    def close(self, *, wait=True, remove_cache=False):
        self.closed.set()
        with self._performance_changed:
            self._performance_changed.notify_all()
        with self._export_changed:
            self._export_changed.notify_all()
        self.playing = False
        self.image_notice.set()
        self.video_notice.set()
        self.cancel_export()
        self._canvas_tiles.close()
        with self.lock:
            if isinstance(self.frame, PageEncoding):
                self.frame = None
            input_executor, self._input_executor = self._input_executor, None
            pending, self._pending_input = self._pending_input, None
            completion, self._command_completion = self._command_completion, None
            refresh, self._pending_refresh = self._pending_refresh, None
        if completion is not None:
            completion.cancel()
        if refresh is not None:
            refresh.future.add_done_callback(self._discard_refresh)
        if pending is not None:
            pending.add_done_callback(self._discard_prepared_input)
        if input_executor is not None:
            # A completion callback can still need the session lock before the worker exits.
            input_executor.shutdown(wait=wait, cancel_futures=True)
        with self.lock:
            save_pool, video, images = self.save_pool, self.video_pipeline, self.image_pipeline
        # A pending original-frame edit can finish on the writer thread and
        # take the session lock to reject the now-closed request. Never join
        # its executor (or an export callback) while holding that lock.
        if save_pool is not None:
            save_pool.shutdown(wait=wait, cancel_futures=True)
        self.resource_monitor.close()
        self.memory_reclaimer.close()
        if video is not None:
            video.shutdown(wait=wait)
        images.close()
        with self.lock:
            if self.manager is not None:
                self.manager.clear_cache()
            self._image_snapshot = self._image_snapshot_key = None
        if wait and self.directory is None:
            self.processing.cleanup_future.result()
        if self.directory is None and not remove_cache:
            return
        pools = [images.coordinator, images.pool, images.display, *images.retired_pools,
                 save_pool, input_executor]
        if video is not None:
            if self.directory is None and Path(video.cache_dir).absolute() != images.cache_root.absolute():
                raise ValueError('Image and video cache roots differ; refusing recursive cleanup')
            pools.extend(video.worker_pools())
        from .cache_layout import schedule_cache_removal
        cleanup = schedule_cache_removal(images.cache_root, pools, (self.processing.cleanup_future, *self._batch_cleanups),
                                         temporary=self.directory)
        # A caller may remove the parent directory as soon as a blocking
        # close returns, including when it supplied the cache root itself.
        if wait:
            cleanup.result()
            if self.directory is not None:
                return
        return cleanup

    def configuration_store(self, directory, **options):
        from .config_values import ConfigurationStore
        options.setdefault('seed', PACKAGE / 'configs')
        return ConfigurationStore(directory, fonts=self.font_catalog, **options)

    def capture_configuration(self, store, values, *, presentation, sidebar_width=None, role='session', interval_edited=True):
        """Persistable settings from an editor, independent of the active render."""
        values = dict(values)
        cfg = self.cfg
        for field, effective in (('cache_frames', cfg.cache_num), ('cache_multiplier', cfg.cache_multiplier)):
            if field not in values:
                continue
            try:
                values[field] = str(positive_cache_integer(values[field]))
            except ValueError:
                values[field] = str(effective)
        if 'interval' in values:
            interval = self.play_interval_setting(values['interval'])
            if not interval_edited and cfg.manual_interval is not None and self._is_interval_writeback(interval):
                interval = cfg.manual_interval
            values['interval'] = str(interval)
        if 'skip_frames' in values:
            values['skip_frames'] = str(self._skip_frames(values['skip_frames']))
        document = store.capture(values, role=role, **presentation, **self.exif_configuration())
        state = document.get('window_state')
        document['window_state'] = {**(state if isinstance(state, dict) else {}), 'sidebar_width_dip': sidebar_width}
        return document

    def configuration_values(self):
        """Read the editor values independently of the applied settings."""
        return {**self.options, **(self._configuration_draft or {})}

    def save_configuration_draft(self, store, document, *, persist=True):
        self.set_configuration_draft(document['output'])
        if persist:
            store.save('session', document)

    @contextmanager
    def configuration_feedback(self):
        try:
            yield
        except (OSError, TypeError, ValueError) as error:
            self._show_action_notice(str(error))
            self._configuration_failure = self.action_notice
            raise
        else:
            if self.action_notice is self._configuration_failure:
                self.action_notice = None
            self._configuration_failure = None

    def save_manual_configuration(self, store, document):
        store.save('save', document)

    def export_configuration_file(self, store, path, document, *, overwrite=True):
        store.export_file(path, document, overwrite=overwrite)
        self._show_action_notice('Exported: {path}', path=str(path))

    def _display_settings_for_cache(self, values):
        draft = {**self.options, **values}
        fields = DISPLAY_SETTINGS
        if draft['cache_save_format'] != 1 and draft['cache_quality_follow_save']:
            fields = fields | {'save_quality'}
        if draft['cache_save_format'] != 0 and draft['cache_png_compression_follow_save']:
            fields = fields | {'png_compression'}
        return fields

    def set_configuration_draft(self, values):
        previous = self._configuration_draft or self.options
        if any(previous.get(name, self.options.get(name)) != values[name]
               for name in self._display_settings_for_cache(values).intersection(values)):
            self.action_notice = None
        self._configuration_draft = dict(values)

    def _retain_configuration_edits(self, submitted, previous):
        newer = {name: value for name, value in (self._configuration_draft or {}).items()
                 if previous.get(name, submitted.get(name)) != value}
        self._configuration_draft = newer or None

    def restore_configuration(self, store, role, *, document=None, path=None, defaults=None,
                              legacy_fonts=(), persist=True):
        """Load a configuration and stage the settings used by both frontends."""
        from .config_values import merge_config_document, normalize_hotkeys, normalize_staged_view_settings, setting_limits
        from .languages import DEFAULT_LANGUAGE, LANGUAGE_INFO

        factory = store.load('reset')
        if role == 'import':
            config = store.import_file(path) if path is not None else store.import_document(document)
        elif role == 'file':
            config = merge_config_document(store.read(path), factory)
        else:
            config = store.load(role, legacy_fonts=legacy_fonts)
        schema = {**(defaults or {}), **self.defaults}
        limits = {**setting_limits(), 'title_font': (0, max(0, len(self.font_catalog) - 1)),
                  'customfunc_choice': (0, max(0, len(get_available_algorithms()) - 1))}
        values = config['output']
        for name, default in schema.items():
            value = values.get(name)
            if type(default) is str and type(value) in (int, float):
                value = str(value)
            if type(default) is list and type(value) is list:
                if (len(value) not in (3, 4)
                        or any(type(part) is not int or not 0 <= part <= 255 for part in value)):
                    value = default
                elif len(value) == 3:
                    value = [*value, default[3]]
            bounds = limits.get(name)
            if type(value) is not type(default) or (bounds is not None and not bounds[0] <= value <= bounds[1]):
                value = default
            if name in ('cache_frames', 'cache_multiplier'):
                try:
                    value = str(positive_cache_integer(value))
                except ValueError:
                    value = default
            values[name] = value
        values['interval'] = str(self.play_interval_setting(values['interval']))
        values['skip_frames'] = str(self._skip_frames(values['skip_frames']))
        normalize_staged_view_settings(values)
        language = config.get('language')
        if not isinstance(language, str) or language not in LANGUAGE_INFO:
            config['language'] = DEFAULT_LANGUAGE
        config['hotkeys'] = normalize_hotkeys(config.get('hotkeys'), factory['hotkeys'])
        self._validated_exif_sections(config)
        if store.profile is not None and role == 'session':
            store.profile.remember(config)
        elif persist:
            store.save('session', config, replace_session=True)
        playback = self.apply_loaded_configuration(config, values)
        if role == 'session' and not self.has_source:
            self.options.update(values)
        self.set_export_directory(values['output_directory'])
        self.set_configuration_draft(values)
        return config, playback

    def _validated_exif_sections(self, document):
        display = document.get('exif_display', self.exif)
        mappings = document.get('exif_tag_mappings', self.exif_mappings)
        if not isinstance(display, dict) or not isinstance(mappings, dict):
            raise ValueError('Invalid EXIF configuration')
        return display, mappings

    def stage_exif_configuration(self, document):
        display, mappings = self._validated_exif_sections(document)
        self.exif = {key: value for key, value in display.items() if type(value) is bool}
        self.exif_mappings = copy.deepcopy(mappings)

    def exif_configuration(self):
        return dict(exif_display=dict(self.exif), exif_tag_mappings=copy.deepcopy(self.exif_mappings))

    def prepare_preferences(self, changes, hotkeys, default_hotkeys):
        """Validate and normalize an editor submission without changing the session."""
        from .config_values import INVALID_SHORTCUT, normalize_hotkeys

        if not isinstance(changes, dict):
            raise ValueError('Invalid preferences')
        bindings = changes.get('hotkeys', {})
        fields = changes.get('exif_display', {})
        if not isinstance(bindings, dict):
            raise ValueError(INVALID_SHORTCUT)
        if not isinstance(fields, dict) or any(k not in self.exif or type(v) is not bool for k, v in fields.items()):
            raise ValueError('Invalid exif_display')
        return dict(hotkeys=normalize_hotkeys({**hotkeys, **bindings}, default_hotkeys, strict=True),
                    exif_display={**self.exif, **fields})

    def update_preferences(self, changes, hotkeys, default_hotkeys, *, persist=None):
        prepared = self.prepare_preferences(changes, hotkeys, default_hotkeys)
        result = prepared['hotkeys']
        previous_exif, previous_draft = self.exif, self._configuration_draft
        self.exif = prepared['exif_display']
        if persist is not None:
            with self.configuration_feedback():
                try:
                    persist(result)
                except (OSError, TypeError, ValueError):
                    self.exif, self._configuration_draft = previous_exif, previous_draft
                    raise
        return result

    def apply_loaded_configuration(self, document, values):
        self.stage_exif_configuration(document)
        self.cfg.interval_recommend = None
        self.cfg.manual_interval = None
        self.set_input_video_mode(values['video_mode'])
        self.options['choice_input_mode'] = values['choice_input_mode']
        self.set_canvas_box_selection(values['select_img_box'])
        self.options['power_mode'] = values['power_mode']
        if self.has_source:
            # The active source index and render layout change together on Refresh.
            values = {**values, 'skip_frames': self.cfg.skip_frames,
                      'parallel_sequential': self.cfg.parallel_sequential}
        playback = self.commit_playback_settings(values, interval_edited=True)
        self.options.update(cache_frames=str(playback.controls.cache_frames),
                            cache_multiplier=str(playback.controls.cache_multiplier))
        return playback

    def configure(self, values):
        from .config_values import normalize_staged_view_settings

        if not isinstance(values, dict):
            raise ValueError('Expected settings')
        for key, value in values.items():
            if key not in self.defaults or type(value) is not type(self.defaults[key]):
                raise ValueError(f'Invalid setting: {key}')
        options = normalize_staged_view_settings({**self.options, **values}, values)
        if not 0 <= options['choice_input_mode'] <= 3:
            raise ValueError('Invalid input mode')
        options['interval'] = str(self.play_interval_setting(options['interval']))
        return options

    def capture_input_settings(self, values, mode, video, *, interval_edited):
        options = {**values, 'choice_input_mode': mode, 'video_mode': video}
        if self.cfg.video_mode and self.cfg.manual_interval is not None and not interval_edited:
            try:
                if self._is_interval_writeback(self.normalize_play_interval(options['interval'])):
                    options['interval'] = str(self.cfg.manual_interval)
            except (ValueError, TypeError, OverflowError):
                pass
        return options

    def load(self, paths, options, *, preserve=False, parallel_list=None):
        """Validate a source selection before replacing the active browsing state."""
        if self._pending_input is not None or self._pending_refresh is not None:
            raise ValueError('A source selection or refresh is already loading')
        from .config_values import normalize_staged_view_settings

        options = normalize_staged_view_settings({**self.options, **options}, options)
        if parallel_list is not None:
            options['choice_input_mode'] = 2
        draft = dict(self._configuration_draft or {})
        self._begin_input_feedback(paths, options, parallel_list)
        try:
            inputs = self.read_parallel_paths(parallel_list) if parallel_list is not None else paths
            prepared = self._prepare_input(inputs, options, preserve)
            self._retire_previous_input(prepared, self.video_pipeline)
            self._input_replacing.clear()
            result = self._install_input(prepared, options, preserve)
            self._retain_configuration_edits(options, draft)
            self.settings_changed()
            return result
        except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
            self._report_input_error(error)
            raise
        finally:
            self._input_replacing.clear()

    def submit_load(self, paths, options, *, parallel_list=None, manual_text=None, include_playback=False):
        """Complete source replacement and report its result through a future.

        Once submitted, an open session finishes installing the source even
        if the caller stops waiting for the result. Closing the session
        discards a prepared source whose installation has not started.
        """
        with self.lock:
            try:
                options = self.configure(options)
                if parallel_list is not None:
                    options['choice_input_mode'] = 2
                elif options['choice_input_mode'] == 2 and manual_text is not None:
                    paths = self.parse_parallel_paths(manual_text)
            except (TypeError, ValueError) as error:
                submitted = options if isinstance(options, dict) else {}
                mode = 2 if parallel_list is not None else submitted.get('choice_input_mode')
                path = str(parallel_list) if parallel_list is not None else (
                    ', '.join(map(str, paths)) if isinstance(paths, list) else '')
                self.report_input_failure(error, mode=mode, video=submitted.get('video_mode'), path=path)
                raise
            pending = self.begin_load(paths, options, parallel_list=parallel_list)
            def install():
                self.finish_load(pending)
                row_col = self.resolved_grid_setting(options['row_col'])
                if not include_playback:
                    return {'row_col': row_col} if row_col is not None else None
                controls = self.playback_controls()
                return dict(row_col=row_col, manual_interval=controls.manual_interval,
                            interval_text=controls.interval_text, video_mode=self.video_mode)

            return self._complete_preparation(pending, install)

    @staticmethod
    def _preparation_result(future, cancellation_message):
        try:
            return future.result()
        except CancelledError:
            raise RuntimeError(cancellation_message) from None

    def _complete_preparation(self, preparation, finish):
        """Finish a submitted command on the session dispatcher."""
        completion = self._command_completion = Future()

        def commit():
            with self.lock:
                if self.closed.is_set():
                    return
                notify = completion.set_running_or_notify_cancel()
                failure = None
                try:
                    result = finish()
                except Exception as error:
                    failure = error
                finally:
                    self._command_completion = None
            if notify:
                if failure is None:
                    completion.set_result(result)
                else:
                    completion.set_exception(failure)

        def ready(_future):
            if not self.closed.is_set():
                self._dispatch(commit)

        if preparation is None:
            commit()
        else:
            preparation.add_done_callback(ready)
        return completion

    def begin_load(self, paths, options, *, parallel_list=None):
        """Prepare a selection in a worker while the current page remains usable."""
        with self.lock:
            if self.closed.is_set():
                raise RuntimeError('Session closed')
            if self._pending_input is not None or self._pending_refresh is not None:
                raise ValueError('A source selection or refresh is already loading')
            options = {**self.options, **options}
            if self._input_executor is None:
                self._input_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='prepare-input')

            previous = self.video_pipeline
            draft = dict(self._configuration_draft or {})
            self._begin_input_feedback(paths, options, parallel_list)

            def prepare():
                inputs = self.read_parallel_paths(parallel_list) if parallel_list is not None else paths
                prepared = self._prepare_input(inputs, options, False)
                self._retire_previous_input(prepared, previous)
                return prepared, options, draft

            self._pending_input = self._input_executor.submit(prepare)
            return self._pending_input

    def finish_load(self, pending):
        with self.lock:
            if self.closed.is_set() or self._pending_input is not pending:
                raise RuntimeError('Source selection is no longer active')
            if not pending.done():
                raise RuntimeError('Source selection is still loading')
            self._pending_input = None
            try:
                prepared, options, draft = self._preparation_result(pending, 'Source selection is no longer active')
                self._input_replacing.clear()
                result = self._install_input(prepared, options, False)
                self._retain_configuration_edits(options, draft)
                self.settings_changed()
                return result
            except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
                self._report_input_error(error)
                raise
            finally:
                self._input_replacing.clear()

    @staticmethod
    def _discard_prepared_input(pending):
        if pending.cancelled() or pending.exception() is not None:
            return
        (_, pipeline, _, _), _, _ = pending.result()
        if pipeline is not None:
            pipeline.shutdown(wait=True)

    def _retire_previous_input(self, prepared, previous_pipeline, *, pause=True):
        """Drain previous video workers before reusing their disk cache paths."""
        backend, pipeline, _, _ = prepared
        try:
            if self.closed.is_set():
                raise RuntimeError('Session closed')
            self._input_replacing.set()
            if pause:
                self.playing = False
            if previous_pipeline is not None:
                previous_pipeline.shutdown(wait=True)
            if pipeline is not None and backend.config.video_mode:
                pipeline.init_video_frame_cache()
                if self.directory is None:
                    # Only a fixed root reuses image page and catalog names.
                    # Bind the lock before the new video can schedule a page.
                    # Both pipelines must share the same publication lock.
                    pipeline._cache_io_lock = self.image_pipeline.page_io_lock  # skipcq: PYL-W0212
        except Exception:
            if pipeline is not None:
                pipeline.shutdown(wait=True)
            raise

    @property
    def replacing_input(self):
        return self._input_replacing.is_set()

    @property
    def input_video_mode(self):
        return self.cfg.video_mode if self._preferred_video_mode is None else self._preferred_video_mode

    def set_input_video_mode(self, video):
        """Choose the media type for the next open and preserve the loaded page."""
        if type(video) is not bool:
            raise ValueError('Invalid video mode')
        self.options['video_mode'] = video
        if self.input_feedback is not None and self.input_feedback[0] in ('Input error', 'Cancelled'):
            self.input_feedback = None
        if getattr(self.manager, 'type', None) is None:
            self.cfg.video_mode = video
            self._preferred_video_mode = None
            return
        self._preferred_video_mode = video if video != self.cfg.video_mode else None

    def select_input_video_mode(self, video):
        self.set_input_video_mode(video)
        changed = not self.has_source and self.apply_budget(self.options['power_mode'])
        self.settings_changed('video_mode')
        return changed

    def select_input_mode(self, mode):
        if type(mode) is not int or not 0 <= mode < len(INPUT_NAMES):
            raise ValueError('Invalid input mode')
        self.options['choice_input_mode'] = mode
        self.settings_changed('choice_input_mode')

    def input_mode_prompt(self):
        if getattr(self.manager, 'type', None) is not None and self.input_video_mode == self.cfg.video_mode:
            return ''
        return ('Video mode: please select a video input' if self.input_video_mode
                else 'Image mode: please select an image input')

    def _begin_input_feedback(self, paths, options, parallel_list=None):
        label = str(parallel_list) if parallel_list is not None else (
            ', '.join(map(str, paths)) if isinstance(paths, (tuple, list)) else '')
        video = options['video_mode']
        self.input_feedback = ('Loading', 'Loading videos' if video else 'Loading images',
                               options['choice_input_mode'], video, label)

    @staticmethod
    def _translate():
        from .localization import tr
        return tr

    @staticmethod
    def _input_error_feedback(error, mode, video, path):
        if isinstance(error, UnsupportedVideoFile):
            return 'Input error', error.template, mode, video, error.path
        return 'Input error', str(error), mode, video, path

    def _report_input_error(self, error):
        if self.input_feedback is None:
            self._begin_input_feedback(None, self.options)
        self.input_feedback = self._input_error_feedback(error, *self.input_feedback[2:])

    def report_input_failure(self, error, *, mode=None, video=None, path=''):
        if self._pending_input is not None or self._pending_refresh is not None:
            return
        if type(mode) is not int or not 0 <= mode < len(INPUT_NAMES):
            mode = self.options['choice_input_mode']
        if type(video) is not bool:
            video = self.input_video_mode
        self.input_feedback = self._input_error_feedback(error, mode, video, path)

    def _show_action_notice(self, label, **arguments):
        self.action_notice = (label, arguments)
        if self.input_feedback and self.input_feedback[0] in ('Input error', 'Cancelled'):
            self.input_feedback = None

    def has_status_error(self, error):
        if self._pending_refresh is not None:
            return False
        if self.input_feedback:
            return self.input_feedback == self._input_error_feedback(error, *self.input_feedback[2:])
        return not self._display_error and self.action_notice == (str(error), {})

    def cancel_source_selection(self, mode, video, *, input_revision=None):
        if type(mode) is not int or not 0 <= mode <= 3 or type(video) is not bool:
            raise ValueError('Invalid input selection')
        if input_revision is not None and input_revision != self.input_revision:
            return
        if self._pending_input is None and self._pending_refresh is None:
            self.input_feedback = ('Cancelled', 'Input selection cancelled', mode, video, '')

    def input_status(self, translate, *, feedback=None, mode=None):
        if feedback is None:
            feedback = ('Ready', self.input_mode_prompt(),
                        self.options['choice_input_mode'] if mode is None else mode, self.input_video_mode, '')
        state, message, mode, video, path = feedback
        first = f"{translate('Video' if video else 'Image')} | {translate(state)}"
        source = translate(input_mode_label(INPUT_NAMES[mode]) if 0 <= mode < len(INPUT_NAMES) else 'Input')
        if message == UnsupportedVideoFile.template:
            return first, source + ' | ' + translate(message).format(path=path)
        if message:
            source += ' | ' + translate(message)
        if path:
            source += ' | ' + str(path)
        return first, source

    def _install_input(self, prepared, options, preserve, *, refresh=False):
        backend, pipeline, path_names, params = prepared
        previous_frame = self.frame
        previous_page = self.manager.action_count if preserve and self.manager else 0
        resume = refresh and self.playing
        direction = self.direction
        if self.directory is None:
            self.image_pipeline.invalidate()
        else:
            previous = self.image_pipeline
            previous.close()
            if previous.cache_root != self.root:
                pools = [previous.coordinator, previous.pool, previous.display, *previous.retired_pools]
                self._batch_cleanups = [job for job in self._batch_cleanups if not job.done()]
                from .cache_layout import schedule_cache_removal
                self._batch_cleanups.append(schedule_cache_removal(
                    previous.cache_root, pools, (previous.processing.cleanup_future,), session=self.directory,
                    reader=self.save_future))
            self._batch_number += 1
            root = pipeline.cache_dir if pipeline is not None else self._batch_root(False, self._batch_number)
            self.image_pipeline = ImagePipeline(MediaLayout(root).composed, self._image_ready, self._dispatch)
            self.processing = self.image_pipeline.processing

        # Keep the session's configuration reference stable for attached controls.
        vars(self.cfg).update(vars(backend.config))
        backend.config = self.cfg
        self.backend = backend
        self.manager, self.options, self.sources = backend.manager, options, path_names
        self.settings_notice = self.action_notice = None
        if options['choice_input_mode'] == 2:
            self._manual_sources[self.video_mode] = tuple(path_names)
        self.video_pipeline = pipeline
        self._preferred_video_mode = None
        if pipeline is not None:
            pipeline.shared_config = self.cfg
        self.serial += 1
        self.video_context = self.image_context = None
        self._pending_file_page = None
        self.waiting_for_page = False
        self._playback_started_at = self._requested_playback_batch = self._acknowledged_revision = None
        self.last_position = self._index_selection = None
        self._index_visible = self._pending_index_selection = None
        self._recent_index_positions.clear()
        self._fit_target = None
        self.canvas_info = self.presented_batch = None
        self.displayed_video_key = None
        self._display_error = None
        self.input_feedback = None
        self.canvas_box_selection = None
        self._presented_video_token = None
        self.raw_files = {}
        if not preserve:
            self.status_grid = self.slot = 0
            self.boxes, self.box_colours = [], []
            self.selected_box = -1
        self.frame = previous_frame if refresh else None
        if not refresh:
            self._canvas_tiles.set_source(None)
        self.resource_monitor.reset_playback()
        self.budget_key = None
        if refresh:
            self.playing = resume
            self.direction = direction
            return
        self.input_revision += 1
        self.commit_playback_settings(options, interval_edited=True)
        self.publish_layout(params)
        self.backend.select_refresh_page(previous_page + 1)
        if isinstance(previous_frame, Path):
            previous_frame.unlink(missing_ok=True)
        return self.render(layout_ready=True)

    def _prepare_input(self, paths, options, preserve, *, discovered_videos=None):
        if not isinstance(paths, list) or not paths or any(
            not isinstance(path, str) or not path.strip() for path in paths
        ):
            raise ValueError('Enter one local path per line')
        paths = [Path(path).expanduser().resolve(strict=True) for path in paths]
        choice = options['choice_input_mode']
        if type(choice) is not int or not 0 <= choice <= 3:
            raise ValueError('Invalid input mode')
        if choice != 2 and len(paths) != 1 and not (choice == 1 and options['video_mode']):
            raise ValueError('This input mode requires one path')
        kind = (2, 0, 1, 3)[choice]
        cfg = SharedConfig()
        cfg.video_mode = options['video_mode']
        cfg.status_input_mode = choice
        cfg.skip_frames = self._skip_frames(options['skip_frames'])
        cfg.parallel_to_sequential = bool(options['parallel_to_sequential'] and choice in (1, 2))
        cfg.parallel_sequential = options['parallel_sequential']
        cfg.input_mode = 1 if kind in (0, 1) else kind
        cfg.play_direction = self.cfg.play_direction
        for name in ('debug_video', 'debug_image', 'debug_thread'):
            setattr(cfg, name, getattr(self.cfg, name))
        manager = ImgManager(exif_settings=(self.exif, self.exif_mappings))
        backend = ViewerBackend(manager, cfg, request_page=self.request_page)
        pipeline = None
        try:
            if cfg.video_mode:
                videos = discovered_videos
                if videos is None:
                    videos = [str(path) for path in self.video_source_paths(paths, choice)]
                if not videos:
                    raise ValueError(NO_SUPPORTED_VIDEOS)
                budget = resource_budget(options['power_mode'], True)
                cfg.power_mode = options['power_mode']
                cfg.thread, cfg.memory_budget = budget.workers, budget.memory
                cache_dir = self._batch_root(True, self._batch_number + 1)
                pipeline = self._new_video_pipeline(cfg, manager, cache_dir=cache_dir, page_event=self.video_notice)
                backend.prepare_video_sources(pipeline, videos, translate=self._translate())
            else:
                source = [str(path) for path in paths] if choice == 2 else str(paths[0])
                backend.stage_images(source, kind, cfg.parallel_to_sequential)
                if kind == 3:
                    manager._list_signature = self._image_list_signature(manager.input_path)
                if self.frame_output == 'pixels':
                    pipeline = self._new_video_pipeline(cfg, manager, cache_dir=self._batch_root(False, self._batch_number + 1))
            boxes, colours = (self.boxes, self.box_colours) if preserve else ((), ())
            params = backend.apply_parameters(ViewerParameters.capture(
                options, boxes, colours, self.fonts, bool(boxes)), self.root, pipeline)
        except Exception:
            if pipeline is not None:
                pipeline.shutdown(wait=True)
                if self.directory is not None and cfg.video_mode:
                    shutil.rmtree(pipeline.cache_dir, ignore_errors=True)
            raise
        return backend, pipeline, [str(path) for path in paths], params

    def manual_source_paths(self, video=None):
        """Return the last applied manual selection for the selected media type."""
        return self._manual_sources.get(self.input_video_mode if video is None else video, ())

    @staticmethod
    def parse_parallel_paths(text):
        """Parse one path per line while preserving order and repetitions."""
        if not isinstance(text, str):
            raise ValueError('Enter one local path per line')
        paths = []
        for line in text.splitlines():
            # Pasted lists can include a UTF-8 BOM on an otherwise blank line.
            path = re.sub(r"^[\s\ufeff]+|[\s\ufeff]+$", "", line)
            if len(path) > 1 and path[0] == path[-1] and path[0] in ('"', "'"):
                path = path[1:-1]
            if path:
                paths.append(path)
        return paths

    @classmethod
    def read_parallel_paths(cls, filename):
        listing = Path(filename).expanduser().resolve(strict=True)
        try:
            contents = listing.read_text(encoding='utf-8-sig')
        except UnicodeDecodeError:
            contents = listing.read_text()
        return [str(listing.parent / Path(path).expanduser()) for path in cls.parse_parallel_paths(contents)]

    def save_parallel_paths(self, directory):
        try:
            if self.manager is None or loaded_input_mode(self.manager, self.cfg) != 'Parallel manual':
                raise ValueError('First, need to select parallel manual')
            output = Path(directory).expanduser()
            if not directory or not output.is_dir():
                raise ValueError('First, need to select the output dir')
            path = output / 'input_flist_parallel_manual.txt'
            path.write_text(''.join(f'{source}\n' for source in self.sources), encoding='utf-8')
        except (OSError, TypeError, ValueError) as error:
            self._show_action_notice(str(error))
            raise
        self._show_action_notice('Exported: {path}', path=str(path))
        return path

    @staticmethod
    def video_source_paths(paths, choice):
        if choice == 1:
            if len(paths) == 1:
                return sorted(folder_videos(paths[0]))
            # Preserve drop order across roots and the usual sort within each.
            # An overlapping root must not allocate a second decoder per file.
            videos = {}
            for root in dict.fromkeys(paths):
                files = folder_videos(root)
                if not files:
                    raise ValueError(NO_SUPPORTED_VIDEOS)
                for filename in sorted(files):
                    videos.setdefault(os.path.normcase(filename), filename)
            return list(videos.values())
        if choice == 3:
            return read_video_file_list(paths[0], diagnose_empty=True)
        return paths

    @staticmethod
    def _skip_frames(value):
        try:
            return max(0, int(float(value)))
        except (ValueError, TypeError, OverflowError):
            return 0

    def commit_interval(self, value, *, edited=False):
        """Keep the manual floor separate from the effective playback interval."""
        cfg = self.cfg
        previous = cfg.interval
        interval = self.play_interval_setting(value)
        if cfg.video_mode:
            if edited or not self._is_interval_writeback(interval):
                cfg.manual_interval = interval
            elif cfg.manual_interval is None:
                interval = previous
            if cfg.manual_interval is not None:
                interval = max(cfg.manual_interval, cfg.interval_recommend or 0.)
        cfg.interval = interval
        manual = cfg.manual_interval if cfg.video_mode and cfg.manual_interval is not None else interval
        self.options['interval'] = str(manual)
        return abs(previous - interval) > 1e-9

    def _require_stable_input(self):
        if self.replacing_input:
            raise ValueError('A source selection is already loading')

    def set_playback_interval(self, value, *, edited):
        self._require_stable_input()
        value = self.configure({'interval': value})['interval']
        changed = self.commit_interval(value, edited=edited)
        self.settings_changed('interval')
        return changed

    def commit_playback_settings(self, options, *, interval_edited=False):
        """Commit plain control values. Clients present validation and timer changes."""
        cfg = self.cfg
        interval_changed = self.commit_interval(options['interval'], edited=interval_edited)
        skip = self._skip_frames(options['skip_frames'])
        if self.video_pipeline is not None:
            self.video_pipeline.change_sample_step(skip)
        else:
            cfg.skip_frames = skip
        if self.manager is not None:
            self.manager.skip = cfg.skip_frames
        cfg.parallel_sequential = options['parallel_sequential']
        invalid = self._set_cache_settings(options)
        budget_changed = self.apply_budget(options['power_mode'])
        return self._record_cache_validation(invalid, interval_changed, budget_changed)

    def _record_cache_validation(self, invalid, interval_changed=False, budget_changed=False):
        result = PlaybackSettingsResult(invalid, interval_changed, budget_changed, self.playback_controls())
        if invalid:
            self._show_action_notice('Invalid parameter: ', playback=result)
        elif self.action_notice and self.action_notice[0] == 'Invalid parameter: ':
            self.action_notice = None
        return result

    def _set_cache_settings(self, values):
        invalid = []
        for key, attr in (('cache_frames', 'cache_num'), ('cache_multiplier', 'cache_multiplier')):
            try:
                setattr(self.cfg, attr, positive_cache_integer(values[key]))
            except ValueError:
                invalid.append(key)
        return tuple(invalid)

    def change_cache_settings(self, values):
        """Apply the cache radius without committing draft layout or sampling changes."""
        if self.replacing_input:
            return None
        before = (self.cfg.cache_num, self.cfg.cache_multiplier)
        invalid = self._set_cache_settings(values)
        result = self._record_cache_validation(invalid)
        cache = {key: result.controls.values()[key] for key in ('cache_frames', 'cache_multiplier')}
        self.options.update(cache)
        if self.has_source and before != (result.controls.cache_frames, result.controls.cache_multiplier):
            self.render(layout_ready=True)
        self.settings_changed(*cache)
        return result

    def zoom_display_scale(self, value, direction, *, accelerated=False):
        """Scale about the current horizontal display ratio using one wheel step."""
        if direction not in (-1, 1):
            raise ValueError('Invalid zoom direction')
        try:
            scale = float(value.split(',', 1)[0])
        except (ValueError, TypeError, AttributeError):
            scale = 1.0
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        offset = scale - 1 if scale >= 1 else 1 - 1 / scale
        offset += direction * (0.5 if accelerated else 0.1)
        scale = max(1e-6, 1 + offset if offset >= 0 else 1 / (1 - offset))
        return f'{scale:.8g},{scale:.8g}'

    def begin_refresh(self, options, *, page=None, magnifier=None, interval_edited=False, check_sources=True):
        """Take the submitted settings and prepare source changes away from the UI."""
        with self.lock:
            if self.closed.is_set():
                raise RuntimeError('Session closed')
            if self._pending_input is not None or self._pending_refresh is not None:
                raise ValueError('A source selection or refresh is already loading')
            self.action_notice = None
            if self.input_feedback and self.input_feedback[0] in ('Input error', 'Cancelled'):
                self.input_feedback = None
            options = dict(options)
            magnifier = bool(self.boxes) if magnifier is None else magnifier
            future = None
            if self.has_source and not check_sources:
                if self.video_mode:
                    check_sources = self._skip_frames(options['skip_frames']) != self.cfg.skip_frames
                else:
                    sequential = bool(options['parallel_to_sequential'] and self.manager.type in (0, 1))
                    check_sources = sequential != self.manager.parallel_to_sequential
            if self.has_source and check_sources:
                if self._input_executor is None:
                    self._input_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='prepare-input')
                if self.video_mode and self.video_pipeline is not None:
                    future = self._input_executor.submit(
                        self._prepare_video_refresh, options, self.video_pipeline,
                        tuple(self.sources), tuple(self.cfg.real_video_path), getattr(self.cfg, 'status_input_mode', None),
                        getattr(self.backend, 'loaded_video_index', None), self.cfg.thread)
                elif not self.video_mode and getattr(self.manager, 'input_path', None) is not None:
                    future = self._input_executor.submit(
                        self._prepare_image_refresh, copy.copy(self.manager), options['parallel_to_sequential'])
            live = ('interval', 'video_mode', 'choice_input_mode', 'power_mode', 'cache_frames', 'cache_multiplier')
            submitted = self.play_interval_setting(options['interval'])
            preserve_interval = not interval_edited and (
                self._is_interval_writeback(submitted) or self.cfg.video_mode and submitted == self.cfg.manual_interval)
            if page is None and self.has_source:
                page = self.requested_page() + 1
            job = RefreshJob(options, page, magnifier, interval_edited, future,
                             tuple((key, self.options[key]) for key in live) if future is not None else (),
                             dict(self._configuration_draft or {}), self._navigation_revision, preserve_interval)
            if future is not None:
                self._pending_refresh = job
            return job

    def _prepare_video_refresh(self, options, pipeline, inputs, current_paths, mode, loaded_index, workers):
        paths = current_paths
        if inputs and mode in (1, 3):
            paths = tuple(str(path) for path in self.video_source_paths(list(map(Path, inputs)), mode))
        if not paths:
            # Some in-process clients prepare a frame-backed video source directly.
            if not inputs and not current_paths:
                return PreparedRefresh()
            raise ValueError(NO_SUPPORTED_VIDEOS)
        skip = self._skip_frames(options['skip_frames'])
        index = ViewerBackend.video_index_key(paths, skip)
        if inputs and (paths != current_paths or loaded_index is not None and index[1] != loaded_index[1]):
            # Leave the installed decoder, cache and frame alone until the new source is valid.
            applied = {**options, 'video_mode': True, 'choice_input_mode': mode}
            prepared = self._prepare_input(list(inputs), applied, False, discovered_videos=list(paths))
            self._retire_previous_input(prepared, pipeline, pause=False)
            return PreparedRefresh(replacement=prepared)
        if index != loaded_index:
            metadata = pipeline.probe_selection_metadata(paths, skip, workers)
            if not any(count for _, count, _ in metadata):
                raise ValueError(next((error for _, _, error in metadata if error), 'No decodable video frames'))
            return PreparedRefresh(index, tuple(metadata))
        return PreparedRefresh(index)

    def _prepare_image_refresh(self, source, sequential):
        sequential = bool(sequential and source.type in (0, 1))
        if source.type == 3:
            signature = self._image_list_signature(source.input_path)
            unchanged = signature == getattr(source, '_list_signature', None)
        else:
            signature = self.backend.image_folder_signature(source)
            unchanged = signature == getattr(source, '_folder_signature', None)
        if unchanged and source.parallel_to_sequential == sequential:
            return PreparedRefresh()
        images = ImgData()
        images.format_group = source.format_group
        ViewerBackend(images).open_images(source.input_path, source.type, sequential)
        if source.type == 3:
            images._list_signature = signature
        else:
            images._folder_signature = self.backend.image_folder_signature(images)
        return PreparedRefresh(images=images)

    @staticmethod
    def _discard_refresh(future):
        if not future.cancelled() and future.exception() is None:
            replacement = future.result().replacement
            if replacement is not None and replacement[1] is not None:
                replacement[1].shutdown(wait=True)

    def finish_refresh(self, job):
        """Apply one completed refresh on the same dispatcher as other commands."""
        with self.lock:
            prepared = PreparedRefresh()
            if job.future is not None:
                if self.closed.is_set() or self._pending_refresh is not job:
                    raise RuntimeError('Refresh is no longer active')
                if not job.future.done():
                    raise RuntimeError('Refresh is still loading')
                self._pending_refresh = None
                try:
                    prepared = self._preparation_result(job.future, 'Refresh is no longer active')
                except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
                    mode = getattr(self.cfg, 'status_input_mode', None)
                    self._begin_input_feedback(self.sources, dict(
                        self.options, video_mode=self.cfg.video_mode, choice_input_mode=mode if mode is not None
                        else self.options['choice_input_mode']))
                    self._report_input_error(error)
                    raise
                finally:
                    self._input_replacing.clear()
                if self.input_feedback and self.input_feedback[0] == 'Input error':
                    self.input_feedback = None
            options = {**job.options, **{key: self.options[key] for key, value in job.live_values
                                           if self.options[key] != value}}
            if job.preserve_interval:
                options['interval'] = self.playback_controls().manual_interval
            page = job.page if job.navigation_revision == self._navigation_revision else self.requested_page() + 1
            try:
                result = self._apply_refresh(options, page=page, magnifier=job.magnifier,
                                             interval_edited=job.interval_edited, prepared=prepared)
            except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
                self._show_action_notice(str(error))
                raise
            self._retain_configuration_edits(job.options, job.draft)
            return result

    def submit_refresh_command(self, data, *, check_sources=True):
        """Interpret a frontend refresh command and return its completion future."""
        zoom = data['action'] == 'zoom-display'
        direction = data['direction'] if zoom else None
        if zoom and direction is None:
            raise ValueError('Invalid zoom direction')
        return self.submit_refresh(
            data['settings'], page=data.get('page'), magnifier=data.get('magnifier'),
            interval_edited=bool(data.get('interval_edited')), check_sources=check_sources,
            zoom_direction=direction, accelerated=data.get('accelerated', False))

    def submit_refresh(self, options, *, page=None, magnifier=None, interval_edited=False,
                       check_sources=True, zoom_direction=None, accelerated=False):
        """Submit a refresh or zoom and return a future for the applied settings."""
        with self.lock:
            args = dict(magnifier=magnifier, interval_edited=interval_edited, check_sources=check_sources,
                        zoom_direction=zoom_direction, accelerated=accelerated)
            if zoom_direction is None:
                return self._submit_refresh(options, page=page, **args)
            scale = options.get('show_scale', self.options['show_scale']) if isinstance(options, dict) else None
            previous = self._display_zoom_tail
            if previous is None or previous[0].done():
                pending = self._submit_refresh(options, page=page, scale_input=scale, **args)
            else:
                pending = self._queue_display_zoom(previous, options, page, scale, args)
            self._display_zoom_tail = pending, scale
            return pending

    def _submit_refresh(self, options, *, page, magnifier, interval_edited, check_sources,
                        zoom_direction, accelerated, scale_input=None):
        options = self._refresh_options(options, zoom_direction, accelerated)
        zoom = zoom_direction is not None
        job = self.begin_refresh(options, page=page, magnifier=magnifier,
                                 interval_edited=interval_edited, check_sources=check_sources and not zoom)
        return self._complete_preparation(
            job.future, lambda: self._complete_refresh(job, zoom=zoom, scale_input=scale_input))

    def _queue_display_zoom(self, previous, options, page, scale, args):
        result = Future()
        previous_result, previous_scale = previous
        input_revision, navigation_revision = self.input_revision, self._navigation_revision

        def deliver(completed):
            try:
                outcome = completed.result()
            except Exception as error:
                result.set_exception(error)
            else:
                result.set_result(outcome)

        def start(completed):
            if not result.set_running_or_notify_cancel():
                return
            try:
                with self.lock:
                    if self.closed.is_set() or input_revision != self.input_revision:
                        raise CancelledError()
                    values, base = options, scale
                    if not completed.cancelled() and completed.exception() is None:
                        previous_outcome = completed.result()
                        if scale in (previous_scale, previous_outcome.scale_input):
                            base = previous_outcome.scale
                            values = {**options, 'show_scale': base}
                    target = page if navigation_revision == self._navigation_revision else None
                    pending = self._submit_refresh(values, page=target, scale_input=base, **args)
            except Exception as error:
                result.set_exception(error)
            else:
                pending.add_done_callback(deliver)

        previous_result.add_done_callback(start)
        return result

    def _refresh_options(self, options, zoom_direction, accelerated):
        try:
            if isinstance(options, dict) and 'interval' not in options:
                options = {**options, 'interval': self.playback_controls().manual_interval}
            options = self.configure(options)
            if zoom_direction is not None:
                options['show_scale'] = self.zoom_display_scale(
                    options['show_scale'], zoom_direction, accelerated=accelerated)
        except (TypeError, ValueError) as error:
            if self._pending_input is None and self._pending_refresh is None:
                self._show_action_notice(str(error))
            raise
        return options

    def _complete_refresh(self, job, *, zoom=False, scale_input=None):
        result = self.finish_refresh(job)
        self.settings_changed()
        row_col = self.resolved_grid_setting(job.options['row_col']) if result.page is not None else None
        scale = self.options['show_scale'] if zoom else None
        return RefreshOutcome(result, row_col, scale, scale_input)

    def refresh_feedback(self, outcome):
        result = outcome.result
        feedback = self.playback_feedback(result.playback)
        feedback['page'] = None if result.page is None else result.page + 1
        fields = feedback['values']
        if outcome.scale is not None:
            fields['show_scale'] = outcome.scale
        if outcome.row_col is not None:
            fields['row_col'] = outcome.row_col
        return feedback

    def refresh_settings(self, options, *, page=None, magnifier=None, interval_edited=False, check_sources=True):
        """Synchronous entry point for automation and in-process command clients."""
        job = self.begin_refresh(options, page=page, magnifier=magnifier, interval_edited=interval_edited,
                                 check_sources=check_sources)
        if job.future is not None:
            wait((job.future,))
        return self.finish_refresh(job)

    def _apply_refresh(self, options, *, page, magnifier, interval_edited, prepared):
        """Apply a manual refresh and select its final page without waiting for pixels."""
        manager, cfg = self.manager, self.cfg
        if self.replacing_input:
            raise ValueError('A source selection is already loading')
        if prepared.replacement is not None:
            if page is None:
                page = self.requested_page() + 1
            selection_options = dict(self.options, video_mode=True, choice_input_mode=self.cfg.status_input_mode)
            self._install_input(prepared.replacement, selection_options, preserve=True, refresh=True)
            manager, cfg = self.manager, self.cfg
        options = dict(options)
        changed = {key for key, value in options.items() if self.options.get(key) != value}
        if magnifier is None:
            magnifier = bool(self.boxes)
        loaded = getattr(manager, 'type', None) is not None
        if loaded:
            if page is None:
                page = manager.action_count + 1
            # Validate before moving the cursor or submitting work.
            params = self.prepare_layout(options, magnifier, recheck_cache_space=True)
        self.set_input_video_mode(options['video_mode'])
        self._fit_target = None
        playback = self.commit_playback_settings(options, interval_edited=interval_edited)
        options.update(playback.controls.values())
        if not loaded:
            self.options.update(options)
            self.input_feedback = None
            self.settings_notice = self.input_mode_prompt() or 'First select an input'
            return RefreshResult(playback)
        if prepared.images is not None:
            vars(manager).update(vars(prepared.images))
            cfg.image_cache_img = []
            cfg.image_cache_paths = []
            self.serial += 1
            params = self.prepare_layout(options, magnifier)
        if self.apply_source_order(options):
            params = self.prepare_layout(options, magnifier)
        if cfg.video_mode:
            if prepared.metadata:
                self.backend.install_video_index(prepared.index, prepared.metadata)
            self.backend.sync_video_length()
            if not self.manager.img_num:
                self.backend.select_refresh_page(1)
                self.input_feedback = None
                self.settings_notice = 'Video mode: please select a video input'
                return RefreshResult(playback)
        if manager.configure_exif(self.exif, self.exif_mappings):
            self.serial += 1
        changed_layout = self.publish_layout(params)
        self.options.update(options)
        self.settings_notice = None
        self.input_feedback = None
        self.set_canvas_box_selection(options['select_img_box'])
        previous_page = cfg.batch_idx
        batch = self.backend.select_refresh_page(page)
        display_only = bool(changed) and changed <= {'zoom_match_aspect', 'follow_system_scale', 'auto_layout_check'}
        repaint_only = display_only and not ('zoom_match_aspect' in changed and self.boxes)
        source_changed = prepared.replacement is not None or prepared.images is not None or bool(prepared.metadata)
        request_frame = source_changed or not repaint_only or changed_layout or previous_page != batch
        if request_frame:
            self.request_frame_async(batch)
        if options['auto_layout_check']:
            self._fit_serial += 1
            self._fit_target = self._fit_context(batch)
        if request_frame:
            self.render(layout_ready=True, submitted=True)
        return RefreshResult(playback, batch, changed_layout, request_frame)

    def _fit_context(self, batch):
        context = self.video_context if self.cfg.video_mode else self.image_context
        return self.serial, self.cfg.video_mode, batch, context

    def window_fit_ticket(self, presented_batch=None):
        """Return the refresh serial only for its current, presented canvas."""
        if presented_batch is None:
            if self._index_visible is None or self.waiting_for_page:
                return None
            presented_batch = self._index_visible[0]
        if (self._fit_target is not None and not self.closed.is_set() and not self.replacing_input
                and presented_batch == self.cfg.batch_idx
                and self._fit_target == self._fit_context(presented_batch)):
            return self._fit_serial
        return None

    @staticmethod
    def _image_list_signature(filename):
        path = Path(filename)
        stat = path.stat()
        return str(path), stat.st_size, stat.st_mtime_ns

    def refresh_image_list(self):
        """Re-read an edited image file list, retaining the last valid source on failure."""
        manager = self.manager
        if self.cfg.video_mode or getattr(manager, 'type', None) != 3:
            return None
        try:
            signature = self._image_list_signature(manager.input_path)
        except OSError:
            return None
        previous = getattr(manager, '_list_signature', None)
        if previous is not None and previous != signature:
            candidate = copy.copy(manager)
            candidate.init(manager.input_path, type=3)
            if not len(candidate.path_list):
                raise ValueError('No images in file list')
            manager.__dict__.update(candidate.__dict__)
            manager.set_action_count(0)
            self.cfg.batch_idx = 0
        manager._list_signature = signature
        return signature

    def schedule_image(self, page, epoch, boxes):
        manager = self.manager
        key = (epoch, id(self.cfg.image_cache_img), id(manager.name_list),
               id(manager.path_list), repr(boxes), bool(manager.layout_params[32]))
        if key != getattr(self, '_image_snapshot_key', None):
            self._image_snapshot = manager.video_stitch_snapshot()
            self._image_snapshot_key = key
        self.request_image(self._image_snapshot, boxes, key, page)

    def edit_image(self, action, slot, *, title=None, source_path=None):
        manager = self.manager
        if manager is None or (source_path is None and
                (slot is None or not 0 <= slot < len(manager.flist))):
            raise ValueError('Select a source image first')
        path = str(source_path if source_path is not None else manager.flist[slot])
        if action == 'inject':
            if not title or not title.strip() or not manager.update_image_exif_37510(path, title.strip()):
                raise ValueError('Cannot write title metadata to this image')
        elif action == 'rotate':
            manager.rotate(slot)
        elif action == 'flip':
            manager.flip(slot)
        else:
            raise ValueError('Unknown image edit')
        self.serial += 1
        return path

    @property
    def canvas_has_geometry(self):
        return len(getattr(self.manager, 'xy_grid', ())) > 0

    def canvas_grid_order(self):
        return display_grid_order(self.manager)

    def canvas_origins(self):
        return [(int(x), int(y)) for x, y in getattr(self.manager, 'xy_grid', ())]

    def canvas_origin_at(self, x, y):
        return self.manager.xy_grid[self.backend.grid_at(x, y)]

    def canvas_image_target(self, grid=None):
        """Capture the selected source on the current canvas for a later action."""
        slot = source_slot(self.manager, self.status_grid if grid is None else grid)
        if slot is None:
            raise ValueError('Select a source image first')
        return self.revision, slot

    def commit_canvas_image_edit(self, action, slot, *, revision, title=None):
        """Commit an edit to a source captured on the current page."""
        try:
            if self.replacing_input or self.waiting_for_page or revision != self.revision:
                raise ValueError('The page changed. Select the image again.')
            if self.playing:
                self.toggle_playback()
            if self.manager is None or slot is None or not 0 <= slot < len(self.manager.flist):
                raise ValueError('Select a source image first')
            path = str(self.manager.flist[slot])
            pipeline = self.video_pipeline
            if self.cfg.video_mode and pipeline is not None:
                future = pipeline.request_original(path, self.raw_files.get(Path(path)))
                if future is not None:
                    if self.asynchronous or self.frame_output == 'pixels':
                        completion = self._canvas_edit_completion = Future()
                        def finish(done):
                            with self.lock:
                                try:
                                    if (self.closed.is_set() or self.video_pipeline is not pipeline
                                            or revision != self.revision or self.waiting_for_page or self.replacing_input):
                                        raise ValueError('The page changed. Select the image again.')
                                    done.result()
                                    self._finish_canvas_edit(action, slot, title)
                                except Exception as error:
                                    self._show_action_notice(str(error))
                                    completion.set_exception(error)
                                else:
                                    completion.set_result(path)
                        future.add_done_callback(lambda done: self._dispatch(finish, done))
                        return path
                    future.result()
            return self._finish_canvas_edit(action, slot, title)
        except (OSError, TypeError, ValueError) as error:
            self._show_action_notice(str(error))
            raise

    def _finish_canvas_edit(self, action, slot, title):
        path = self.edit_image(action, slot, title=title)
        self.redraw_after_edit()
        if action == 'inject':
            self._show_action_notice('Title', title=title.strip(), path=Path(path).name)
        return path

    def request_image(self, template, boxes, context, page):
        self.backend.request_image(self.image_pipeline, template, boxes, context, page)

    def _batch_root(self, video, number):
        if self.directory is None:
            return self.root
        media = 'video' if video else 'image'
        return self.root / f'{media}-{number:03d}'

    def _new_video_pipeline(self, config, manager, **kwargs):
        from .video_manager import VideoManager
        notify = self._dispatch_video_event if self.frame_output == 'pixels' else None
        return VideoManager(self, config, manager, capture=self._capture_video, notify=notify, **kwargs)

    def bind_pixel_presenter(self, paint, state_changed, interval_changed=None):
        """Bind presentation and timer callbacks for an in-process client."""
        self._paint_pixels = paint
        self._pixel_state_changed = state_changed
        self._pixel_interval_changed = interval_changed

    def _dispatch_video_event(self, pipeline, event, *args):
        if self.video_pipeline is not pipeline or self.closed.is_set():
            return
        if event == 'video_allocation_changed':
            self.video_allocation_changed()
        elif event == 'playback_interval_changed':
            # The presenter marshals control updates when notified by a worker.
            self._present_video_event(pipeline, event, *args)
        else:
            if event == 'video_page_published':
                # A slow UI must not pin every superseded raster in its event
                # queue. The receiver acquires the current page by identity.
                page, = args
                args = page.batch, page.token
            self._dispatch(self._present_video_event, pipeline, event, *args)

    def _present_video_event(self, pipeline, event, *args):
        if self.closed.is_set() or self.replacing_input or self.video_pipeline is not pipeline:
            return
        if event == 'video_page_published':
            if self.pixel_video_page_ready(*args):
                self.request_current_pixels(submitted=True)
        elif event == 'video_status_changed':
            if self.video_mode and self.waiting_for_page:
                self.request_current_pixels(submitted=True)
        elif event == 'video_cache_error':
            if self.video_mode and self.waiting_for_page and pipeline.cache_error_for(self.cfg.batch_idx):
                self.request_current_pixels(submitted=True)
            elif self.video_mode and self._pixel_state_changed is not None:
                self._pixel_state_changed()
        elif event == 'video_layout_required':
            if self.video_mode:
                self.rebuild_current_page()
                self.request_current_pixels(submitted=True)
        elif event == 'video_buffer_changed':
            self.refresh_video_interval(*args)
        elif event == 'playback_interval_changed':
            if self._pixel_interval_changed is not None:
                self._pixel_interval_changed(*args)

    def _capture_video(self, pipeline):
        if len(self.manager.layout_params) < 42:
            return False
        self.backend.capture_video(pipeline, self.boxes)
        return True

    def apply_parameters(self, snapshot):
        params = self.backend.apply_parameters(snapshot, self.root, self.video_pipeline)
        self.options.update({key: list(value) if isinstance(value, tuple) else value
                             for key, value in snapshot.options.items()})
        return params

    def install_algorithm_recipe(self, params):
        """Snapshot user code once per edit and share its lifetime across render workers."""
        manager = self.manager
        registry = capture_algorithms(get_available_algorithms())
        recipe = (registry, params[32], params[37], params[38], params[39])
        if getattr(self, '_recipe_manager', None) is manager and recipe == self._algorithm_recipe:
            return
        manager._custom_algorithm_registry = registry
        manager._custom_algorithm_session = AlgorithmSession(registry)
        self._algorithm_recipe = recipe
        self._recipe_manager = manager
        if self.video_pipeline is not None:
            monitor = self.video_pipeline.perf_monitor
            with monitor._lock:
                monitor.stitch_history.clear()
                monitor.stitch_by_plan.clear()
            self.video_pipeline._playback_pacer.reset()
            self.video_pipeline._pacing_model_period = None

    def commit_layout(self, params, *, refresh_recipe=True):
        """Publish pagination, source identity and algorithm metadata for either frontend."""
        if refresh_recipe:
            self.install_algorithm_recipe(params)
            manager, cfg = self.manager, self.cfg
            manager._algorithm_cache_root = str(self.processing.visible.root)
            manager._cache_original_paths = tuple(cfg.real_video_path) if cfg.video_mode else ()
            manager._cache_input_mode = loaded_input_mode(manager, cfg)
        if self.cfg.video_mode:
            self.cfg.parallel_to_sequential = self.manager.parallel_to_sequential
        self.backend.install_layout(params)

    def render_context(self, params, source, boxes):
        manager = self.manager
        return (source, repr(params), repr(boxes), tuple(manager.gap_color),
                manager.img_alpha, manager.img_stitch_mode, self.cfg.cache_save_format,
                self.cfg.save_quality, getattr(self.cfg, 'cache_png_compression_level', 1),
                hash(manager._custom_algorithm_registry))

    @property
    def layout_ready(self):
        return len(getattr(self.manager, 'layout_params', ())) >= 42

    def resolved_grid_setting(self, value, *, preview=None):
        if value.replace(' ', '') != '-1,-1':
            return None
        if preview is None:
            if not self.layout_ready:
                return None
            preview = self.manager.layout_params
        return ','.join(map(str, preview[0]))

    def configure_video_page_size(self, values, magnifier):
        if not self.video_mode:
            return None
        try:
            params = self.prepare_layout(values, magnifier)
        except (TypeError, ValueError):
            return None
        return self.backend.install_page_size(params)

    def requested_page(self):
        """Page requested for presentation, including while the previous page is still visible."""
        total = self.manager.max_action_num
        return max(0, min(int(self.cfg.batch_idx), total - 1))

    def invalidate_render_cache(self, *, video=None):
        if self.has_source and self.playing and (video is None or video == self.video_mode):
            self.waiting_for_page = True
        if video is not True:
            self.cfg.image_cache_img = []
            self.cfg.image_cache_paths = []
            self.image_pipeline.invalidate()
        if video is not False and self.video_pipeline is not None:
            self.video_pipeline._invalidate_stitch_cache()
            self.video_pipeline._last_batch = None
            cache = self.cfg.cache_img
            if isinstance(cache, list):
                cache[:] = [None] * len(cache)

    def update_render_context(self, context, *, video):
        """Invalidate one media pipeline only when the applied render inputs change."""
        if (self.video_context if video else self.image_context) == context:
            return False
        self.invalidate_render_cache(video=video)
        if video:
            self.video_context = context
        else:
            self.image_context = context
        return True

    def apply_source_order(self, options):
        manager = self.manager
        order = bool(options['parallel_to_sequential'] and loaded_input_mode(manager, self.cfg)
                     in ('Parallel auto', 'Parallel manual'))
        if order == manager.parallel_to_sequential:
            self.cfg.parallel_to_sequential = order
            return False
        self.backend.apply_source_order(order)
        return True

    def apply_view_settings(self, options, magnifier, *, keep_algorithms=False, update_order=False):
        """Update an existing view after opening input or editing its geometry."""
        if update_order:
            self.apply_source_order(options)
        self.refresh_image_list()
        params = self.prepare_layout(options, magnifier, keep_algorithms=keep_algorithms)
        changed = self.publish_layout(params)
        self.options.update(options)
        return params, changed

    def prepare_layout(self, options, magnifier, *, keep_algorithms=False, recheck_cache_space=False):
        snapshot = ViewerParameters.capture(options, self.boxes, self.box_colours, self.fonts, magnifier)
        params = self.backend.apply_parameters(snapshot, self.root, self.video_pipeline,
                                               recheck_cache_space=recheck_cache_space)
        if keep_algorithms and len(self.manager.layout_params) > 40:
            for index in (32, 36, 37, 38, 39, 40):
                params[index] = self.manager.layout_params[index]
        return params

    def current_render_context(self):
        m = self.manager
        source = (self.serial, tuple(self.cfg.real_video_path), self.cfg.skip_frames) if self.cfg.video_mode else (
            self.serial, m.type, repr(m.input_path), getattr(m, '_list_signature', None))
        return self.render_context(m.layout_params, source, self.boxes)

    def publish_layout(self, params, *, refresh_recipe=True):
        self.commit_layout(params, refresh_recipe=refresh_recipe)
        self.box_colours = [tuple(colour) for colour in params[9]]
        self.manager.draw_points = self.boxes
        return self.update_render_context(self.current_render_context(), video=self.cfg.video_mode)

    def setup_layout(self, *, refresh_recipe=False):
        params = self.prepare_layout(self.options, bool(self.boxes))
        self.apply_budget(self.options['power_mode'])
        self.publish_layout(params, refresh_recipe=refresh_recipe)

    def apply_budget(self, mode):
        """Apply the same CPU, memory and stage policy regardless of the client."""
        if self.replacing_input:
            return False
        key = mode, bool(self.cfg.video_mode)
        previous_key = getattr(self, 'budget_key', None)
        changed = key != previous_key
        if changed:
            if not hasattr(self, '_resource_memory_reference'):
                self._resource_memory_reference = available_memory_bytes()
            self.budget = resource_budget(*key, available=self._resource_memory_reference)
            self.budget_key = key
        policy = self.budget
        self.cfg.power_mode = policy.mode
        self.cfg.thread = policy.workers
        self.cfg.memory_budget = policy.memory
        if (not changed and self.video_pipeline is not None and
                getattr(self.video_pipeline, '_deferred_enabled', False) != self.cfg.video_defer_original_frames):
            self.video_pipeline._configure_video_memory()
        if not changed:
            return False
        pipeline = self.video_pipeline
        self.resource_monitor.reset()
        if pipeline is None:
            self.processing.configure(policy.workers, policy.memory)
            self._budget_reclaim(previous_key, mode)
            return True
        processing=getattr(self.image_pipeline,'processing',None)
        if processing is not None:
            lanes=max(1,policy.workers-pipeline._extract_threads) if self.cfg.video_mode else policy.workers
            group=getattr(pipeline,'_pipeline_workers',None)
            snapshot=getattr(pipeline,'_render_snapshot',None)
            managed=bool(self.cfg.video_mode and group is not None and snapshot is not None
                and getattr(snapshot[0],'_custom_algorithm_registry',None) is not None)
            processing.configure(policy.workers if managed else lanes,policy.memory,
                capacity=group.downstream_capacity if managed else None,
                reservation=group.reserve_downstream if managed else None)
        pipeline._configure_video_memory()
        group=getattr(pipeline,'_pipeline_workers',None)
        if group is not None:group.reset_activity()
        pipeline._playback_pacer.reset()
        pipeline._pacing_model_period = None
        if self.cfg.video_mode:
            with pipeline._cache_guard:
                pipeline._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
                pipeline._optimizer_seen = {}
                pipeline._pending_thread_plan = None
                pipeline._cooldown_deadline = 0.0
            pipeline.update_thread_count()
        self._budget_reclaim(previous_key, mode)
        return True

    @property
    def applied_power_mode(self):
        return self.options['power_mode']

    def change_power_mode(self, mode):
        self._require_stable_input()
        if type(mode) is not int or mode not in range(1, 5):
            raise ValueError('Invalid power mode')
        changed = self.apply_budget(mode)
        self.options['power_mode'] = mode
        if changed and self.has_source:
            self.render(layout_ready=True)
        self._notify_performance_update()
        self.settings_changed('power_mode')
        return changed

    def _budget_reclaim(self, previous_key, mode):
        if previous_key is not None and mode < previous_key[0]:
            self._request_memory_reclaim()
        else:
            self.memory_reclaimer.cancel()

    def _check_idle_memory_pressure(self):
        vm, pipeline = self.video_pipeline, self.image_pipeline
        limit = self.cfg.memory_budget
        stats = self.resource_monitor.read_snapshot()
        rss = stats.get('memory_now')

        def idle():
            if (self.cfg.is_playing or self.closed.is_set()
                    or self.saving):
                return False
            if vm is not None:
                if vm.cache_update_pending():
                    return False
                with vm._cache_guard:
                    if vm._pending_extract or vm._window_stitches or getattr(vm, '_display_delivery_pending', False):
                        return False
                group = getattr(vm, '_pipeline_workers', None)
                if group is not None:
                    with group.lock:
                        if any(group.handles) or group.downstream_active or group.coordinators:
                            return False
            with pipeline.lock:
                return not (pipeline.running or pipeline.display_key is not None or pipeline._pump_queued)

        def retire():
            # A decoder lease and the displayed bitmap have their own owners.
            # Only drop idle sessions and optional in-memory pixel references.
            group = getattr(vm, '_pipeline_workers', None)
            if group is not None:
                group.trim_idle()
            if vm is not None:
                vm._decoder_bank.release_idle()
                vm._pixel_cache.clear()
                vm.retire_deferred_frames()

        self.memory_reclaimer.observe_idle_pressure(
            bool(limit and rss is not None and rss > limit), idle, retire, monotonic())

    def _request_memory_reclaim(self):
        """Wait for old work off-GUI, join retired pools, then return free RAM."""
        vm, pipeline = self.video_pipeline, self.image_pipeline
        old_work = []
        if vm is not None:
            with vm._cache_guard:
                old_work = list(set(vm._pending_extract.values()) | set(vm._window_stitches.values()))
        with pipeline.lock:
            old_work.extend(pipeline.running.values())
        owner_ref = weakref.ref(self)
        def ready():
            owner = owner_ref()
            if owner is None or owner.closed.is_set() or owner.video_pipeline is not vm:
                return True
            if any(not future.done() for future in old_work):
                return False
            if (vm is not None and owner.cfg.video_mode
                    and vm._extract_threads + vm._stitch_threads > owner.cfg.thread):
                # A concurrent layout invalidation can cancel a queued resize.
                # Reissue the smaller budget without requiring another GUI edit.
                vm.update_thread_count()
                return False
            if vm is not None:
                with vm._cache_guard:
                    if vm._pending_thread_plan is not None:
                        return False
            with pipeline.lock:
                if (not owner.cfg.video_mode and pipeline.window is not None
                        and (pipeline.budget != owner.cfg.thread
                             or pipeline.memory != owner.cfg.memory_budget
                             or pipeline.workers != pipeline.desired_workers)):
                    return False
            return True
        def retire():
            old_work.clear()
            pools = []
            if vm is not None:
                vm._pipeline_workers.trim_idle()
                vm._decoder_bank.trim()
                with vm._cache_guard:
                    pools = getattr(vm, '_retired_pools', [])
                    vm._retired_pools = []
            with pipeline.lock:
                pools += pipeline.retired_pools
                pipeline.retired_pools = []
            for pool in pools:
                pool.shutdown(wait=True)
            pools.clear()
        def allow_trim():
            owner = owner_ref()
            if owner is None or owner.closed.is_set() or owner.video_pipeline is not vm or owner.cfg.is_playing:
                return False
            video_busy = False
            if vm is not None:
                with vm._cache_guard:
                    video_busy = bool(vm._pending_extract or vm._window_stitches
                                      or getattr(vm, '_display_delivery_pending', False))
            with pipeline.lock:
                return not video_busy and not pipeline.running and pipeline.display_key is None
        self.memory_reclaimer.request(ready, retire, allow_trim)

    def request_frame_async(self, batch):
        """Submit the requested page to the bounded producers and return immediately."""
        if not self.waiting_for_page or batch != self._requested_playback_batch:
            self._playback_started_at = presentation_clock()
        pending = self._pending_index_selection
        if pending is not None and (batch, self.index_context()) != pending[:2]:
            self._pending_index_selection = None
        if self._fit_target is not None and self._fit_target[2] != batch:
            self._fit_target = None
        self._requested_playback_batch = batch
        if self.input_feedback is not None and self.input_feedback[0] == 'Cancelled':
            self.input_feedback = None
        self._display_error = None
        self.waiting_for_page = True
        self.cfg.batch_idx = batch
        if self.cfg.video_mode:
            self.cfg.video_last_message = ''
            self.request_video_page(batch)
        else:
            self.schedule_image(batch, self.image_context, self.boxes)

    def ready_frame(self, batch):
        """Read one generation's available pixels or committed file and geometry."""
        if self.cfg.video_mode:
            pipeline = self.video_pipeline
            page = pipeline.published_page(batch) if pipeline is not None else None
            if page is not None and (self.memory_frames or page.path is not None):
                return page
            return None
        pipeline = self.image_pipeline
        with pipeline.lock:
            entry = pipeline.cache.get(batch)
            if entry is not None:
                return PublishedPage(batch, pipeline.generation, str(entry[0]), entry[1])
        return None

    @staticmethod
    def _publish_frame_file(path, target):
        try:
            os.link(path, target)
        except OSError:
            # A previous attempt can leave a hard link at this revision. Never
            # open that inode for writing, even when copying across volumes.
            with NamedTemporaryFile(dir=target.parent, delete=False) as staging:
                temporary = Path(staging.name)
            try:
                shutil.copyfile(path, temporary)
                os.replace(temporary, target)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise

    def video_page_published(self, page):
        if self.memory_frames or page.path is not None:
            self.video_notice.set()

    def _image_ready(self, batch, generation, error):
        self.image_notice.set()
        if (self._paint_pixels is not None and not self._display_error
                and self._is_current_image_page(batch, generation)):
            if error:
                self._fail_pixel_page(error)
            else:
                self._request_image_pixels(batch)

    def request_current_pixels(self, *, submitted=False):
        """Prepare the selected page and return whether video publication is still pending."""
        if self.closed.is_set() or self.replacing_input or (submitted and self._display_error):
            return False
        self._display_error = None
        batch = self.requested_page()
        if self.video_mode:
            page = self.ready_frame(batch)
            if page is None and not submitted and (
                not self.waiting_for_page or self._requested_playback_batch != batch
            ):
                self.request_frame_async(batch)
                page = self.ready_frame(batch)
            if page is None:
                error = self._page_render_error(batch)
                if error:
                    self._fail_pixel_page(error)
                return self.waiting_for_page
            self.cfg.video_last_message = ''
            if self._request_video_pixels(page):
                self._finish_page_wait()
            else:
                self.waiting_for_page = True
            return False
        if not submitted:
            self.request_frame_async(batch)
        if self._request_image_pixels(batch) and self.current_page_displayed():
            self._finish_page_wait()
        return False

    def pixel_video_page_ready(self, batch, token):
        pipeline = self.video_pipeline
        return (not self.closed.is_set() and not self.replacing_input and self.video_mode
                and not self._display_error and pipeline is not None
                and pipeline.is_display_current((batch, token)))

    def _page_render_error(self, batch):
        if self.video_mode:
            if not self.waiting_for_page:
                return None
            error_for = getattr(self.video_pipeline, 'cache_error_for', None)
            return self.cfg.video_last_message or (error_for(batch) if error_for is not None else None)
        with self.image_pipeline.lock:
            return self.image_pipeline.last_error if batch in self.image_pipeline.failed else None

    def render(self, *, layout_ready=False, submitted=False):
        """Request a page. Interactive clients collect completion in their event loop."""
        if not layout_ready:
            self.setup_layout()
        batch = self.requested_page()
        if not submitted:
            self.request_frame_async(batch)
        if self.frame_output == "pixels":
            return  # The pixel consumer receives pipeline completion notifications.
        self._pending_file_page = batch
        self.waiting_for_page = True
        notice = self.video_notice if self.cfg.video_mode else self.image_notice
        while not self.closed.is_set():
            notice.clear()
            page = self.collect_frame()
            if page is not None or self.asynchronous:
                return page
            if not self.closed.is_set():
                if not notice.wait(120) and self.cfg.video_mode and not self.closed.is_set():
                    self._pending_file_page = None
                    error = TimeoutError('Timed out waiting for video page')
                    self.presentation_failed(error)
                    raise error
        raise RuntimeError('Session closed')

    def collect_frame(self):
        """Publish only the latest request. Polling never waits for decoding or stitching."""
        if self.replacing_input or self._pending_file_page is None:
            return None
        batch = self._pending_file_page
        try:
            page = self.ready_frame(batch)
            if page is None:
                error = self._page_render_error(batch)
                if error:
                    raise ValueError(error)
                return None
            try:
                if self.memory_frames and page.encoding is not None:
                    result = self._publish_memory_page(page)
                else:
                    result = self._publish_file_page(page)
            except FileNotFoundError:
                if (self.cfg.video_mode and page.path is not None and not Path(page.path).is_file()
                        and self._retry_lost_video_page(page)):
                    return None
                raise
            self._pending_file_page = None
            self._finish_page_wait()
            if not self.asynchronous:
                # Synchronous file consumers can prefetch without a visible canvas.
                self._acknowledge_video_cache()
            return result
        except Exception as error:
            self._pending_file_page = None
            self.presentation_failed(error)
            raise

    def _publish_memory_page(self, page):
        """Pin one raster for HTTP without encoding or waiting under the session lock."""
        source = page.encoding
        mode = 'RGB' if source.extension == 'jpeg' else source.pixels.mode
        if isinstance(self.frame, Path):
            self.frame.unlink(missing_ok=True)
        self.frame = source
        self._canvas_tiles.set_source(source)
        self._accept_rendered_page(page.batch, page.state, (source.pixels.size, mode), video_token=page.token)
        return replace(page, token=self.revision)

    def _publish_file_page(self, page):
        target = self.root / f'page-{self.revision+1}{Path(page.path).suffix}'
        self._publish_frame_file(page.path, target)
        from PIL import Image
        old = self.frame
        try:
            with Image.open(target) as header:
                size, mode = header.size, header.mode
            if isinstance(old, Path) and old != target:
                old.unlink(missing_ok=True)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        self.frame = target
        # Tiles and pixel reads decode on demand, including ordinary opaque pages.
        self._canvas_tiles.set_source(target)
        self._accept_rendered_page(page.batch, page.state, (size, mode),
                                   video_token=page.token if self.cfg.video_mode else None)
        return PublishedPage(page.batch, self.revision, str(target), page.state)

    @staticmethod
    def normalize_play_interval(value):
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0 or seconds > 2147483.647:
            raise ValueError('Invalid playback interval')
        return max(1, math.ceil(seconds * 1000 - 1e-9)) / 1000

    @classmethod
    def play_interval_setting(cls, value):
        try:
            return cls.normalize_play_interval(value)
        except (ValueError, TypeError, OverflowError):
            return 1.0

    def _is_interval_writeback(self, submitted):
        # Controls submit milliseconds, but the scheduler keeps fractional
        # periods. Compare in editor units without quantizing the clock.
        return submitted == self.normalize_play_interval(self.cfg.interval)

    def image_play_interval(self, manual):
        return max(manual, self.image_pipeline.supply_pacer.supply_period() or 0.)

    def play_interval(self):
        cfg = self.cfg
        if cfg.video_mode:
            return max(.001, cfg.manual_interval or cfg.interval, cfg.interval_recommend or 0.)
        return self.image_play_interval(cfg.interval)

    def playback_controls(self):
        """Snapshot the editable and displayed values without exposing the running config."""
        cfg = self.cfg
        manual = cfg.manual_interval if self.video_mode and cfg.manual_interval is not None else cfg.interval
        interval = self.play_interval()
        shown = interval if self.video_mode or self.playing else manual
        text = str(self.normalize_play_interval(shown))
        return PlaybackControls(str(manual), interval, text, cfg.cache_num, cfg.cache_multiplier, cfg.skip_frames)

    @staticmethod
    def cache_validation_message(key, effective, translate=str):
        labels = {'cache_frames': 'Cache frames', 'cache_multiplier': 'Cache multiplier'}
        template = translate('{label}: enter an integer >= 1; current effective value: {effective}')
        return template.format(label=translate(labels[key]), effective=effective)

    def playback_feedback(self, result, translate=str):
        values = result.controls.values()
        errors = {key: self.cache_validation_message(key, values[key], translate) for key in result.invalid_fields}
        return dict(values=values, interval_text=result.controls.interval_text,
                    invalid_fields=result.invalid_fields, errors=errors)

    def refresh_video_interval(self, token):
        """Handle a buffer notification only for the current video cache window."""
        vm = self.video_pipeline
        if vm is None or self.closed.is_set() or self.replacing_input or not self.cfg.video_mode:
            return
        with vm._cache_guard:
            if vm._window_token != token:
                return
            vm._pacing_notification_pending = False
        vm._refresh_playback_interval()

    def current_page_displayed(self):
        if self._display_error:
            return False
        if self.frame_output == 'file':
            return (self.frame is not None and self.presented_batch == self.requested_page()
                    and not self.waiting_for_page)
        if self.video_mode:
            return (self.video_pipeline is not None
                    and self.video_pipeline.is_display_current(self.displayed_video_key))
        key = self.image_pipeline.displayed_key
        return key is not None and key[:2] == (self.image_pipeline.generation, self.cfg.batch_idx)

    def source_status(self):
        path = Path(self.manager.flist[self.slot])
        if self.cfg.video_mode and path in self.raw_files:
            video,index = self.raw_files[path]
            seconds = index*(self.cfg.skip_frames+1)/max(self.cfg.video_fps_list[video],1)
            return f'{self.cfg.real_video_path[video]} | Frame {index+1} | {seconds:.3f} s'
        return str(path)

    def request_video_page(self, batch):
        """Schedule the bounded video window and return the page if it is already ready."""
        pipeline = self.video_pipeline
        if pipeline is None or not self.cfg.video_path or not self.cfg.real_video_path:
            return None
        self.cfg.batch_idx = int(batch)
        pipeline.update_cache()
        return pipeline.published_page(batch)

    def _is_current_image_page(self, batch, generation):
        pipeline = self.image_pipeline
        return (not self.closed.is_set() and not self.replacing_input and not self.cfg.video_mode
                and not pipeline.closed and generation == pipeline.generation and batch == self.cfg.batch_idx)

    def _request_image_pixels(self, batch):
        def deliver(page, generation, pixels, state, error):
            if not self._is_current_image_page(page, generation):
                return
            if error:
                self._fail_pixel_page(error)
                return
            image, rgba = pixels
            if self._paint_page(page, image, image, rgba):
                self._accept_pixel_page(page, state, image)
                self._pixel_state_changed()
            else:
                with self.image_pipeline.lock:
                    self.image_pipeline.displayed_key = None

        return self.image_pipeline.prepare_display(batch, deliver)

    def _paint_page(self, batch, original, drawable, rgba):
        try:
            self._paint_pixels(batch, original, drawable, rgba)
        except Exception as error:
            self._fail_pixel_page(error)
            return False
        return True

    def _accept_pixel_page(self, batch, state, image, *, video_token=None, display_seconds=None):
        self._accept_rendered_page(batch, state, (image.size, image.mode),
                                   image=image, video_token=video_token)
        self._finish_page_wait()
        self.acknowledge_display(self.revision, display_seconds=display_seconds)

    def _finish_page_wait(self):
        self.waiting_for_page = False
        self._display_error = None

    def _fail_pixel_page(self, error):
        self.presentation_failed(error)
        self._pixel_state_changed()

    def video_wait_retry_delay(self, batch, delay_ms, attempt):
        """Return 0 for a ready page, None for a superseded wait, or a retry delay."""
        if (self.closed.is_set() or self.replacing_input or not self.cfg.video_mode
                or not self.playing or not self.waiting_for_page or batch != self.cfg.batch_idx):
            return None
        if self.ready_frame(batch) is not None or self._page_render_error(batch):
            return 0
        return min(1000, delay_ms * 2) if attempt >= 125 else delay_ms

    def _retry_lost_video_page(self, page):
        """Invalidate only the publication that failed, then rebuild the same page."""
        pipeline = self.video_pipeline
        if (page.path is None or self.closed.is_set() or self.replacing_input or not self.cfg.video_mode
                or pipeline is None or page.batch != self.cfg.batch_idx):
            return False
        with pipeline._cache_guard:
            cache = self.cfg.cache_img
            if (page.token != pipeline._window_token or not 0 <= page.batch < len(cache)
                    or cache[page.batch] != page.path):
                return False
            cache[page.batch] = None
        pipeline.update_cache()
        return True

    def _request_video_pixels(self, page):
        """Prepare a published video canvas off-thread and guard against stale delivery."""
        vm = self.video_pipeline
        batch, path = page.batch, page.path
        # The path can appear during preparation. A file commit is not a new
        # rendering of this page and must not restart or duplicate the paint.
        key = (batch, id(page.state), page.token)
        if key == self.displayed_video_key:
            vm._display_serial += 1
            vm._display_delivery_pending = False
            vm._display_key = None
            if vm._display_future is not None:
                vm._display_future.cancel()
            return True
        if (vm._display_delivery_pending and getattr(vm, '_display_key', None) == key
                and vm._display_future is not None and not vm._display_future.cancelled()):
            return False
        vm._display_serial += 1
        serial = vm._display_serial
        vm._display_key = key
        vm._display_delivery_pending = True
        if vm._display_future is not None:
            vm._display_future.cancel()
        gap_color = tuple(self.manager.gap_color)

        def prepare():
            start = presentation_clock()
            source = page.pixels if page.pixels is not None else path
            pixels = vm.prepare_video_image(source, gap_color, page.state.get('_rendered_canvas_size'))
            return pixels, presentation_clock() - start

        def deliver(completed):
            if vm._display_future is completed:
                vm._display_future = None
            if serial != vm._display_serial:
                return
            vm._display_delivery_pending = False
            if (self.closed.is_set() or self.video_pipeline is not vm or not self.cfg.video_mode
                    or page.token != vm._window_token or self.cfg.batch_idx != batch
                    or completed.cancelled()):
                return
            try:
                pixels, load_cost = completed.result()
            except Exception as error:
                if isinstance(error, FileNotFoundError) and self._retry_lost_video_page(page):
                    return
                self._fail_pixel_page(error)
                return
            start = presentation_clock()
            original, drawable, rgba = pixels
            if self._paint_page(batch, original, drawable, rgba):
                self.displayed_video_key = key
                self._accept_pixel_page(
                    batch, page.state, original, video_token=page.token,
                    display_seconds=load_cost + presentation_clock() - start)
                self._pixel_state_changed()

        future = vm.submit_display_preparation(prepare)
        vm._display_future = future
        if future is None:
            vm._display_delivery_pending = False
            vm._display_key = None
            return False
        future.add_done_callback(lambda done: self._dispatch(deliver, done))
        return False

    def _accept_rendered_page(self, batch, state, canvas_info, *, image=None, video_token=None):
        """Commit the page geometry and selection for either presentation transport."""
        manager = self.manager
        self.revision += 1
        for name, value in state.items():
            setattr(manager, name, value)
        if self.cfg.video_mode:
            self.raw_files = dict(zip(map(Path, state.get('flist', ())), state.get('_status_video_sources', ())))
        if image is None:
            manager.draw_points = self.boxes
            self.cfg.batch_idx = manager.action_count
        else:
            manager.img = image
            manager.set_action_count(batch)
        self.presented_batch = batch
        context = self.video_context if self.video_mode else self.image_context
        snapshot = ExportPresentation(batch, tuple(getattr(manager, 'flist', ())),
                                      copy.deepcopy(getattr(manager, '_flist_groups', None)),
                                      copy.deepcopy(getattr(manager, '_status_source_slots', None)))
        self._recent_export_frames[self.revision] = context, snapshot
        history_limit = 8 if self.frame_output == 'file' else 1
        if len(self._recent_export_frames) > history_limit:
            expired = next(iter(self._recent_export_frames))
            self._recent_export_frames.pop(expired)
            self._recent_index_positions.pop(expired, None)
        self.canvas_info = canvas_info
        self._presented_video_token = video_token
        self._accept_index_page(batch)
        self.status = self.source_status()

    def presentation_failed(self, error):
        self.status = self._display_error = str(error)
        self.waiting_for_page = False
        if self.playing:
            self.toggle_playback()

    def rebuild_current_page(self):
        self._display_error = None
        self.render(layout_ready=True)

    def toggle_play_requested(self):
        """Start or stop playback and request an unpainted current page when needed."""
        if self.replacing_input or not self.has_source:
            return self.playing
        if not self.playing and not self.current_page_displayed() and not self.waiting_for_page:
            self.rebuild_current_page()
        return self.toggle_playback()

    def canvas_source_at(self, x, y, *, inside_image=False):
        """Resolve a visible source and its cell-relative coordinates."""
        if self.canvas_info is not None:
            width, height = self.canvas_info[0]
            if not (0 <= x < width and 0 <= y < height):
                return None
        manager = self.manager
        if x >= 0 and y >= 0 and manager is not None and len(getattr(manager, 'xy_grid', ())):
            grid = self.backend.grid_at(x, y)
            slot = source_slot(manager, grid)
            if slot is not None:
                left, top = manager.xy_grid[grid]
                local_x, local_y = int(x - left), int(y - top)
                if not inside_image or (
                    0 <= local_x < manager.img_resolution_show[0]
                    and 0 <= local_y < manager.img_resolution_show[1]
                ):
                    return grid, int(slot), local_x, local_y
        return None

    @property
    def canvas_box_count(self):
        return len(self.boxes)

    def set_canvas_box_selection(self, enabled, *, reset=False):
        self.canvas_box_selection = bool(enabled)
        if reset:
            self._canvas_selection_revision += 1
            if enabled:
                self.selected_box = -1

    def select_canvas_point(self, x, y, *, select_box=False, hold=False, inside_image=False):
        if self.replacing_input or self.waiting_for_page:
            return None
        source = self.canvas_source_at(x, y, inside_image=inside_image)
        if source is None:
            return None
        grid, self.slot, local_x, local_y = source
        self.set_canvas_box_selection(select_box)
        self.status_grid = grid
        self._remember_index_grid(grid)
        self._canvas_selection_revision += 1
        self.last_position = (self.revision, local_x, local_y)
        self.status = self.source_status()
        if select_box:
            self.selected_box = self.backend.nearest_box(local_x, local_y, len(self.boxes))
        if hold and self.playing:
            self.toggle_playback()
        return grid

    def canvas_interaction_notice(self, revision=None, *, presentation_pending=False):
        if self.waiting_for_page or presentation_pending:
            return 'Wait for the requested page to display'
        if revision is not None and revision != self.revision:
            return 'The page changed. Select the image again.'
        return None

    def can_open_canvas_menu(self):
        return not self.replacing_input

    def press_canvas(self, x, y, *, select_box=False, tool=None, context=False, revision=None,
                     presentation_pending=False):
        """Handle a pointer press against the same published page in either client."""
        if tool not in (None, 'magnifier', 'rotate', 'flip'):
            raise ValueError('Unknown canvas tool')
        if context and not self.can_open_canvas_menu():
            return None
        message = self.canvas_interaction_notice(revision, presentation_pending=presentation_pending)
        if message is not None:
            self._show_action_notice(message)
            if not context:
                raise ValueError(message)
        drawing = not context and tool == 'magnifier' and not select_box
        edit = tool if not context and tool in ('rotate', 'flip') else None
        # Grid hit testing also accepts captions and gutters for navigation.
        # A destructive edit must land on the source image itself.
        grid = None if message else self.select_canvas_point(
            x, y, select_box=select_box, hold=context or drawing or bool(edit), inside_image=bool(edit))
        if grid is not None and edit:
            self.commit_canvas_image_edit(edit, self.slot, revision=self.revision)
        result = dict(revision=self.revision, grid=grid, slot=self.slot if grid is not None else None,
                      selected_box=self.selected_box if grid is not None else -1,
                      boxes=0 if message else len(self.boxes), status=self.status if grid is not None else '',
                      drawing=drawing and grid is not None, edit=edit if grid is not None else None)
        if context:
            if grid is None:
                self._canvas_selection_revision += 1
                self.last_position = None
            result['selection_revision'] = self._canvas_selection_revision
            result['can_create_box'] = grid is not None and tool == 'magnifier'
            result['can_edit_box'] = bool(select_box and result['selected_box'] >= 0)
        return result

    def drag_canvas_box(self, x, y, end_x, end_y, *, colour=None):
        source = self.canvas_source_at(x, y, inside_image=True)
        if source is None:
            return False
        _, _, local_x, local_y = source
        width, height = self.manager.img_resolution_show
        right = max(0, min(width, local_x + end_x - x))
        bottom = max(0, min(height, local_y + end_y - y))
        return self.update_box('drag', (local_x, local_y, right, bottom), colour)

    def commit_canvas_drag(self, x, y, end_x, end_y, *, revision=None, colour=None):
        """Apply an eligible drag to the inspected canvas and schedule the redraw."""
        if (self.replacing_input or self.waiting_for_page
                or (revision is not None and revision != self.revision)):
            return False
        if colour is not None and (not isinstance(colour, (tuple, list)) or len(colour) != 4
                                   or any(type(c) is not int or not 0 <= c <= 255 for c in colour)):
            raise ValueError('Invalid zoom box colour')
        if not self.drag_canvas_box(x, y, end_x, end_y, colour=colour):
            return False
        if self.playing:
            self.toggle_playback()
        self.redraw_after_edit()
        return True

    def redraw_after_edit(self):
        """Regenerate the page using applied settings after an interaction."""
        self.setup_layout()
        return self.render(layout_ready=True)

    def edit_context_box(self, action, revision, colour=None, *, selection_revision=None):
        try:
            return self._edit_context_box(action, revision, colour, selection_revision)
        except ValueError as error:
            self._show_action_notice(str(error))
            raise

    def _edit_context_box(self, action, revision, colour, selection_revision):
        if (revision != self.revision
                or selection_revision is not None and selection_revision != self._canvas_selection_revision
                or action != 'clear' and (self.last_position is None or self.last_position[0] != self.revision)):
            raise ValueError('Right-click the image again')
        if colour is not None and (not isinstance(colour, (tuple, list)) or len(colour) != 4
                                   or any(type(c) is not int or not 0 <= c <= 255 for c in colour)):
            raise ValueError('Invalid zoom box colour')
        if self.replacing_input or self.waiting_for_page:
            raise ValueError('Wait for the requested page to display')
        self.action_notice = None
        if action in ('delete', 'clear'):
            return self.delete_canvas_boxes(selected_only=action == 'delete')
        self.update_box(action, self.last_position[1:], colour)
        self.redraw_after_edit()
        return CanvasBoxEdit(True)

    def update_box(self, action, coordinates, colour=None):
        """Change a magnifier in source-cell coordinates at the applied display scale."""
        manager = self.manager
        scale = list(manager.layout_params[4])
        if action == 'drag':
            x, y, x2, y2 = coordinates
            if abs(x2 - x) <= 5 or abs(y2 - y) <= 5:
                return False
            bounds = self.backend.drag_box(coordinates, scale)
        elif action in ('create', 'move'):
            if action == 'move' and not 0 <= self.selected_box < len(self.boxes):
                raise ValueError('Select a zoom box first')
            bounds = self.backend.place_box(*coordinates, scale, self.boxes)
        else:
            raise ValueError('Unknown zoom box action')
        box = list(bounds) + scale + [bool(manager.title_setting[1] and manager.title_setting[2])]
        if action == 'move':
            self.boxes[self.selected_box] = box
        else:
            if action == 'drag':
                self.boxes.clear()
                self.box_colours.clear()
            self.boxes.append(box)
            self.box_colours.append(tuple(colour or self.options['colourPicker_draw']))
            self.selected_box = len(self.boxes) - 1
        return True

    @staticmethod
    def canvas_move_step(accelerated=False):
        return 5 if accelerated else 1

    @classmethod
    def canvas_viewport_step(cls, accelerated=False):
        # Viewport distances are in logical screen units. Box moves use image pixels.
        return 5 * cls.canvas_move_step(accelerated)

    @staticmethod
    def canvas_vertical_wheel_step(accelerated=False):
        return 100 if accelerated else 40

    def move_canvas_box(self, dx, dy, *, accelerated=False):
        """Move the selected zoom box by one or five image pixels."""
        if dx not in (-1, 0, 1) or dy not in (-1, 0, 1):
            raise ValueError('Invalid canvas move direction')
        step = self.canvas_move_step(accelerated)
        return self.nudge_box(dx * step, dy * step)

    def nudge_box(self, dx, dy):
        if (self.replacing_input or self.waiting_for_page or not self.canvas_has_geometry
                or not 0 <= self.selected_box < len(self.boxes)):
            return False
        box = self.boxes[self.selected_box]
        x = (box[0] + box[2]) // 2 + dx
        y = (box[1] + box[3]) // 2 + dy
        bounds = self.backend.place_box(x, y, box[4:6], (box,))
        if box[:4] == bounds:
            return False
        box[:4] = bounds
        self.redraw_after_edit()
        return True

    def delete_canvas_boxes(self, *, selected_only=False, double_click=False, select_box=False, revision=None):
        """Delete boxes and return any control value reset by the edit."""
        if (self.replacing_input or self.waiting_for_page or (double_click and select_box)
                or (revision is not None and revision != self.revision)):
            return CanvasBoxEdit(False)
        if not self.remove_boxes(selected_only):
            return CanvasBoxEdit(False)
        position = None if self.boxes else self.options['box_position']
        self.redraw_after_edit()
        return CanvasBoxEdit(True, box_position=position)

    def recolour_canvas_box(self, colour, *, select_box):
        if (self.replacing_input or self.waiting_for_page or not select_box
                or not 0 <= self.selected_box < len(self.box_colours)):
            return CanvasBoxEdit(False)
        if (not isinstance(colour, (tuple, list)) or len(colour) != 4
                or any(type(c) is not int or not 0 <= c <= 255 for c in colour)):
            raise ValueError('Invalid zoom box colour')
        self.options['checkBox_auto_draw_color'] = False
        if self._configuration_draft is not None:
            self._configuration_draft.pop('checkBox_auto_draw_color', None)
        self.box_colours[self.selected_box] = tuple(colour)
        self.redraw_after_edit()
        return CanvasBoxEdit(True, manual_colour=True)

    def remove_boxes(self, selected_only):
        if not self.boxes:
            return False
        if selected_only:
            if not 0 <= self.selected_box < len(self.boxes):
                return False
            self.boxes.pop(self.selected_box)
            if self.selected_box < len(self.box_colours):
                self.box_colours.pop(self.selected_box)
        else:
            self.boxes.clear()
            self.box_colours.clear()
        self.selected_box = -1
        if not self.boxes:
            self.options['box_position'] = self.defaults['box_position']
            if self._configuration_draft is not None:
                self._configuration_draft.pop('box_position', None)
        return True

    def video_allocation_changed(self):
        self._notify_performance_update()

    def _notify_performance_update(self):
        with self._performance_changed:
            if self.closed.is_set():
                return
            self._performance_sequence += 1
            self._performance_changed.notify_all()
        if self._metrics_ready is not None:
            self._metrics_ready()

    def wait_for_performance_update(self, previous_sequence, *, timeout):
        """Return a revision for the latest resource sample or allocation change."""
        with self._performance_changed:
            self._performance_changed.wait_for(
                lambda: self.closed.is_set() or self._performance_sequence != previous_sequence,
                timeout=timeout,
            )
            return self._performance_sequence

    def performance_tooltip(self, translate):
        with self._export_lock:
            save_workers = self.export_control.active_count() if self.saving else 0
        text = self.backend.resource_tip(self.cfg, self.video_pipeline, self.image_pipeline,
                                         translate, save_workers, self.resource_monitor.read_snapshot(),
                                         self.playing)
        if self.cfg.video_mode and self.cfg.video_defer_original_frames and self.video_pipeline:
            status = self.video_pipeline.deferred_status(self.presented_batch)
            if status:
                count, total, reasons = status
                text += '\n' + translate('Deferred originals: {count}/{total}').format(count=count, total=total)
                if reasons:
                    text += ' · ' + ', '.join(translate(reason) for reason in sorted(reasons))
        return text

    def page_status(self, batch, box, translate):
        grid = self.status_grid
        if not 0 <= grid < len(getattr(self.manager, 'xy_grids_id_list', ())):
            grid = 0
        fields, tips = selection_fields(self.manager, self.cfg, grid, batch, box, len(self.boxes), translate)
        prompt = self.input_mode_prompt()
        if prompt:
            input_mode = translate(input_mode_label(INPUT_NAMES[self.options['choice_input_mode']]))
            fields = fields[0], f"{input_mode} | {translate(prompt)}"
            tips = tips[0], f"{fields[1]}\n{tips[1]}"
        mode = translate('Video' if self.cfg.video_mode else 'Image')
        playback = translate('Playing' if self.playing else 'Paused')
        return f'{mode} | {playback}', fields, tips

    def status_fields(self, translate, *, box_enabled=None, mode=None):
        """Return four texts and their tooltips for the current presentation."""
        loaded = self.has_source
        feedback = self.input_feedback
        if self._pending_refresh is not None:
            mode = getattr(self.cfg, 'status_input_mode', None)
            video = self.cfg.video_mode
            feedback = ('Loading', 'Loading videos' if video else 'Loading images',
                        mode if mode is not None else self.options['choice_input_mode'], video, '')
        batch = self.presented_batch
        if loaded and batch is not None:
            enabled = self.canvas_box_selection if box_enabled is None else box_enabled
            if enabled is None:
                enabled = self.options['select_img_box']
            first, (position, source), (position_tip, source_tip) = self.page_status(
                batch, self.selected_box if enabled else -1, translate)
        else:
            first, source = self.input_status(translate, mode=mode)
            position = position_tip = translate('No source loaded')
            source_tip = source
        if loaded and batch is None:
            page, total = self.navigation_state()
            position = position_tip = f"{translate('Page')} {page}/{total}"
        if feedback:
            first, source = self.input_status(translate, feedback=feedback)
            source_tip = source
        elif loaded and (self._display_error or self.waiting_for_page):
            state = 'Display error' if self._display_error else 'Waiting'
            first = f"{translate('Video' if self.video_mode else 'Image')} | {translate(state)}"
            source = source_tip = translate(self._display_error or state)
        if not feedback and not self._display_error:
            write_error = getattr(self.video_pipeline, 'cache_write_error', None) if self.video_mode else None
            if write_error:
                # A failed background write must remain visible without
                # presenting a successfully rendered frame as a display error.
                source = source_tip = str(write_error)
            elif self.action_notice:
                label, arguments = self.action_notice
                if label == 'Title':
                    notice = f"{translate(label)}: {arguments['title']} | {arguments['path']}"
                elif label == 'Invalid parameter: ':
                    errors = self.playback_feedback(arguments['playback'], translate)['errors']
                    notice = translate(label) + '; '.join(errors.values())
                else:
                    notice = translate(label)
                    if arguments:
                        notice = notice.format(**arguments)
                source = source_tip = notice
            elif self._configuration_draft and any(
                self._configuration_draft.get(name, self.options.get(name)) != self.options.get(name)
                for name in self._display_settings_for_cache(self._configuration_draft)
            ):
                source = source_tip = translate(PENDING_DISPLAY_SETTINGS)
            elif self.settings_notice and not self.waiting_for_page:
                source = source_tip = translate(self.settings_notice)
        output = self.export_feedback(translate)['text']
        return [(first, self.image_status_tooltip(first, translate)), (position, position_tip),
                (source, source_tip), (output, output)]

    @property
    def visible_revision(self):
        return self.revision if self.frame else 0

    def presentation_snapshot(self, translate):
        """Read navigation, status, timing and canvas metadata together."""
        page, total = self.navigation_state()
        controls = self.playback_controls()
        return dict(page=page, total=total, mode='Video' if self.video_mode else 'Image',
                    playing=self.playing, waiting=self.waiting_for_page,
                    awaiting_presentation=self.awaiting_presentation(),
                    revision=self.visible_revision, input_revision=self.input_revision,
                    status=self.status, canvas=self.canvas_tile_geometry(),
                    save=self.save_status, status_fields=self.status_fields(translate),
                    follow_system_scale=self.options['follow_system_scale'],
                    manual_interval=controls.manual_interval, interval=controls.interval,
                    interval_text=controls.interval_text, wait=self.playback_delay() or 0.,
                    slot=self.slot, boxes=self.canvas_box_count, selected_box=self.selected_box,
                    usage=self.resource_monitor.read_snapshot(), fit=self.options['auto_layout_check'],
                    fit_ticket=self.window_fit_ticket())

    def poll_presentation(self, presented, translate, *, display_seconds=None):
        self.poll_playback(presented, display_seconds=display_seconds)
        return self.read_presentation(presented, translate)

    def read_presentation(self, presented, translate):
        """Describe the current frame without ticking or acknowledging playback again."""
        state = self.presentation_snapshot(translate)
        if state['revision'] and str(state['revision']) != presented:
            state['grid_origins'] = self.canvas_origins()
        return state

    def published_canvas_file(self, revision):
        source = self.published_canvas_source(revision)
        return source if isinstance(source, Path) else None

    def published_canvas_source(self, revision):
        """Pin the exact memory revision or return a path to its committed file."""
        return self.frame if not self.closed.is_set() and str(self.revision) == revision else None

    def canvas_tile_geometry(self):
        if self.frame is None or self.canvas_info is None:
            return None
        width, height = self.canvas_info[0]
        if not tiled_display((width, height)):
            return None
        return dict(width=width, height=height, step=DISPLAY_TILE_SIZE)

    @contextmanager
    def _pin_tile_source(self, path):
        if isinstance(path, PageEncoding):
            # JPEG pixel reads and tiles must see the same encoded colours and
            # matte as the full HTTP response, even before the file exists.
            with BytesIO(path.get_bytes()) as stream:
                yield stream
            return
        # Keep publication free to unlink old pages while a decoder still reads.
        with TemporaryDirectory(prefix='.preview-', dir=self.root) as directory:
            pinned = Path(directory) / path.name
            with self.lock:
                if self.closed.is_set() or self.frame != path:
                    raise FileNotFoundError(path)
                self._publish_frame_file(path, pinned)
            yield pinned

    def published_canvas_tile(self, revision, x, y):
        with self.lock:
            path, canvas = self.published_canvas_source(revision), self.canvas_tile_geometry()
            if self.closed.is_set() or path is None or canvas is None:
                raise FileNotFoundError('Canvas is no longer displayed')
            step = canvas['step']
            if x % step or y % step or not (0 <= x < canvas['width'] and 0 <= y < canvas['height']):
                raise ValueError('Invalid display tile')
        if self._direct_canvas_pixels(path):
            with display_tile(path.pixels, x, y) as crop, BytesIO() as output:
                crop.save(output, format='PNG', compress_level=1)
                return output.getvalue()
        return self._canvas_tiles.read(path, x, y, self._pin_tile_source)

    @staticmethod
    def _direct_canvas_pixels(source):
        return (isinstance(source, PageEncoding) and source.extension == 'png'
                and source.pixels.mode in ('RGB', 'RGBA') and 'transparency' not in source.pixels.info)

    def published_canvas_pixel(self, revision, x, y):
        with self.lock:
            path = self.published_canvas_source(revision)
            if self.closed.is_set() or path is None or self.canvas_info is None:
                raise FileNotFoundError('Canvas is no longer displayed')
            width, height = self.canvas_info[0]
            if not (0 <= x < width and 0 <= y < height):
                raise ValueError('Invalid display pixel')
        if self._direct_canvas_pixels(path):
            value = path.pixels.getpixel((x, y))
            return (*value, 255) if len(value) == 3 else value
        return self._canvas_tiles.pixel(path, x, y, self._pin_tile_source)

    def image_status_tooltip(self, text, translate):
        memory = image_memory_tooltip(self.manager, self.canvas_info, self.status_grid, translate)
        return (text + '\n' + memory).rstrip()

    @staticmethod
    def output_directory_status(directory):
        return 'Output: ' + (str(directory).strip() or 'not set')

    @property
    def has_source(self):
        return getattr(self.manager, 'type', None) is not None and bool(getattr(self.manager, 'img_num', 0))

    def navigation_state(self):
        """Expose the requested one-based page and the current page count."""
        if not self.has_source:
            return 1, 0
        return self.requested_page() + 1, self.manager.max_action_num

    def playback_delay(self, now=None):
        """Time until the next page request, or None while paused or waiting."""
        if not self.playing or self.waiting_for_page or self.replacing_input:
            return None
        now = presentation_clock() if now is None else now
        if self._playback_started_at is None:
            self._playback_started_at = now
        elapsed = max(0., now - self._playback_started_at)
        return max(0., self.play_interval() - elapsed)

    def acknowledge_display(self, revision, *, display_seconds=None):
        """Record a completed presentation once, regardless of the display transport."""
        if (self.closed.is_set() or self.replacing_input or self.waiting_for_page
                or self.presented_batch is None or str(revision) != str(self.revision)
                or self._acknowledged_revision == self.revision):
            return
        self._acknowledged_revision = self.revision
        if self.video_pipeline is not None and self._presented_video_token is not None:
            self.video_pipeline.acknowledge_page(
                self._presented_video_token, self.canvas_info[0],
                batch=self.presented_batch if self.playing else None,
                direction=self.direction, display_seconds=display_seconds)
        if self.playing:
            self._record_presented_frame()

    def _record_presented_frame(self):
        self.resource_monitor.frame_presented(self.presented_batch, self.direction)

    def _acknowledge_video_cache(self):
        if self.video_pipeline is not None and self._presented_video_token is not None:
            self.video_pipeline.acknowledge_page(self._presented_video_token, self.canvas_info[0])

    def awaiting_presentation(self):
        return ((self.asynchronous or self.frame_output == 'pixels') and self.presented_batch is not None
                and self._acknowledged_revision != self.revision)

    def tick(self, now=None):
        """Advance one page when its interval has elapsed and the current page was presented."""
        if not self.playing or self.waiting_for_page or self.replacing_input:
            return False
        if self.awaiting_presentation():
            return False
        if self.cfg.video_mode and self.video_pipeline is not None:
            self.video_pipeline._refresh_playback_interval(reschedule=False, polling=True)
        delay = self.playback_delay(now)
        if delay is None or delay > 1e-6:
            return False
        try:
            return self.advance(self.direction, timer=True)
        except Exception as error:
            self.presentation_failed(error)
            return False

    def poll_playback(self, revision, *, display_seconds=None):
        try:
            self.collect_frame()
        except (OSError, RuntimeError, ValueError):
            return  # collect_frame records the rendering failure.
        self.acknowledge_display(revision, display_seconds=display_seconds)
        self.tick()

    def seek(self, page, total=None):
        if self.replacing_input or not self.has_source:
            return self.navigation_state()[0]
        if total is None:
            manager, cfg = self.manager, self.cfg
            count = max(1, int(manager.count_per_action))
            total = (page_count(cfg.video_num_list, count, cfg.parallel_to_sequential)
                     if cfg.video_mode else (int(manager.img_num) + count - 1) // count)
            manager.max_action_num = total = max(1, total)
        page = self.backend.seek(page, total)
        self.resource_monitor.reset_playback()
        self._navigation_revision += 1
        self.action_notice = None
        return page

    def toggle_playback(self):
        self.playing = not self.playing
        self.resource_monitor.reset_playback()
        self._playback_started_at = presentation_clock() if self.playing else None
        if self.cfg.video_mode and self.video_pipeline is not None:
            self.video_pipeline.playback_changed(self.playing)
        return self.playing

    def advance(self, direction, *, timer=False):
        if self.replacing_input:
            return False
        advanced = self.backend.advance(direction, timer=timer)
        if advanced and not timer:
            self._navigation_revision += 1
            self.action_notice = None
        return advanced

    def settings_changed(self, *fields):
        """Keep the editor copy current when a live setting changes."""
        if self._configuration_draft is not None:
            self._configuration_draft.update({name: self.options[name] for name in fields})

    def index_context(self):
        """Version the source and layout used to interpret a row number."""
        manager, cfg = self.manager, self.cfg
        layout = getattr(manager, 'layout_params', ())
        signature = (self.serial, cfg.video_mode, getattr(manager, 'type', None),
                     id(getattr(manager, 'path_list', None)), id(getattr(manager, 'name_list', None)),
                     getattr(manager, 'count_per_action', 1),
                     tuple(repr(layout[i]) for i in (0, 1, 24, 25, 32, 36, 37, 38, 39, 40)
                           if i < len(layout)), cfg.parallel_to_sequential, cfg.parallel_sequential)
        if signature != self._index_signature:
            self._index_signature = signature
            self._index_version += 1
        return self._index_version

    def _remember_index_grid(self, grid):
        if self._index_visible is not None:
            self._index_selection = (*self._index_visible, grid)
            order = display_grid_order(self.manager)
            if grid in order:
                self._recent_index_positions[self.revision] = (*self._index_visible, order.index(grid))

    def _accept_index_page(self, page):
        self._index_visible = (page, self.index_context())
        order = display_grid_order(self.manager)
        pending, self._pending_index_selection = self._pending_index_selection, None
        if pending is not None and pending[:2] == self._index_visible and order:
            rank = pending[2]
            self._index_selection = (*self._index_visible, order[rank] if 0 <= rank < len(order) else order[0])
        selection = self._index_selection
        if selection is None or selection[:2] != self._index_visible or selection[2] not in order:
            self._index_selection = None
            self.status_grid = order[0] if order else 0
        else:
            self.status_grid = selection[2]
        self.slot = source_slot(self.manager, self.status_grid) or 0
        rank = order.index(self.status_grid) if self._index_selection is not None else 0
        self._recent_index_positions[self.revision] = (*self._index_visible, rank)

    def index_location(self, model=None, *, presented_revision=None):
        model = self.index_catalog() if model is None else model
        revision = self.revision if presented_revision is None else presented_revision
        position = self._recent_index_positions.get(revision) if type(revision) is int else None
        if position is None or position[1] != model.context:
            return None
        page, _, rank = position
        row = model.locate_visual_row(page, rank)
        return dict(page=page, rank=rank, context=model.context, row=row) if row is not None else None

    def validate_index_context(self, context):
        current = self.index_context()
        if context is not None and context != current:
            raise ValueError('Main layout/input changed. Refresh the index before jumping.')
        return current

    def jump_to_index_row(self, view, index, context=None):
        with self.lock:
            current = self.validate_index_context(context)
            model = self.index_catalog()
            if view not in (0, 1, 2) or not 0 <= index < model.rows(view):
                raise ValueError('Invalid index entry')
            page, rank = model.jump_location(view, index)
            submitted = self.jump_to_index_item(page, rank, current)
            if self.frame is not None and not self.waiting_for_page:
                self.status = self.source_status()
            return submitted

    def jump_to_index_item(self, page, rank, context=None):
        current = self.validate_index_context(context)
        if self.replacing_input or not 0 <= page < self.manager.max_action_num:
            raise ValueError('Invalid index entry')
        self._pending_index_selection = (page, current, rank)
        if self._index_visible == (page, current) and page == self.cfg.batch_idx and not self.waiting_for_page:
            self._accept_index_page(page)
            self._navigation_revision += 1
            return False
        self.seek(page + 1, self.manager.max_action_num)
        return True

    def auto_export_index(self, directory):
        return bool(getattr(self.manager, 'dataset_mode', False) and directory)

    def can_open_index(self):
        self._require_stable_input()
        if self.has_source:
            return True
        self._show_action_notice('First select an input')
        return False

    def index_catalog(self):
        if not self.has_source:
            raise ValueError('Open a source first')
        model = IndexCatalog(self.manager, self.cfg, self.options["parallel_sequential"])
        model.context = self.index_context()
        return model

    def export_index_workbook(self, path, view, context=None, *, cancel=None, overwrite=True):
        with self.lock:
            self.validate_index_context(context)
            if view not in (0, 1, 2):
                raise ValueError('Invalid index view')
            model = self.index_catalog()
        def cancelled():
            return self.closed.is_set() or bool(cancel and cancel())

        write_index_xlsx(path, model, view, cancelled, overwrite=overwrite)
        return path

    def export_dataset_index(self, context, *, cancel=None):
        with self.lock:
            self.validate_index_context(context)
            directory = self.options['output_directory'] if self._export_directory is None else self._export_directory
            if not self.auto_export_index(directory):
                return None
            model = self.index_catalog()
            path = Path(directory) / export_filename(0, model.video)
        write_index_xlsx(path, model, 0, lambda: self.closed.is_set() or bool(cancel and cancel()))
        return path

    def search_index(self, text, view, context=None, *, cancel=None):
        """Search a snapshot off-thread and return results only for that layout."""
        def cancelled():
            return self.closed.is_set() or bool(cancel and cancel())

        if cancelled():
            raise CancelledError()
        with self.lock:
            self.validate_index_context(context)
            model = self.index_catalog()
            if view not in (0, 1, 2):
                raise ValueError('Invalid index view')
        view = model.search_view(text, view)
        matches, limited = model.search(text, view, cancelled)
        if cancelled():
            raise CancelledError()
        with self.lock:
            self.validate_index_context(model.context)
        return dict(matches=matches, limited=limited, view=view)

    def probe_index_rows(self, indices, context, *, known=None, translate=None, cancel=None):
        """Return fresh cache information for a bounded set of visible rows."""
        if (not isinstance(indices, list) or len(indices) > INDEX_CACHE_PROBE_LIMIT
                or any(type(index) is not int or index < 0 for index in indices)):
            raise ValueError('Invalid index rows')
        if known is not None and not isinstance(known, dict):
            raise ValueError('Invalid known cache status')
        known = known or {}
        with self.lock:
            self.validate_index_context(context)
            model = self.index_catalog()
        if any(index >= model.visual_total for index in indices):
            raise ValueError('Invalid index entry')
        rows = []
        for index in indices:
            if self.closed.is_set() or bool(cancel and cancel()):
                raise CancelledError()
            entry = model.visual_entry(index)
            cached = index_cache_present(entry['path'])
            status = index_cache_status(model.video or entry.get('processed'), cached)
            if translate is not None:
                status = translate(status)
            if known.get(str(index)) != status:
                rows.append(dict(index=index, entry=self.index_entry(model, 2, index, translate, checked=cached)))
        with self.lock:
            self.validate_index_context(model.context)
        return rows

    def index(self, data, *, export_directory=None, translate=None, cancel=None):
        def cancelled():
            return self.closed.is_set() or bool(cancel and cancel())

        view = int(data.get('view', 2))
        if not data.get('export') and 'search' in data:
            return self.search_index(str(data['search']), view, data.get('context'), cancel=cancel)
        if 'probe_rows' in data:
            return self.probe_index_rows(data['probe_rows'], data.get('context'),
                                         known=data.get('known_cache_status'), translate=translate, cancel=cancel)
        if view not in (0, 1, 2):
            raise ValueError('Invalid index view')
        # IndexCatalog snapshots the source lists and layout. Keep potentially
        # long searches, file probes and workbook writes off the session lock.
        with self.lock:
            self.validate_index_context(data.get('context'))
            model = self.index_catalog()
            total = model.rows(view)
            if 'row_identifier' in data:
                return {'row': index_row_for_identifier(data['row_identifier'], total)}
            directory = self.options['output_directory'] if self._export_directory is None else self._export_directory
            automatic_export = self.auto_export_index(directory)
            start = max(0, min(int(data.get('offset', 0)), max(0, total - 1)))
            locate = bool(data.get('locate') and view == 2)
            revision = data.get('presented_revision', self.revision)
            location = self.index_location(model, presented_revision=revision) if locate and type(revision) is int else None
            if location is not None:
                start = location['row']
            elif locate and 'presented_revision' not in data:
                raise ValueError('No displayed image to locate')
        if data.get('export'):
            directory = self.root if export_directory is None else export_directory
            path = Path(directory) / export_filename(view, model.video)
            write_index_xlsx(path, model, view, cancelled)
            return path
        batch_size = 50
        rows = [self.index_entry(model, view, i, translate) for i in range(start, min(start + batch_size, total))]
        columns = view_columns(view, model.video)
        return dict(columns=[column.label for column in columns],
                    column_widths=[column.width for column in columns], total=total, offset=start,
                    batch_size=batch_size,
                    export_name=export_filename(view, model.video),
                    context=model.context, summary=model.summary_fields(), automatic_export=automatic_export,
                    rows=rows, located=location is not None)

    @staticmethod
    def index_entry(model, view, index, translate=None, *, checked=None):
        if view == 2 and checked is None:
            checked = index_cache_present(model.visual_entry(index)['path'])
        entry = index_display_entry(model, view, index, checked, translate=translate)
        return dict(cells=entry['cells'], page=entry['page'] + 1, source=entry['source'], frame=entry['path'],
                    algorithm_path=entry.get('algorithm_path', ''), raw=entry.get('raw_path', ''),
                    details=entry['details'])

    @property
    def saving(self):
        return self.save_future is not None and not self.save_future.done()

    def submit_export(self, control, worker):
        if self.closed.is_set():
            raise RuntimeError('Session closed')
        if self.saving:
            raise ValueError('A save is running')
        if self.save_pool is None:
            self.save_pool = ThreadPoolExecutor(1, thread_name_prefix='viewer-export')
        self.export_control = control
        self.save_future = self.save_pool.submit(worker)
        return self.save_future

    def check_export_source(self):
        """Record validation in the same output field as worker progress."""
        if self.manager is not None and getattr(self.manager, 'type', None) is not None:
            return True
        with self._export_lock:
            self.save_status = 'Save: first select an input'
            self._advance_export_sequence()
        return False

    def _advance_export_sequence(self):
        self._export_sequence += 1
        self._export_changed.notify_all()

    def wait_for_export_update(self, previous_sequence, *, timeout):
        """Wait for save feedback without holding the render or command lock."""
        with self._export_changed:
            return self._export_changed.wait_for(
                lambda: self.closed.is_set() or self._export_sequence != previous_sequence,
                timeout=timeout,
            )

    def export_state(self):
        """Read save feedback independently of rendering or the session command lock."""
        with self._export_lock:
            control = self.export_control
            active = not self._export_finished
            return dict(sequence=self._export_sequence, message=self.save_status, active=active,
                        resumable=bool(active and control.paused and not control.cancel.is_set()))

    def set_export_directory(self, directory):
        directory = str(directory).strip()
        with self._export_lock:
            previous = self._export_directory
            if previous is None:
                previous = self.options['output_directory']
            self._export_directory = directory
            if directory != previous and self._export_finished:
                self.save_status = ''
                self._advance_export_sequence()

    def export_feedback(self, translate):
        with self._export_lock:
            state = self.export_state()
            directory = self._export_directory
            if directory is None:
                directory = self.options['output_directory']
        message = state['message'] or self.output_directory_status(directory)
        return dict(state, text=output_status_text(message, translate),
                    can_press=not state['active'] or state['resumable'],
                    tooltip=translate('Continue saving' if state['resumable'] else 'Save'))

    def _publish_export_status(self, control, text, final=False):
        with self._export_lock:
            if control is not self.export_control:
                return
            if self._export_finished:
                return
            if not final:
                if control.cancel.is_set() and text != 'Save: cancelling...':
                    return
                if control.paused and text.startswith('Saving:'):
                    return
                if not control.paused and text == 'Save: paused':
                    return
            self._export_finished = final
            self.save_status = text
            self._advance_export_sequence()
            if self._export_notify:
                self._export_notify(text, final)

    def pause_tasks(self):
        if self.playing:
            self.toggle_playback()
        with self._export_lock:
            if self.saving and not self.export_control.paused:
                self.toggle_export_pause()

    def toggle_export_pause(self):
        with self._export_lock:
            if self._export_finished or not self.saving or self.export_control.cancel.is_set():
                return False
            paused = self.export_control.toggle()
            self._publish_export_status(self.export_control, 'Save: pausing...' if paused else 'Saving: resumed')
            return paused

    def cancel_export(self):
        with self._export_lock:
            self.cancel_export_directory()
            if self.export_control is not None:
                self.export_control.cancel.set()
                self.export_control.ready.set()
                if self.saving and not self._export_finished:
                    self._publish_export_status(self.export_control, 'Save: cancelling...')

    def export_button_action(self, directory):
        state = self.export_state()
        if state['active']:
            return 'resume' if state['resumable'] else 'busy'
        if self.replacing_input:
            return 'busy'
        if not self.check_export_source():
            return 'no-source'
        directory = str(directory).strip()
        return 'start' if directory and Path(directory).is_dir() else 'choose-directory'

    def press_export_button(self, values, directory, mode, *, grid=None, selection=None,
                            selection_only=False, notify=None, presented_revision=None):
        """Freeze the visible page and export controls before opening a folder picker."""
        directory = str(directory).strip()
        with self._export_lock:
            self.set_export_directory(directory)
            decision = self.export_button_action(directory)
            if decision == 'resume':
                self.toggle_export_pause()
            if decision not in ('start', 'choose-directory'):
                return {'decision': decision}
            presentation = None
            if presented_revision is not None and self.playing and not selection_only:
                frame = self._recent_export_frames.get(presented_revision)
                context = self.video_context if self.video_mode else self.image_context
                if frame is not None and frame[0] == context:
                    presentation = frame[1]
            if presentation is None and (self.waiting_for_page or
                                         (presented_revision is not None and presented_revision != self.revision)):
                self._report_export_error('Wait for the requested page to display')
                return {'decision': 'unavailable'}
            current_selection = [self.revision, self.slot, self.status_grid]
            if (selection_only and selection is not None
                    and selection not in (current_selection, current_selection[:2])):
                self._report_export_error('The selection changed. Select the image again.')
                return {'decision': 'unavailable'}
            self.cancel_export_directory()
            try:
                request = self.capture_export_request(
                    values, directory, mode, grid=grid, selection_only=selection_only,
                    painted_page=presentation.batch if presentation else None)
                if presentation is not None:
                    request = replace(request, presentation=presentation)
                if decision == 'start':
                    self.start_export(request, notify=notify)
                    return {'decision': decision}
                control = ExportControl(Event())
                prepared = prepare_export(self, request.settings, request.boxes, control, request.presentation)
            except (TypeError, ValueError, OSError) as error:
                self._report_export_error(str(error))
                return {'decision': 'unavailable'}
            self._export_intent_serial += 1
            self._export_intent = self._export_intent_serial, request, control, prepared
            return {'decision': decision, 'ticket': self._export_intent_serial}

    def _report_export_error(self, message):
        with self._export_lock:
            if self._export_finished:
                self.save_status = f'Save failed: {message}'
                self._advance_export_sequence()

    def choose_export_directory(self, ticket, directory, *, notify=None):
        return self.submit_export_directory(ticket, directory, notify=notify) == 'started'

    def submit_export_directory(self, ticket, directory, *, notify=None):
        """Submit the captured save or indicate whether the picker can retry."""
        directory = str(directory).strip() if directory is not None else ''
        with self._export_lock:
            pending = self._export_intent
            if pending is None or pending[0] != ticket:
                return 'unavailable'
            if self.saving or self.closed.is_set():
                self.cancel_export_directory(ticket)
                return 'unavailable'
            if not directory or not Path(directory).is_dir():
                self._report_export_error('Choose an output directory and mode')
                return 'retry'
            self._export_intent = None
            _, request, control, prepared = pending
            try:
                self.start_export(replace(request, directory=directory), control, notify, prepared=prepared)
            except (TypeError, ValueError, OSError) as error:
                self._report_export_error(str(error))
                return 'unavailable'
            return 'started'

    def cancel_export_directory(self, ticket=None):
        with self._export_lock:
            pending = self._export_intent
            if pending is not None and (ticket is None or pending[0] == ticket):
                self._export_intent = None
                pending[3][2].close()

    def start_export(self, request: ExportRequest, control=None, notify=None, *, prepared=None):
        """Own progress, terminal results and resume semantics for every frontend."""
        if not request.directory:
            raise ValueError('Choose an output directory and mode')
        with self._export_lock:
            if self.saving:
                if self.export_control.paused:
                    self.toggle_export_pause()
                return self.save_future
            self.set_export_directory(request.directory)
            control = ExportControl(Event()) if control is None else control
            self.export_control = control
            self._export_notify = notify
            self._export_finished = False
            self._publish_export_status(control, 'Saving: 0%')
            def deliver(text, final=False):
                self._publish_export_status(control, text, final)
            try:
                return start_session_export(self, request, control, deliver, prepared=prepared)
            except Exception as error:
                deliver(f'Save failed: {error}', True)
                raise

    def capture_export_request(self, values, directory, mode, grid=None, painted_page=None, selection_only=False):
        """Merge only click-time export controls with the applied render configuration."""
        settings = {}
        for key in EXPORT_SETTINGS:
            value = values.get(key, self.options[key])
            if type(value) is not type(self.defaults[key]):
                raise ValueError(f'Invalid setting: {key}')
            settings[key] = value
        mode = 1 if selection_only else int(mode)
        if mode not in range(7):
            raise ValueError('Choose an output directory and mode')
        if grid is None:
            grid = self.status_grid
        if painted_page is None:
            painted_page = self.presented_batch if self.presented_batch is not None else self.manager.action_count
        return ExportRequest(settings, str(directory), mode, copy.deepcopy(self.boxes),
                             grid, painted_page, selection_only)

    def save(self, data):
        output = data['directory'].strip()
        if not output:
            raise ValueError('Choose an output directory and mode')
        selection_only = bool(data.get('selection_only',False))
        if selection_only and 'selection' in data and data['selection'] != [self.revision,self.slot]:
            raise ValueError('The selection changed. Select the image again.')
        request = self.capture_export_request(data.get('settings', {}), output, data.get('output'),
                                              selection_only=selection_only)
        self.start_export(request)

    def algorithms(self, data):
        from .custom_func.main import install_algorithm, uninstall_algorithm

        action = data.get('action')
        if action is None:
            return get_available_algorithms()
        if self.replacing_input:
            raise ValueError('A source selection is already loading')
        if action == 'add':
            selected = install_algorithm(Path(data['path']).expanduser())
        elif action == 'remove':
            uninstall_algorithm(data['name'])
            selected = None
        else:
            raise ValueError('Unknown algorithm operation')
        names = get_available_algorithms()
        index = names.index(selected) if selected in names else 0
        self.options['customfunc_choice'] = index
        changed = False
        if self.has_source and (self.options['show_custom_func'] or self.options['show_all_func']):
            params = self.prepare_layout(self.options, bool(self.boxes))
            changed = self.publish_layout(params)
            if changed:
                self.render(layout_ready=True)
        self.settings_changed('customfunc_choice')
        return {'names': names, 'selection': index if names else -1, 'redraw': changed}

    def box_selection_enabled(self, data):
        enabled = self.canvas_box_selection
        if enabled is None:
            enabled = self.options['select_img_box']
        return bool(data.get('select_box', enabled))

    def begin_refresh_command(self, data):
        with self.lock:
            zoom = data['action'] == 'zoom-display'
            direction = data['direction'] if zoom else None
            if zoom and direction is None:
                raise ValueError('Invalid zoom direction')
            options = self._refresh_options(data['settings'], direction, data.get('accelerated', False))
            return self.begin_refresh(options, page=data.get('page'), magnifier=data.get('magnifier'),
                                      interval_edited=bool(data.get('interval_edited')),
                                      check_sources=data['action'] != 'zoom-display')

    def finish_refresh_command(self, job, action):
        with self.lock:
            return self.refresh_feedback(self._complete_refresh(job, zoom=action == 'zoom-display'))

    def cache_policy_feedback(self, values):
        from .image_encoding import CACHE_FORMAT_CHOICES
        if not isinstance(values, dict):
            raise ValueError('Expected settings')
        limits = {'cache_save_format': (0, 2), 'cache_png_compression': (0, 2),
                  'png_compression': (0, 2), 'save_quality': (0, 100), 'cache_jpg_quality': (0, 100)}
        options = {**self.options, **{
            key: value for key, value in values.items()
            if key in self.defaults and type(value) is type(self.defaults[key])
            and (key not in limits or limits[key][0] <= value <= limits[key][1])
        }}
        backend = self.backend
        cache_options = backend.cache_policy_options(options)
        applied = self.has_source and cache_options == getattr(backend, 'applied_cache_options', None)
        policy = (backend.applied_cache_policy if applied else
                  backend.resolve_cache_policy(cache_options, self.root, self.video_pipeline))
        return dict(policy, applied=applied, format_label=CACHE_FORMAT_CHOICES[policy['format']],
                    jpg_slider=policy['format'] == 0 and policy['jpg_independent'],
                    png_choice=policy['format'] == 1 and policy['png_independent'] and not policy['auto'])

    def handle(self, data, *, export_notify=None):
        action = data['action']
        if action == 'remember-picker-directory':
            self.picker_locations.remember(data['purpose'], data['path'], data.get('mode'), data.get('video'))
            return
        if action == 'cache-policy':
            return self.cache_policy_feedback(data.get('settings', {}))
        if action == 'interval' or (action == 'play' and 'interval' in data and not self.replacing_input):
            self.set_playback_interval(data['interval'], edited=True)
            if action == 'interval':
                controls = self.playback_controls()
                return dict(manual_interval=controls.manual_interval, interval_text=controls.interval_text)
        if action == 'input-mode':
            self.select_input_mode(data['mode'])
            return
        if action == 'video-mode':
            self.select_input_video_mode(data['enabled'])
            return
        if action == 'output-directory':
            self.set_export_directory(data['directory'])
            return
        if action == 'export-button':
            return self.press_export_button(data.get('settings', {}), data.get('directory', ''),
                                            data.get('output'), selection=data.get('selection'),
                                            selection_only=bool(data.get('selection_only')),
                                            presented_revision=data.get('presented_revision'), notify=export_notify)
        if action == 'export-directory':
            directory = data['directory']
            outcome = self.submit_export_directory(data['ticket'], directory, notify=export_notify)
            result = {'started': outcome == 'started', 'retry': outcome == 'retry'}
            if result['retry']:
                result['retry_directory'] = self.picker_locations.initial('output', preferred=directory)
            return result
        if action == 'cancel-export-directory':
            self.cancel_export_directory(data['ticket'])
            return
        if action == 'prepare-save':
            self.set_export_directory(data.get('directory', ''))
            return {'decision': self.export_button_action(data.get('directory', ''))}
        if action == 'display-failed':
            if (self.frame_output == 'file' and data['revision'] == self.revision
                    and self.frame is not None and self.current_page_displayed()
                    and self._acknowledged_revision != self.revision):
                self.presentation_failed('Could not display the rendered page')
            return
        if action == 'cancel-input':
            self.cancel_source_selection(data['mode'], data['video'], input_revision=data.get('input_revision'))
            return
        if action == 'manual-sources':
            return {'paths': self.manual_source_paths(data.get('video')), 'input_revision': self.input_revision}
        if action == 'seek':
            return {'page': self.seek(data['page'])}
        if action == 'recolour-box':
            return self.recolour_canvas_box(data['colour'], select_box=self.box_selection_enabled(data)).settings()
        if action == 'clear':
            return self.delete_canvas_boxes(double_click=data.get('gesture') == 'double-click',
                                            select_box=self.box_selection_enabled(data),
                                            revision=data.get('revision')).settings()
        if action == 'delete-box':
            return self.delete_canvas_boxes(selected_only=self.box_selection_enabled(data)).settings()
        if action == 'nudge-box':
            self.move_canvas_box(int(data['dx']), int(data['dy']), accelerated=data.get('accelerated', False))
            return
        if action == 'cache-settings':
            result = self.change_cache_settings(data['settings'])
            if result is None:
                return
            feedback = self.playback_feedback(result)
            feedback['values'] = {key: feedback['values'][key] for key in ('cache_frames', 'cache_multiplier')}
            return feedback
        if action == 'canvas-menu-available':
            return {'available': self.can_open_canvas_menu()}
        if action == 'index-available':
            return {'available': self.can_open_index()}
        if action == 'power-mode':
            self.change_power_mode(data.get('mode'))
            return
        if self.replacing_input and action not in (
                'pause', 'cancel-save', 'resume-save', 'previous', 'next', 'play',
                'canvas-press', 'canvas-drag',
                'move-box', 'create-box', 'delete-context-box', 'clear-context-boxes',
                'rotate', 'flip', 'inject', 'box-selection'):
            raise ValueError('A source selection is already loading')
        if action == 'pause':
            self.pause_tasks()
            return
        if action == 'cancel-save':
            self.cancel_export()
            return
        if action == 'resume-save':
            if self.saving and self.export_control.paused:
                self.toggle_export_pause()
            return
        if action == 'box-selection':
            self.set_canvas_box_selection(data['enabled'], reset=True)
            return
        if action == 'save-parallel-list':
            return {'path': str(self.save_parallel_paths(data['directory']))}
        if action == 'open-parallel-list':
            options = self.configure({**data.get('settings', {}), 'choice_input_mode': 2})
            self.load(None, options, parallel_list=data['path'])
            return
        if action == 'open':
            self.load(data['paths'], self.configure(data.get('settings',{})))
            return
        m = self.manager
        if action == 'save' and not self.check_export_source():
            return
        if action in ('refresh', 'zoom-display'):
            job = self.begin_refresh_command(data)
            if job.future is not None:
                wait((job.future,))
            return self.finish_refresh_command(job, action)
        context_press = action == 'canvas-press' and data.get('context')
        if m is None and not context_press and action != 'clear-context-boxes':
            raise ValueError('Open a source first')
        if self.waiting_for_page and action in ('box', 'select', 'save'):
            raise ValueError('Wait for the requested page to display')
        if action in ('previous','next'):
            self.advance(1 if action == 'next' else -1)
        elif action == 'index-jump':
            self.jump_to_index_row(int(data['view']), int(data['index']), data.get('context'))
        elif action == 'play':
            self.toggle_play_requested()
            if 'interval' in data:
                controls = self.playback_controls()
                return dict(manual_interval=controls.manual_interval, interval_text=controls.interval_text)
        elif action == 'canvas-press':
            return self.press_canvas(*data['points'], select_box=self.box_selection_enabled(data),
                                     tool=data.get('tool'), context=bool(data.get('context')),
                                     revision=int(data['revision']),
                                     presentation_pending=data.get('presentation_pending') is True)
        elif action == 'canvas-drag':
            self.commit_canvas_drag(*data['points'], revision=int(data['revision']), colour=data.get('colour'))
        elif action in ('box', 'select'):
            if int(data['revision']) != self.revision:
                raise ValueError('The page changed. Pause playback and try again.')
            x, y = data['points'][:2]
            select_box = self.box_selection_enabled(data)
            grid = self.select_canvas_point(x, y, select_box=select_box,
                                            hold=bool(data.get('context') or data.get('hold')))
            if grid is None:
                if data.get('context'):
                    return dict(revision=self.revision, slot=None, selected_box=-1,
                                boxes=len(self.boxes), status='')
                raise ValueError('Select a source image on the page')
            if action == 'box' and not select_box:
                self.commit_canvas_drag(*data['points'], colour=data.get('colour'))
            elif data.get('context') or data.get('hold'):
                return dict(revision=self.revision, slot=self.slot, selected_box=self.selected_box,
                            boxes=len(self.boxes), status=self.status)
        elif action == 'save':
            self.save(data)
        elif action in ('move-box', 'create-box', 'delete-context-box', 'clear-context-boxes'):
            edit = {'move-box': 'move', 'create-box': 'create',
                    'delete-context-box': 'delete', 'clear-context-boxes': 'clear'}[action]
            return self.edit_context_box(edit, data['revision'], data.get('colour'),
                                         selection_revision=data.get('selection_revision')).settings()
        elif action in ('rotate','flip','inject'):
            slot = int(data.get('slot', self.slot))
            self.commit_canvas_image_edit(action, slot, revision=int(data['revision']), title=data.get('title'))
        else:
            raise ValueError('Unknown command')
