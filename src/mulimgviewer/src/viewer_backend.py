"""Shared operations on the currently loaded dataset, independent of GUI widgets.

Native controls and browser forms supply configuration values (one-based power
modes, zero-based choices, RGBA colours). Geometry is expressed in canvas
pixels; navigation uses one-based pages. For a client without a GUI loop:

    with contextlib.closing(ViewerBackend.open_session()) as session:
        options = session.configure({"row_col": "1,2", "choice_input_mode": 1})
        page = session.load([source_directory], options)
        # Read page.path before navigating again or closing the session.
        session.handle({"action": "seek", "page": 2})
"""
from concurrent.futures import CancelledError
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from math import prod
from pathlib import Path
from threading import Lock
from time import perf_counter
from types import MappingProxyType
from typing import Mapping, NamedTuple, Optional

from .image_encoding import CACHE_POLICY_FIELDS, PNG_LEVELS, cache_policy

from .pipeline_executor import gather, prepared

from .data import seek_page
from .render_layout import layout_parameters
from .status_bar import painted_grid_at


class Colour(NamedTuple):
    red: int
    green: int
    blue: int
    alpha: int = 255


@dataclass(frozen=True)
class ViewerParameters:
    """One applied settings snapshot in the same units as the configuration file."""
    options: Mapping[str, object]
    boxes: tuple
    colours: tuple
    fonts: tuple
    magnifier: bool

    @classmethod
    def capture(cls, options, boxes, colours, fonts, magnifier):
        values = {key: tuple(value) if isinstance(value, list) else value
                  for key, value in options.items()}
        return cls(MappingProxyType(values), tuple(tuple(box) for box in boxes),
                   tuple(Colour(*colour) for colour in colours), tuple(fonts), bool(magnifier))


class PageEncoding:
    """Share one immutable encoding between the cache writer and HTTP readers.

    A request can hold the object beyond a window change. No session or
    filesystem lock is held while encoding, and a failed attempt is retryable.
    """

    def __init__(self, pixels, extension, jpeg_quality, png_level):
        self.pixels = pixels
        self.extension = extension
        self._jpeg_quality = jpeg_quality
        self._png_level = png_level
        self._lock = Lock()
        self._data = None

    def get_bytes(self):
        from .cache_layout import save_cache_image

        with self._lock:
            if self._data is None:
                with BytesIO() as output:
                    save_cache_image(self.pixels, output, self.extension,
                                     jpeg_quality=self._jpeg_quality, png_level=self._png_level)
                    self._data = output.getvalue()
            return self._data


@dataclass(frozen=True)
class PublishedPage:
    """One zero-based page. Only a committed file may have a path."""
    batch: int
    token: object
    path: Optional[str]
    state: dict
    pixels: Optional[object] = None
    encoding: Optional[PageEncoding] = None


class UnsupportedVideoFile(ValueError):
    """Keep the rejected path available when the status bar changes language."""
    template = 'Not a supported video file: {path}. Turn off Video mode to open image directories'

    def __init__(self, path, translate):
        self.path = str(path)
        super().__init__(translate(self.template).format(path=self.path))


class ViewerBackend:
    @staticmethod
    def open_session(**callbacks):
        """Create an independent headless session. Call close() to release its workers."""
        from .viewer_session import ViewerSession
        return ViewerSession(**callbacks)

    def __init__(self, manager=None, config=None, *, request_page=None):
        if manager is None:
            from .utils_img import ImgManager
            manager = ImgManager()
        if config is None:
            from .data import SharedConfig
            config = SharedConfig()
        self.manager = manager
        self.config = config
        self._request_page = request_page

    def export(self, root, output, **job):
        from .export_controller import execute_export

        return execute_export(self.manager, self.config, root, output, **job)

    def open_images(self, paths, kind, sequential_sources):
        self.manager.init(paths,type=kind,parallel_to_sequential=bool(
            kind in (0,1) and sequential_sources))
        if not self.manager.img_num:
            raise ValueError('No supported image files found; enable Video mode to open videos')

    @staticmethod
    def image_folder_signature(manager):
        directories = list(manager.input_path) if manager.type == 1 else [manager.input_path]
        if manager.type == 0:
            directories.extend(manager.path_list)
        stamps = []
        for directory in dict.fromkeys(map(str, directories)):
            try:
                stamp = Path(directory).stat().st_mtime_ns
            except OSError:
                stamp = None
            stamps.append((directory, stamp))
        return tuple(stamps)

    def stage_images(self, paths, kind, sequential_sources):
        """Validate a selection before replacing the live manager used by workers."""
        from copy import copy
        candidate = copy(self.manager)
        ViewerBackend(candidate, self.config).open_images(paths, kind, sequential_sources)
        if kind != 3:
            candidate._folder_signature = self.image_folder_signature(candidate)
        candidate._list_signature = None
        previous = vars(self.manager).copy()
        position = self.config.batch_idx, self.config.input_mode
        vars(self.manager).update(vars(candidate))
        self.config.input_mode = 1 if kind in (0, 1) else kind
        self.config.batch_idx = 0

        def restore():
            vars(self.manager).clear()
            vars(self.manager).update(previous)
            self.config.batch_idx, self.config.input_mode = position

        return restore

    @staticmethod
    def video_index_key(paths, skip_frames):
        """Identify inputs to frame numbering without opening any decoder."""
        files = []
        for path in paths:
            try:
                info = Path(path).stat()
                stamp = (info.st_size, info.st_mtime_ns)
            except OSError:
                stamp = None
            files.append((str(path), stamp))
        return int(skip_frames), tuple(files)

    def install_video_index(self, key, metadata):
        """Publish already-probed measurements together with their sample step."""
        cfg = self.config
        cfg.video_fps_list = [fps for fps, _, _ in metadata]
        cfg.video_num_list = [count for _, count, _ in metadata]
        self.manager.video_num_list = list(cfg.video_num_list)
        self.manager.video_fps_list = list(cfg.video_fps_list)
        self.manager.img_num_list = list(cfg.video_num_list)
        self.manager.name_list = self.manager.video_name_list()
        if all(cfg.video_num_list):
            self.loaded_video_index = key

    def sync_video_length(self):
        manager, cfg = self.manager, self.config
        lengths = cfg.video_num_list
        manager.img_num = sum(lengths) if cfg.parallel_to_sequential else max(lengths, default=0)

    def select_refresh_page(self, page):
        """Commit a one-based page after a layout edit, without scheduling two renders."""
        self.manager.set_count_per_action(max(1, self.config.count_per_action))
        return seek_page(self.manager, self.config, page, self.manager.max_action_num) - 1

    def apply_source_order(self, sequential):
        cfg, manager = self.config, self.manager
        cfg.parallel_to_sequential = bool(sequential)
        if cfg.video_mode:
            manager.parallel_to_sequential = bool(sequential)
            self.sync_video_length()
            self.select_refresh_page(cfg.batch_idx + 1)
            cfg.cache_img = []
        elif getattr(manager, 'input_path', None) and manager.type in (0, 1):
            self.stage_images(manager.input_path, manager.type, sequential)
            cfg.image_cache_img = []
            cfg.image_cache_paths = []

    def prepare_video_sources(self, pipeline, paths, *, translate=str):
        """Probe on an unpublished pipeline without clearing active frame directories."""
        pipeline._validate_video_inputs(paths, translate=translate)
        from .video_source import resolve_video_tools
        pipeline._video_tools, pipeline._video_tools_env = resolve_video_tools()
        cfg = self.config
        cfg.real_video_path = list(paths)
        pipeline._load_selection_metadata(cfg.real_video_path)
        if not any(cfg.video_num_list):
            raise ValueError(cfg.video_last_message or 'Video meta invalid: no decodable frames')
        cfg.video_path = pipeline.video_frame_directories(paths)
        for directory in cfg.video_path:
            Path(directory).mkdir(parents=True, exist_ok=True)
        self.open_video_frames()
        self.loaded_video_index = self.video_index_key(paths, cfg.skip_frames)

    def open_video_frames(self):
        cfg = self.config
        single = len(cfg.video_path) == 1
        self.manager.init(cfg.video_path[0] if single else cfg.video_path,
                          type=2 if single else 1,parallel_to_sequential=cfg.parallel_to_sequential,
                          video_mode=True,video_fps_list=cfg.video_fps_list,
                          video_num_list=cfg.video_num_list,skip=cfg.skip_frames)

    def request_image(self, pipeline, template, boxes, context, batch):
        cfg = self.config
        pipeline.request(template, deepcopy(boxes), bool(template.layout_params[32]),
                         context, batch, self.manager.max_action_num, cfg.cache_num,
                         cfg.cache_multiplier, cfg.thread, cfg.memory_budget, cfg.play_direction)
        cfg.thread_allocation = dict(budget=cfg.thread, extract=0,
                                     stitch=pipeline.workers or pipeline.desired_workers)

    def capture_video(self, pipeline, boxes):
        manager = self.manager
        custom = bool(manager.layout_params[32])
        key = (repr(manager.layout_params), tuple(manager.gap_color), repr(boxes), custom,
               manager.img_alpha, manager.img_stitch_mode, manager.exif_cache_key,
               pipeline._cache_context_token(), hash(getattr(manager, '_custom_algorithm_registry', None)),
               tuple(getattr(manager, '_cache_original_paths', ())), getattr(manager, '_cache_input_mode', ''))
        if pipeline._render_snapshot is None or key != getattr(pipeline, '_render_snapshot_key', None):
            pipeline._render_snapshot = (manager.video_stitch_snapshot(), deepcopy(boxes), custom)
            pipeline._render_snapshot_key = key

    @staticmethod
    def resource_tip(cfg, video, images, translate, save, usage, playing):
        from .resources import power_tooltip

        group = getattr(video, '_pipeline_workers', None) if cfg.video_mode else None
        budget = images.processing.budget
        with budget.condition:
            stages = dict(budget.active_by_stage)
            admitted, decode = cfg.thread, 0
            if group is not None:
                with group.lock:
                    admitted, decode = group.total_budget, group.active[0]
        ready_fps = None
        if playing:
            pacer = video._playback_pacer if cfg.video_mode and video else images.supply_pacer
            ready_fps = pacer.observed_fps(perf_counter())
        manual = cfg.manual_interval if cfg.video_mode and cfg.manual_interval else cfg.interval
        return power_tooltip(translate, cfg.thread, admitted, getattr(cfg, 'memory_budget', None),
                             decode, stages, save, usage, playing, max(.001, manual), ready_fps)

    @staticmethod
    def prepare_page(stack, processing, manager, paths, batch, owner, epoch,
                     boxes, cancelled, *, defer_prune=True):
        """Lease algorithm results and stitched layers until the caller publishes the page.

        The desktop scheduler resumes this generator when dependencies finish.
        A synchronous consumer can drive the identical graph with run_inline().
        """
        plan = stack.enter_context(processing.mosaic_stage.plan(
            manager, paths, batch, owner, epoch, boxes, cancelled,
            defer_prune=defer_prune))
        steps = processing.prepare_steps(manager, paths, batch, owner, epoch,
                                         cancelled, on_ready=plan.ready,
                                         defer_prune=defer_prune)
        results = yield from prepared(steps, stack)
        yield gather(plan.dependencies(results))
        if cancelled():
            raise CancelledError()
        return plan, results

    def cache_policy_options(self, options):
        values = {key: options[key] for key in CACHE_POLICY_FIELDS}
        values['row_col'] = values['row_col'].replace(' ', '')
        if values['row_col'] == '-1,-1':
            values['row_col'] = ','.join(map(str, self.manager.layout_advice()))
        return values

    def resolve_cache_policy(self, options, root, pipeline=None):
        if options['cache_save_format'] != 2:
            return cache_policy(options, root, 0)
        try:
            radius = max(1, int(options['cache_frames'])) * max(1, int(options['cache_multiplier']))
            frames_per_page = (prod(max(1, int(n)) for n in options['row_col_one_img'].split(','))
                               if options['parallel_sequential'] else 1)
        except (TypeError, ValueError):
            radius = self.config.cache_num * self.config.cache_multiplier
            frames_per_page = 1
        pages = 2 * radius + 1
        cfg = self.config
        if pipeline is not None and cfg.video_mode:
            if len(cfg.real_video_path) <= 1 or options['parallel_to_sequential']:
                try:
                    frames_per_page *= prod(max(1, int(n)) for n in options['row_col'].split(','))
                except (TypeError, ValueError):
                    pass
            window = pages * frames_per_page
            sizes = pipeline.source_dimensions()
            pixels = [(w * h if w and h else 1920 * 1080, int(count))
                      for (w, h), count in zip(sizes, cfg.video_num_list)]
            if options['parallel_to_sequential']:
                raw_pixels = max((size for size, _ in pixels), default=0) * min(
                    window, sum(count for _, count in pixels))
            else:
                raw_pixels = sum(size * min(window, count) for size, count in pixels)
            # Include room for stitched pages and secondary on-disk copies.
            window_pixels = raw_pixels * 2
        else:
            size = getattr(getattr(self.manager, 'img', None), 'size', None)
            window_pixels = (prod(size) if isinstance(size, tuple) else 1920 * 1080) * pages
        return cache_policy(options, root, window_pixels)

    def apply_parameters(self, snapshot, cache_root, pipeline=None, *, recheck_cache_space=False):
        """Apply render and encoding settings without reading any frontend controls."""
        opts = snapshot.options
        params = layout_parameters(opts.__getitem__, self.manager, self.config,
                                   snapshot.boxes, list(snapshot.colours), list(snapshot.fonts),
                                   opts['output_directory'], Colour, magnifier=snapshot.magnifier)
        if not 0 <= opts['png_compression'] < 3:
            raise ValueError('Invalid setting: png_compression')
        compression = PNG_LEVELS[opts['png_compression']]
        gap_colour = (*opts['colourPicker_gap'][:3], opts['background_slider'])
        cache_options = self.cache_policy_options(opts)
        if not recheck_cache_space and cache_options == getattr(self, 'applied_cache_options', None):
            policy = self.applied_cache_policy
        else:
            policy = self.resolve_cache_policy(cache_options, cache_root, pipeline)
        manager = self.manager
        manager.gap_alpha = opts['background_slider']
        manager.gap_color = gap_colour
        manager.img_alpha = opts['foreground_slider']
        manager.img_stitch_mode = opts['choice_normalized_size']
        manager.png_compression_level = compression
        manager.pdf_compression = opts['pdf_compression']
        manager.cache_save_format = opts['cache_save_format']
        manager.resolved_cache_format = policy['format']
        manager.cache_png_compression_level = policy['png_level']
        manager.cache_jpeg_quality = policy['jpg_quality']
        vars(self.config).update(cache_save_format=policy['format'],
                                 cache_png_compression_level=policy['png_level'],
                                 save_quality=policy['jpg_quality'],
                                 video_defer_original_frames=opts.get('video_defer_original_frames', False))
        self.applied_cache_policy = policy
        self.applied_cache_options = cache_options
        return params

    def install_layout(self, params):
        """Commit layout and pagination together before scheduling the next page."""
        self.manager.layout_params = params
        self.manager._show_all_func_expanded_row_col = None
        self.install_page_size(params)

    def install_page_size(self, params):
        count = self.page_size(params[0], params[1], params[19], params[22])
        self.manager.set_count_per_action(count)
        self.config.count_per_action = count
        return count

    def page_size(self, page_grid, source_grid, sequential_sources, multiple_frames):
        cfg = self.config
        parallel = (len(cfg.video_path)>1 if cfg.video_mode else self.manager.type in (0,1))
        per_source = prod(source_grid)
        if parallel and not sequential_sources:
            return per_source if multiple_frames else 1
        if cfg.video_mode and not sequential_sources and cfg.input_mode not in (2,3):
            return per_source
        return prod(page_grid)*per_source

    def advance(self, direction, *, timer=False):
        """Step once. Manual arrows set the direction of the next playback tick."""
        cfg = self.config
        if not timer:
            cfg.play_direction = direction
            if cfg.is_playing:
                return False
        target = cfg.batch_idx + direction
        if not 0 <= target < self.manager.max_action_num:
            cfg.is_playing = False
            return False
        self.seek(target + 1, self.manager.max_action_num)
        return True

    def seek(self, page, total):
        previous = self.config.batch_idx
        selected = seek_page(self.manager, self.config, page, total)
        if self._request_page is not None:
            try:
                self._request_page()
            except Exception:
                seek_page(self.manager, self.config, previous + 1, total)
                raise
        return selected

    def grid_at(self, x, y):
        return painted_grid_at(self.manager,x,y)

    def nearest_box(self, x, y, count):
        crops = self.manager.crop_points[:count]
        return min(range(len(crops)),key=lambda i:
                   ((crops[i][0]+(crops[i][2]-crops[i][0])//2)-x)**2+
                   ((crops[i][1]+(crops[i][3]-crops[i][1])//2)-y)**2,default=-1)

    def drag_box(self, points, scale):
        return self.manager.ImgF.sort_box_point(list(points),scale,self.manager.img_resolution_origin,first_point=True)

    def place_box(self, x, y, scale, boxes):
        if not boxes:
            return self.drag_box([x-25,y-25,x+25,y+25],scale)
        template = boxes[0]
        bounds = [max(1,int(extent*factor)) for extent,factor in zip(self.manager.img_resolution_origin,scale)]
        offsets, ends = [], []
        for axis,center in enumerate((x,y)):
            ratio = scale[axis]/template[4+axis]
            size = min(bounds[axis],max(1,int(template[axis+2]*ratio)-int(template[axis]*ratio)))
            start = max(0,min(bounds[axis]-size,center-size//2))
            offsets.append(start)
            ends.append(start+size)
        return offsets+ends
