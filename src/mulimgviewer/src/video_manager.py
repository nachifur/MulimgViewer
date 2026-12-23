"""Video decoding, bounded caches, composition scheduling and performance metrics."""
from .image_encoding import (cache_extension, cache_png_level,
                             ffmpeg_jpeg_args, ffmpeg_jpeg_options, jpeg_quality)
import threading
from pathlib import Path
import ffmpeg, os, time, math, sys
from concurrent.futures import ThreadPoolExecutor, Future, CancelledError, InvalidStateError
import weakref
import subprocess
from fractions import Fraction
from collections import deque
import numpy as np
from PIL import Image
from concurrent.futures import wait
from .utils_img import ImgManager
from .video_source import VIDEO_EXTENSIONS, folder_videos, resolve_video_tools, stream_metadata
from .video_source import frame_filename, page_count, page_segments, raw_dependencies, video_source_names
from .resources import run_video_process
from .pipeline_executor import PipelineWorkers
from .video_decoder import DecoderBank, DecoderSession, NativePreview, NativePngEncoder
from .deferred_frames import DeferredFrame, DeferredPage
from .canvas import CachedImageInfo
from .cache_png import isal_zlib
from .video_writer import CacheWriter, FileLocks
from .canvas import DiskCanvas, PixelCache, source_resolution, rgba_display, video_preview_gap
from .custom_pipeline import current_only
from .cache_layout import MediaLayout, CachedCanvas, open_rendered_canvas, page_name, write_source_catalog, save_cache_image, write_page_catalog, remove_page_catalog
from .custom_func.contract import active_cache_names
from .playback_policy import PlaybackPacer, ProductionJob, completion_estimates, refill_guard
from .playback_policy import (AdaptiveAdmissionBudget, AdaptiveThreadAllocator, allocate_stages, decode_allocation,
                               optimize_thread_allocation, prefetch_groups,
                               available_memory_bytes, stitch_memory_limit,
                               buffer_levels, buffer_priority, ThreadAllocation)
import json
import shutil
import copy
from contextlib import ExitStack
from .viewer_backend import PageEncoding, PublishedPage, UnsupportedVideoFile, ViewerBackend
from .pipeline_executor import run_inline


class PerformanceMonitor:
    """Lightweight collector for extraction/stitch/render metrics."""

    def __init__(self, eval_batch_window=5, eval_time_window=0.5):
        self._lock = threading.RLock()
        self.extract_history = deque(maxlen=60)
        self.extract_run_history = deque(maxlen=30)
        self.extract_runs_by_video = {}
        self.raw_refill_history = {1: deque(maxlen=12), -1: deque(maxlen=12)}
        self.resize_history = deque(maxlen=20)
        self.extract_by_video = {}
        self.extract_by_plan = {}
        self.stitch_by_plan = {}
        self.plan_revisions = {}
        self.stitch_history = deque(maxlen=60)
        self.display_history = deque(maxlen=30)
        self.render_history = deque(maxlen=30)
        self.buffer_history = deque(maxlen=60)
        self.eval_batch_window = max(1, int(eval_batch_window))
        self.eval_time_window = max(0.1, float(eval_time_window))
        self.processed_batches = 0
        self.last_eval_batch = 0
        self.last_eval_time = 0.0
        self.last_render_timestamp = None
        self.last_render_batch = None

    def record_extract(self, duration, batches=1, video_idx=0, plan=None):
        if duration is not None and math.isfinite(duration) and duration >= 0 and batches > 0:
            cost = float(duration) / batches
            with self._lock:
                self.extract_run_history.append(float(duration))
                self.extract_runs_by_video.setdefault(video_idx, deque(maxlen=12)).append(float(duration))
                self.extract_history.extend([cost] * min(60, max(1, int(batches))))
                self.extract_by_video.setdefault(video_idx, deque(maxlen=24)).extend(
                    [cost] * min(24, max(1, int(batches))))
                if plan is not None:
                    self.plan_revisions[tuple(plan)] = self.plan_revisions.get(tuple(plan), 0) + 1
                    by_video = self.extract_by_plan.setdefault(tuple(plan), {})
                    by_video.setdefault(video_idx, deque(maxlen=24)).extend(
                        [cost] * min(24, max(1, int(batches))))
                    if len(self.extract_by_plan) > 32:
                        self.extract_by_plan.pop(next(iter(self.extract_by_plan)))

    def buffer_latencies(self):
        """Conservative completion/switch lead times, without GUI filesystem access."""
        def percentile(values):
            values = sorted(list(values)[-12:])
            return values[math.ceil(.9 * len(values)) - 1] if values else 0.
        with self._lock:
            return (percentile(self.extract_run_history), percentile(self.stitch_history),
                    percentile(self.resize_history))

    def stage_buffer_levels(self, inner, capacity, raw_capacity, period, direction):
        """Playable pages and additional complete raw pages beyond them."""
        with self._lock:
            samples = sorted(self.raw_refill_history[direction])
            _, stitch_time, switch_time = self.buffer_latencies()
        period = max(.001, period)
        if samples:
            first_page_time = samples[math.ceil(.9 * len(samples)) - 1]
            raw_target = max(1, math.ceil((first_page_time + switch_time) / period - 1e-9))
        else:
            raw_target = max(1, (inner + 1) // 2)
        return (buffer_levels(inner, capacity, period, stitch_time, switch_time),
                buffer_levels(raw_target, raw_capacity, period))

    def record_raw_refill(self, direction, seconds):
        with self._lock:
            self.raw_refill_history[direction].append(seconds)

    def service_estimates(self, video=None):
        with self._lock:
            samples = self.stitch_history if video is None else self.extract_runs_by_video.get(video, self.extract_run_history)
            values = list(samples)[-12:]
            # P90 is for early refill warnings, not every job's normal ETA:
            # applying tail latency to every queued job compounds slowdown.
            return sum(values) / len(values) if values else 0.

    def record_stitch(self, duration, plan=None):
        if duration is not None and math.isfinite(duration) and duration >= 0:
            with self._lock:
                self.stitch_history.append(float(duration))
                if plan is not None:
                    self.plan_revisions[tuple(plan)] = self.plan_revisions.get(tuple(plan), 0) + 1
                    self.stitch_by_plan.setdefault(tuple(plan), deque(maxlen=24)).append(float(duration))
                    if len(self.stitch_by_plan) > 32:
                        self.stitch_by_plan.pop(next(iter(self.stitch_by_plan)))

    def record_display(self, duration):
        if duration is not None and math.isfinite(duration) and duration >= 0:
            with self._lock:
                self.display_history.append(float(duration))

    def stage_costs(self, video_indices, cached=False, plan=None):
        """Seconds of work per displayed batch, without playback timer delays."""
        with self._lock:
            display = sorted(list(self.display_history)[-12:])
            display_cost = display[int((len(display) - 1) * 0.75)] if display else 0.
            if cached:
                return 0.0, 0.0, display_cost
            extraction = self.extract_by_video if plan is None else self.extract_by_plan.get(tuple(plan), {})
            stitching = self.stitch_history if plan is None else self.stitch_by_plan.get(tuple(plan), ())
            extract_cost = 0.0
            for vid in video_indices:
                samples = extraction.get(vid)
                if not samples:
                    return None
                extract_cost += self._avg(list(samples)[-12:])
            stitch_cost = self._avg(list(stitching)[-12:])
            if stitch_cost is None:
                return None
            return extract_cost, stitch_cost, display_cost

    def extraction_estimate(self, video, pages):
        """Predict this run from recent per-page work for this source."""
        with self._lock:
            samples = self.extract_by_video.get(video)
            if samples:
                return pages * sum(samples) / len(samples)
            return self.service_estimates(video)

    def extraction_order(self, runs):
        """Start expensive sources early within a group of equally urgent pages."""
        with self._lock:
            estimates = {}
            for vid in runs:
                samples = self.extract_by_video.get(vid)
                if samples:
                    estimates[vid] = sum(samples) / len(samples)
        if not estimates:
            return runs
        typical = sum(estimates.values()) / len(estimates)
        return sorted(runs, key=lambda vid: estimates.get(vid, typical) *
                      (max(runs[vid]) - min(runs[vid]) + 1), reverse=True)

    def source_parallelism(self, indices, limit):
        """Useful single-thread source lanes before the slowest stream dominates."""
        if len(indices) < limit or len(indices) < 2:
            return limit  # A stream can also borrow native decoder threads.
        with self._lock:
            costs = []
            for index in indices:
                samples = self.extract_by_video.get(index)
                if not samples:
                    return limit
                costs.append(self._avg(list(samples)[-12:]))
        slowest = max(costs)
        return min(limit, max(1, math.ceil(sum(costs) / slowest))) if slowest else limit

    def record_render_interval(self, interval):
        if interval is not None and math.isfinite(interval) and interval > 0:
            self.render_history.append(float(interval))

    def record_buffer_depth(self, depth):
        if depth is not None and depth >= 0:
            self.buffer_history.append(int(depth))

    def mark_processed_batch(self):
        self.processed_batches += 1

    def should_evaluate(self):
        now = time.perf_counter()
        if self.processed_batches - self.last_eval_batch >= self.eval_batch_window:
            return True
        if now - self.last_eval_time >= self.eval_time_window:
            return True
        return False

    def mark_evaluated(self):
        self.last_eval_batch = self.processed_batches
        self.last_eval_time = time.perf_counter()

    def reset_render_clock(self):
        self.last_render_timestamp = None
        self.last_render_batch = None

    def push_render_event(self, batch=None, direction=1):
        if batch is not None and batch == self.last_render_batch:
            return False
        now = time.perf_counter()
        last = self.last_render_timestamp
        adjacent = (batch is None or self.last_render_batch is None
                    or batch == self.last_render_batch + (1 if direction >= 0 else -1))
        if not adjacent:
            self.render_history.clear()
        if last is not None and adjacent:
            interval = now - last
            if interval > 0:
                self.record_render_interval(interval)
        self.last_render_timestamp = now
        self.last_render_batch = batch
        return True

    def _avg(self, data):
        if not data:
            return None
        values = list(data)
        return sum(values) / len(values)

    def extract_avg(self):
        return self._avg(self.extract_history)

    def stitch_avg(self):
        return self._avg(self.stitch_history)

    def render_min(self):
        if not self.render_history:
            return None
        return min(self.render_history)

    def buffer_min(self):
        if not self.buffer_history:
            return None
        return min(self.buffer_history)

    def get_fps(self):
        """计算渲染 FPS（基于 render_history）"""
        if not self.render_history:
            return 0.0
        intervals = list(self.render_history)
        avg_interval = sum(intervals) / len(intervals)
        return 1.0 / avg_interval if avg_interval > 0 else 0.0

    def get_stitch_fps(self):
        """计算拼接 FPS（基于 stitch_history）"""
        if not self.stitch_history:
            return 0.0
        avg_time = sum(self.stitch_history) / len(self.stitch_history)
        return 1.0 / avg_time if avg_time > 0 else 0.0


class VideoPageCache:
    """Sparse path slots indexed by absolute page number.

    Readers use the same page indices as the slider, even after a distant
    seek. Only resident pages allocate storage. The manager's cache guard
    protects publication and eviction of each path and its render state.
    """
    __hash__ = None

    def __init__(self, states):
        self._paths = {}
        self._states = states
        self._stop = 0

    def __len__(self):
        return self._stop

    def __getitem__(self, batch):
        if not 0 <= batch < self._stop:
            raise IndexError(batch)
        return self._paths.get(batch)

    def __setitem__(self, batch, path):
        if path is None:
            self._paths.pop(batch, None)
            self._states.pop(batch, None)
        else:
            self._paths[batch] = path
            self._stop = max(self._stop, batch + 1)

    def __eq__(self, other):
        if isinstance(other, VideoPageCache):
            return self._stop == other._stop and self._paths == other._paths
        if isinstance(other, list):
            return len(other) == self._stop and all(self[i] == value for i, value in enumerate(other))
        return NotImplemented

    def retain(self, lo, hi):
        for batch in tuple(self._paths):
            if not lo <= batch <= hi:
                self[batch] = None


class VideoManager:
    VIDEO_EXTENSIONS = VIDEO_EXTENSIONS


    def __init__(self, owner, shared_config=None, ImgManager=None, *, cache_dir="cache_frames", page_event=None,
                 notify=None, frame_renderer=None, capture=None):
        self._owner = weakref.ref(owner)
        self._notify = notify
        self._capture = capture
        self._frame_renderer = frame_renderer
        self._presented_token = None
        self._presented_size = None
        self.shared_config = shared_config
        self.ImgManager = ImgManager
        self.cache_dir = Path(cache_dir)
        self.page_event = page_event
        # 新增：磁盘缓存目录
        self.layout = MediaLayout(self.cache_dir)
        self.disk_cache_dir = self.layout.composed
        # 新增：图像模式磁盘缓存目录
        self.image_disk_cache_dir = self.disk_cache_dir
        self.custom_disk_cache_dir = self.layout.algorithms
        self.perf_monitor = PerformanceMonitor()
        self._playback_pacer = PlaybackPacer()
        self._admission_optimizer = AdaptiveAdmissionBudget()
        self._produced_pages = self._committed_pages = 0
        self._pending_pages = {}
        self._pending_raw = {}
        self._original_requests = {}
        self._raw_readers = {}
        self._write_errors = {}
        self._failed_page = None
        self.cache_write_error = ''
        writer_threads = min(4, max(1, (os.cpu_count() or 1) // 4))
        # A delayed or retired page must not block publication of the next
        # page on low-core systems. Admission still bounds outstanding memory.
        self._page_writer = CacheWriter('video-page-cache', max(2, writer_threads), 8)
        self._raw_writer = CacheWriter('video-frame-cache', writer_threads, 64)
        self._pacing_model_period = None
        self._pacing_notification_pending = False
        self.executor = None
        self.stitch_executor = None
        self._stitch_lock = threading.Lock()
        self._meta_cache = {}
        self._video_dimensions = {}
        self._fast_seek_paths = {}
        self._pending_extract = {}
        self._raw_batch_futures = {}
        self._cache_guard = threading.RLock()
        self._deferred = None
        self._deferred_versions = {}
        self._deferred_limit = 0
        self._pixel_cache = PixelCache()
        self._decoder_bank = DecoderBank()
        self._configure_video_memory()
        self._raw_io_locks = {}
        self._cache_io_lock = FileLocks()
        self._cache_request_lock = threading.Lock()
        self._cache_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='video-schedule')
        self._cache_update_future = None
        self._cache_request = None
        self._cache_request_serial = 0
        self._worker_context = threading.local()
        self._window_token = None
        self._raw_windows = {}
        self._raw_ready_batches = set()
        self._stitch_window = (0, -1)
        self._window_stitches = {}
        self._maintenance_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-cleanup")
        self._display_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-display")
        self._closed = False
        self._cleanup_future = None
        self._display_future = None
        self._display_serial = 0
        self._render_snapshot = None
        self._batch_render_states = {}
        self._pending_stitch_async = 0
        self._pending_lock = threading.Lock()
        self._last_batch = None
        # ★ 拼接缓存上下文指纹: 记录"已拼接批次是按什么参数生成的"。
        #   只有这些参数变化时, 已拼接的批次才会失效; 回退/跳页不影响, 可以直接复用缓存。
        self._cache_context = None
        self._cache_context_initialized = False
        self._total_threads = max(2, int(getattr(self.shared_config, "thread", 2) or 2))
        # Initial thread allocation for frame splitting/merging: at least one thread for each
        default_extract = max(1, self._total_threads - 1)
        default_stitch = max(1, self._total_threads - default_extract)
        self._extract_threads = default_extract
        self._stitch_threads = default_stitch
        self._success_streak = 0
        self._failure_streak = 0
        self._cooldown_deadline = 0.0
        self._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
        self._pending_thread_plan = None
        self._rebalance_queued = False
        self._reported_extract_threads = False
        self._reported_stitch_threads = False
        self._initialize_thread_pools()
        self._last_thread_resize = time.perf_counter()


    def _get_disk_cache_path(self, batch_idx, config=None):
        """生成磁盘缓存文件路径"""
        return self.disk_cache_dir / page_name(batch_idx,cache_extension(self.shared_config if config is None else config))

    def _save_image_to_disk(self, pil_img, batch_idx):
        """将PIL图像保存到磁盘，返回文件路径"""
        if pil_img is None:
            return None
        try:
            cache_path = self._get_disk_cache_path(batch_idx)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            save_cache_image(pil_img,str(cache_path),cache_extension(self.shared_config),jpeg_quality=jpeg_quality(self.shared_config),
                             png_level=cache_png_level(self.shared_config))  # 快速压缩
            write_page_catalog(cache_path,batch_idx,'video',(),pil_img.size)
            return str(cache_path)
        except Exception as ex:
            self._debug_video(f"[DiskCache] save failed batch={batch_idx} error={ex}")
            return None

    # ========== 拼接缓存上下文 / 复用 ==========

    def is_display_current(self, key):
        """Whether a completed GUI display still matches this page and recipe."""
        return (key is not None and key[0] == self.shared_config.batch_idx
                and key[-1] == self._window_token)

    def supply_period(self):
        """Measured seconds per supplied page, or None before enough samples."""
        return self._playback_pacer.supply_period()

    def _cache_context_token(self, config=None):
        """拼接缓存上下文指纹。

        这里只包含"会改变某个 batch 拼接成什么图"的参数:
        视频列表、每视频帧数、每批帧数、并行转串行、抽帧步长。
        布局(放大框/行列/间距等)由会话的渲染上下文负责作废。
        """
        config = self.shared_config if config is None else config
        try:
            video_path = tuple(str(p) for p in (getattr(config, "video_path", []) or []))
        except Exception:
            video_path = ()
        try:
            video_num = tuple(int(x or 0) for x in (getattr(config, "video_num_list", []) or []))
        except Exception:
            video_num = ()
        return (
            video_path,
            video_num,
            self._raw_encoding(config),
            bool(getattr(config, 'video_defer_original_frames', False)),
            int(getattr(config, "count_per_action", 1) or 1),
            bool(getattr(config, "parallel_to_sequential", False)),
            int(getattr(config, "skip_frames", 0) or 0),
        )

    def change_sample_step(self, skip_frames):
        """Retire old page tasks before publishing a new source-frame numbering."""
        with self._cache_guard:
            if self.shared_config.skip_frames != skip_frames:
                self._invalidate_stitch_cache_locked()
                self.shared_config.skip_frames = skip_frames

    def _cache_context_changed(self):
        """拼接上下文是否变化。变化时旧的拼接结果全部作废。"""
        token = self._cache_context_token()
        if not self._cache_context_initialized:
            # 第一次: 只记录指纹, 不作废(缓存本来就是空的)
            self._cache_context = token
            self._cache_context_initialized = True
            return False
        if self._cache_context == token:
            return False
        self._cache_context = token
        self._invalidate_stitch_cache()
        return True

    def _invalidate_stitch_cache(self):
        """作废所有已拼接的批次(内存 + 磁盘)。"""
        with self._cache_guard:
            self._invalidate_stitch_cache_locked()

    def _invalidate_stitch_cache_locked(self):
        self._window_generation = getattr(self, "_window_generation", 0) + 1
        self._window_token = None
        self._retire_writes()
        self._raw_ready_batches = set()
        if self._deferred is not None:
            self._deferred.prune(set())
        for future in self._raw_batch_futures.values():
            future.cancel()
        self._raw_batch_futures.clear()
        self._pixel_cache.clear()
        self.shared_config.cache_img = []
        self._display_serial += 1
        self._display_delivery_pending = False
        self._display_key = None
        if self._display_future is not None:self._display_future.cancel()
        self._render_snapshot = None
        self._batch_render_states.clear()
        self.perf_monitor = PerformanceMonitor()
        self._playback_pacer.reset()
        self._pacing_model_period = None
        self._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
        self._optimizer_seen = {}
        self._pending_thread_plan = None
        self._schedule_video_cleanup()

    def _retire_writes(self):
        self._pending_pages.clear()
        self._pending_raw.clear()
        self.cache_write_error = ''
        self._write_errors.clear()
        self._failed_page = None

    def _cached_batch_path(self, global_idx, validate=True):
        """取已拼接批次的缓存路径; 缓存无效(为空 / 磁盘文件已被清理)时返回 None。

        磁盘缓存会按窗口清理, 所以内存里记下的路径可能已经指向不存在的文件,
        这种情况必须当作"没有缓存"处理, 否则会出现 Load cache failed。
        """
        cache = getattr(self.shared_config, "cache_img", None)
        if not cache:
            return None
        try:
            if global_idx < 0 or global_idx >= len(cache):
                return None
        except Exception:
            return None
        entry = cache[global_idx]
        if not entry:
            return None
        if not validate:
            return entry
        if isinstance(entry, str):
            try:
                if os.path.exists(entry) and os.path.getsize(entry) > 0:
                    return entry
            except Exception:
                pass
            # The file probe can race publication of a replacement page.
            with self._cache_guard:
                if cache is self.shared_config.cache_img and cache[global_idx] is entry:
                    cache[global_idx] = None
            return None
        return entry

    def published_page(self, batch):
        """Read one generation's path and geometry without doing disk I/O."""
        with self._cache_guard:
            if getattr(self, '_closed', False):
                return None
            pending = self._pending_pages.get(batch)
            if pending is not None and pending.token == self._window_token:
                return pending
            if self._failed_page is not None and self._failed_page.batch == batch:
                return self._failed_page
            path = self._cached_batch_path(batch, validate=False)
            state = self._batch_render_states.get(batch)
            if path is not None and state is not None and self._window_token is not None:
                return PublishedPage(batch, self._window_token, path, state, self._pixel_cache.get(path))
        return None

    def submit_display_preparation(self, prepare):
        """Submit only while the same lock still permits this pipeline to accept work."""
        with self._cache_guard:
            if getattr(self, '_closed', False):
                return None
            return self._display_executor.submit(prepare)

    def _notify_page(self, batch, token):
        listener = self._event_handler('video_page_published')
        if listener is not None:
            page = self.published_page(batch)
            if page is not None and page.token == token:
                listener(page)

    def _display_cache_ready(self, local_b, base_global, radius, max_batch):
        """窗口 [b-R, b+R] 内的批次是否都已经有可用的拼接缓存。

        ★ 必须检查"整个窗口"(前方 + 历史), 不能只看"前方 + 上一批":
          - 缓存窗口会随当前位置移动, 尾部的批次会被磁盘清理删掉;
          - 以前只检查 [b, b+R] 和 b-1, 于是回退到"尾部已被清理"的位置时
            被误判成"已就绪" -> update_cache 直接短路返回 -> 缺失的那一张
            永远补不回来 (磁盘上就是少一张的样子)。

        全都就绪 -> 这一步不需要做任何缓存维护, 直接显示即可 (见 update_cache 里的短路)。
        只要有一段是冷的, 就老老实实走完整流程。
        """
        try:
            local_b = int(local_b)
            radius = max(1, int(radius))
            max_batch = int(max_batch)
        except Exception:
            return False
        if local_b < 0 or local_b >= max_batch:
            return False

        parallel_to_seq = bool(getattr(self.shared_config, "parallel_to_sequential", False))

        def _global(t):
            return (int(base_global) + t) if parallel_to_seq else t

        # ★ 整个窗口 [b-R, b+R] 都要有缓存才算就绪 (尾部历史也要检查)。
        look_start = max(0, local_b - radius)
        look_end = min(local_b + radius, max_batch - 1)
        if look_end < look_start:
            return False
        for t in range(look_start, look_end + 1):
            if self._cached_batch_path(_global(t)) is None:
                return False
        return True

    def _ui(self):
        return self._owner()

    def _event_handler(self, event):
        notify = getattr(self, '_notify', None)
        if notify is not None:
            return lambda *args: notify(self, event, *args)
        return getattr(self._owner(), event, None)

    def acknowledge_page(self, token, size, *, batch=None, direction=1, display_seconds=None):
        """Use actual presentation geometry for admission and expand the startup window."""
        if token != self._window_token:
            return
        first = token != self._presented_token
        self._presented_token = token
        self._presented_size = tuple(size)
        if first:
            self.update_cache()
        if display_seconds is not None:
            self.perf_monitor.record_display(display_seconds)
        if batch is not None and self.perf_monitor.push_render_event(batch, direction):
            self._mark_batch_processed()

    def _set_video_message(self, message):
        try:
            self.shared_config.video_last_message = str(message or "")
        except Exception:
            pass

    def _set_video_status(self, message):
        msg = str(message or "")
        self._set_video_message(msg)
        if getattr(self, "page_event", None):
            self.page_event.set()
        if msg:
            print(f"[VideoStatus] {msg}")
        self._notify_owner('video_status_changed', msg)

    def _notify_owner(self, event, *args):
        callback = self._event_handler(event)
        if callback is not None:
            callback(*args)

    def _clear_video_status(self):
        self._set_video_message("")

    def source_dimensions(self):
        return tuple(self._video_dimensions.get(str(path), (0, 0))
                     for path in self.shared_config.real_video_path)

    @staticmethod
    def _raw_encoding(config):
        extension = cache_extension(config)
        return extension, cache_png_level(config) if extension == 'png' else jpeg_quality(config)

    def _raw_format_current(self,config):
        # Legacy extraction calls may have no window token. They still must
        # not publish an old encoding after the GUI changes cache format.
        return (tuple(config.video_path)!=tuple(self.shared_config.video_path)
            or self._raw_encoding(config) == self._raw_encoding(self.shared_config))

    def _raw_io_lock(self, video_idx, config=None):
        config = self.shared_config if config is None else config
        directory = os.path.normcase(os.path.abspath(config.video_path[video_idx]))
        with self._cache_guard:
            lock = self._raw_io_locks.get(directory)
            if lock is None:
                lock = self._raw_io_locks[directory] = FileLocks()
            return lock

    def _configure_video_memory(self):
        budget = getattr(self.shared_config, 'memory_budget', None)
        # Pixel accelerators have small byte caps, never the whole outer
        # window. Idle codecs may borrow otherwise unused working-set RAM.
        pixel_limit = min(1024 * 1024**2, int(budget * .08)) if budget else 0
        enabled = getattr(self.shared_config, 'video_defer_original_frames', False)
        self._deferred_enabled = enabled
        # Reserve independent writer space so slow original files cannot
        # prevent a complete display page from being handed off.
        writer_limit = min(384 * 1024**2, int(budget * .05)) if budget and self._memory_delivery() else 0
        self._page_writer.configure(writer_limit // 3)
        self._base_raw_limit = writer_limit - self._page_writer.limit
        self._raw_writer.configure(self._base_raw_limit)
        if enabled and self._deferred is None:
            from .deferred_frames import DeferredFrames
            self._deferred = DeferredFrames()
        # Reserve room for full frames without shrinking the compositor cache.
        # Both reservations are deducted from the worker and idle codec budgets.
        if enabled:
            pixel_limit //= 2
        self._deferred_limit = min(1024**3, int(budget * .10)) if enabled and budget else 0
        if self._deferred is not None:
            with self._cache_guard:
                if self._deferred.configure(self._deferred_limit):
                    # Pending dependency futures may already report completion.
                    # Retire their generation before releasing the only pixels.
                    self._invalidate_stitch_cache_locked()
        self._pixel_cache.configure(pixel_limit)
        self._decoder_bank.configure(min(1024 * 1024**2, int(budget * .20)) if budget else 64 * 1024**2)
        self._decoder_bank.idle_policy = self._decoder_idle_allowance if budget else None
        maintenance = getattr(self, '_maintenance_executor', None)
        if maintenance is not None and not getattr(self, '_closed', False):
            maintenance.submit(self._decoder_bank.trim)

    def _writer_reservation(self):
        return sum(max(writer.limit, writer.bytes) for writer in
                   (getattr(self, '_page_writer', None), getattr(self, '_raw_writer', None)) if writer)

    def _deferred_reservation(self):
        # Retired page readers can temporarily outlive a lower power limit.
        return max(getattr(self, '_deferred_limit', 0), getattr(getattr(self, '_deferred', None), 'bytes', 0))

    def _decoder_idle_allowance(self):
        """Borrow unused working RAM for codec state, reclaiming before decode.

        Admitted paths are already charged by the weighted executor. Count
        them only there, even before their worker enters the decoder lease.
        Full cache windows stay disk backed; retained RAM is codec state.
        """
        group = getattr(self, '_pipeline_workers', None)
        used, covered = 0, set()
        if group is not None:
            used, covered = group.memory_snapshot()
        budget = int(self.shared_config.memory_budget or 0)
        reserve = self._pixel_cache.limit + self._deferred_reservation() + self._writer_reservation() + 64 * 1024**2
        return max(0, budget-reserve-used), covered

    def _raw_queue_limit(self):
        """Allow concurrent large PNG writes without borrowing page or codec slots."""
        cfg = self.shared_config
        base = self._base_raw_limit
        if (not base or not cfg.video_mode or cfg.power_mode < 3 or cfg.parallel_to_sequential
                or len(cfg.real_video_path) < 2 or getattr(cfg, 'video_defer_original_frames', False)
                or cache_extension(cfg) != 'png' or not self._decoder_bank.available):
            return base
        # Charge RGB, encoder scratch, output and up to a quarter-size preview
        # (by area). submit() still checks actual plane strides and preview sizes.
        pixels = max(w * h for w, h in self.source_dimensions())
        if pixels < 3840 * 2160:
            return base
        lanes = min(len(cfg.real_video_path), self._raw_writer.default_workers, cfg.thread // 3)
        if lanes < 2:
            return base
        # Leave a short backlog for uneven decode times. The planner deducts
        # this reservation before admitting work, including during a downshift.
        target = (lanes + lanes // 2) * (16 * pixels + 65536)
        return max(base, min(target, int(cfg.memory_budget * .12), 900 * 1024**2))

    def _initialize_thread_pools(self):
        group = getattr(self, '_pipeline_workers', None)
        if group is None:
            group = self._pipeline_workers = PipelineWorkers(self._extract_threads, self._stitch_threads)
            self.executor, self.stitch_executor = group.stages
        self._raw_writer.configure(self._raw_queue_limit())
        output, inputs = self._estimated_stitch_pixels()
        group.configure(self._extract_threads, self._stitch_threads, self._planning_memory_budget(),
                        (self._decoder_working_set(), max(64 * 1024**2, 16*output + 9*inputs)),
                        total_budget=self._admission_limit())
        self._publish_thread_allocation()

    def _raw_writer_budget(self, indices, budget):
        """Share CPU slots with immediate PNG compression on oversubscribed grids."""
        cfg = self.shared_config
        writer = self._raw_writer
        normal = writer.default_workers
        if (not cfg.video_mode or len(indices) <= budget or cfg.parallel_to_sequential or cfg.power_mode < 3
                or cfg.count_per_action != 1 or getattr(cfg, 'video_defer_original_frames', False)
                or cache_extension(cfg) != 'png' or not self._decoder_bank.available):
            return normal
        sizes = self.source_dimensions()
        if not sizes or any(w <= 0 or h <= 0 for w, h in sizes):
            return normal
        pixels = max(w * h for w, h in sizes)
        # The planner runs before it installs the first window token. Size
        # the pool now, while it is still idle, even for a cold selection.
        if not self._supports_raw_handoff(cfg, pixels):
            return normal
        # Pixel consumers can present without waiting for an encoded page.
        # With the slower fallback encoder, taking slots away from their
        # producers made the last tile arrive later on mixed-resolution grids.
        if (getattr(self._ui(), 'frame_output', None) == 'pixels'
                and (cache_png_level(cfg) != 1 or isal_zlib is None)):
            return normal
        # Include the RGB plane and leave at least half the CPU slots for
        # extraction and composition. submit() still charges the actual buffers.
        affordable = writer.limit // (15 * pixels + 65536)
        return max(normal, min(2 * normal, budget // 2, affordable))

    def _admission_limit(self):
        cfg = self.shared_config
        indices, _ = self._playback_video_indices()
        budget = max(2, int(cfg.thread))
        workers = self._raw_writer.resize_if_idle(self._raw_writer_budget(indices, budget))
        if workers > self._raw_writer.default_workers:
            budget = max(2, budget - workers)
        # Single-video native decode parallelism is already tuned separately.
        # Probe only producer concurrency; never change playback timing here.
        return self._admission_optimizer.configure(
            # Never compare total-concurrency trials across different stage
            # reservations: that changes the experiment and invalidates its
            # incumbent. Stage tuning settles before total-cap probing resumes.
            budget, (self._pacing_context(), tuple(indices),
                     self._extract_threads, self._stitch_threads),
            enabled=cfg.video_mode and cfg.power_mode >= 3 and len(indices) >= 2 and budget >= 4,
            warmup=max(8, 2*int(cfg.cache_num)*int(cfg.cache_multiplier)+1))

    def _maybe_tune_admission(self):
        cfg = self.shared_config
        if not cfg.video_mode or not cfg.is_playing:
            return
        limit = self._admission_limit()
        with self._cache_guard:
            produced = self._produced_pages
        manual = getattr(cfg, 'manual_interval', None)
        changed = self._admission_optimizer.observe(
            time.perf_counter(), produced, self._compute_buffer_depth(),
            target_buffer=max(1, int(cfg.cache_num)),
            manual_limited=manual is not None and cfg.interval <= max(.001,manual)*1.05)
        # A busy writer can defer a pool change until a later presentation.
        # Reconcile its CPU reservation even during the tuner's warmup.
        if changed is not None or limit != self._pipeline_workers.total_budget:
            self._initialize_thread_pools()

    def _publish_thread_allocation(self):
        allocation = dict(
            budget=max(2, int(self.shared_config.thread)),
            extract=self._extract_threads, stitch=self._stitch_threads)
        if allocation == getattr(self.shared_config, 'thread_allocation', None):
            return
        self.shared_config.thread_allocation = allocation
        if self.shared_config.video_mode:
            self._notify_owner('video_allocation_changed')
        if getattr(self.shared_config, 'debug_thread', False):
            print(f"[ThreadAllocation] {self.shared_config.thread_allocation}")

    def playback_changed(self, playing):
        """Reset timing at the playback boundary and admit work for the new state."""
        self.perf_monitor.reset_render_clock()
        self.perf_monitor.render_history.clear()
        if playing:
            # A preceding seek may include codec startup and user idle time.
            self._playback_pacer.reset()
        self.update_cache()
        if playing:
            self._admission_limit()
            self._admission_optimizer.restart_observation()
            self._initialize_thread_pools()
            self._maybe_evaluate_performance(force=True)

    def release_sources(self):
        """Retire this selection's workers and frame references on a media switch."""
        cfg = self.shared_config
        with self._cache_guard:
            for future in tuple(self._pending_extract.values()):
                future.cancel()
            self._pending_extract.clear()
            self._pending_stitch_async = 0
            self._last_batch = None
            self._meta_cache.clear()
            self._video_dimensions.clear()
            self._fast_seek_paths.clear()
            cfg.real_video_path = []
            cfg.video_path = []
            cfg.video_num_list = []
            cfg.video_fps_list = []
            cfg.batch_idx = 0
            cfg.current_video_index = 0
            cfg.video_last_message = ""
            cfg.interval_recommend = None
            self._invalidate_stitch_cache_locked()
            # The idle policy can lend additional RAM even at a zero limit.
            # A new selection must never inherit an open codec or a disabled path.
            retired = self._decoder_bank
            self._decoder_bank = DecoderBank(retired.limit)
            self._decoder_bank.idle_policy = retired.idle_policy
            self._maintenance_executor.submit(retired.close)

    def _reset_for_new_selection(self):
        with self._cache_guard:
            self._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
            self._optimizer_seen = {}
            self._pending_thread_plan = None
            self._window_token = None
            self._retire_writes()
            self._render_snapshot = None
            self._batch_render_states.clear()
            self._display_serial += 1
            self._window_generation = getattr(self, "_window_generation", 0) + 1
            self._raw_windows = {}
            self._raw_ready_batches = set()
            self._deferred_versions.clear()
            if self._deferred is not None:
                self._deferred.prune(set())
            self._stitch_window = (0, -1)
            for future in list(self._window_stitches.values()):
                future.cancel()
        monitor = getattr(self, "perf_monitor", None)
        if monitor is not None:
            self.perf_monitor = PerformanceMonitor(monitor.eval_batch_window, monitor.eval_time_window)
        else:
            self.perf_monitor = PerformanceMonitor()

        base_count = 1
        self.shared_config.cache_img = []
        self.shared_config.batch_idx = 0
        self.shared_config.interval_recommend = None
        self.shared_config.count_per_action = base_count
        self.shared_config.video_last_message = ""

        self._last_batch = None
        self._meta_cache.clear()
        self._video_dimensions.clear()
        self._fast_seek_paths.clear()
        # 新选的视频: 拼接上下文重新开始, 不再沿用上一批视频的指纹
        self._cache_context = None
        self._cache_context_initialized = False

        with self._cache_guard:
            for fut in list(self._pending_extract.values()):
                fut.cancel()
            self._pending_extract.clear()
            self._pending_stitch_async = 0

        self.perf_monitor.reset_render_clock()
        self._initialize_thread_pools()

        if hasattr(self, "ImgManager") and self.ImgManager:
            try:
                self.ImgManager.set_action_count(0)
            except Exception:
                pass
            if hasattr(self.ImgManager, "set_count_per_action"):
                try:
                    self.ImgManager.set_count_per_action(base_count)
                except Exception:
                    pass
            if hasattr(self.ImgManager, "flist"):
                self.ImgManager.flist = []
            if hasattr(self.ImgManager, "_flist_groups"):
                self.ImgManager._flist_groups = None

    def _apply_thread_plan(self, extract_threads, stitch_threads):
        with self._cache_guard:
            self._apply_thread_plan_locked(extract_threads, stitch_threads)

    def _apply_thread_plan_locked(self, extract_threads, stitch_threads):
        total_budget = max(2, int(getattr(self.shared_config, "thread", 2) or 2))
        extract_threads = max(1, int(extract_threads))
        stitch_threads = max(1, int(stitch_threads))
        snapshot=getattr(self,'_render_snapshot',None)
        if snapshot is not None:
            params=snapshot[0].layout_params
            processing=len(params)>38 and (snapshot[2] or params[38])
            if processing and total_budget>=3 and stitch_threads<2 and extract_threads>1:
                extract_threads-=1;stitch_threads+=1
        memory = getattr(self.shared_config, 'memory_budget', None)
        if memory is not None:
            extract_threads = min(extract_threads, self._extract_memory_limit())
            stitch_threads = min(stitch_threads, self._stitch_thread_limit(stitch_threads, extract_threads))
        if extract_threads + stitch_threads > total_budget:
            overflow = extract_threads + stitch_threads - total_budget
            # Prioritize reclamation from threads with a higher count
            if extract_threads >= stitch_threads:
                extract_threads = max(1, extract_threads - overflow)
            else:
                stitch_threads = max(1, stitch_threads - overflow)
        # If the budget is still exceeded, implement further mandatory cuts (in extreme cases)
        if extract_threads + stitch_threads > total_budget:
            stitch_threads = max(1, total_budget - extract_threads)
            if extract_threads + stitch_threads > total_budget:
                extract_threads = max(1, total_budget - stitch_threads)

        if extract_threads == self._extract_threads and stitch_threads == self._stitch_threads:
            # Equal stage reservations do not imply an unchanged global CPU,
            # memory or admission-search budget after a power-mode switch.
            self._initialize_thread_pools()
            return

        previous = (self._extract_threads, self._stitch_threads)
        self._extract_threads = extract_threads
        self._stitch_threads = stitch_threads
        self._initialize_thread_pools()
        self._last_thread_resize = time.perf_counter()
        allocator = getattr(self, '_thread_allocator', None)
        if allocator is not None:
            allocator.applied(previous, (extract_threads, stitch_threads))
        self._success_streak = 0
        self._failure_streak = 0

    def _enforce_thread_budget(self):
        total_budget = max(2, int(getattr(self.shared_config, "thread", 2) or 2))
        self._total_threads = total_budget
        extract_threads, stitch_threads = self._extract_threads, self._stitch_threads
        current_total = extract_threads + stitch_threads

        if current_total > total_budget:
            # Due to budget cuts, we need to reduce the number of threads.
            excess = current_total - total_budget
            if extract_threads > stitch_threads:
                extract_threads = max(1, extract_threads - excess)
            else:
                stitch_threads = max(1, stitch_threads - excess)
        elif current_total < total_budget:
            # Increase the budget, prioritizing the addition of frame-splitting threads
            available = total_budget - current_total
            extract_threads += available

        if getattr(self.shared_config, 'memory_budget', None) is not None:
            # Seed a joint feasible plan, rather than giving all new lanes to
            # decoders and clipping composition to one afterwards.
            indices, total = self._playback_video_indices()
            parallel_sources = (not bool(getattr(self.shared_config, 'parallel_to_sequential', False))
                                and len(indices) > 1)
            costs = self.perf_monitor.stage_costs(indices)
            if costs is not None:
                work = costs[:2]
            else:
                source_count = max(1, len(indices))
                batch_size = max(1, int(self.shared_config.count_per_action))
                # Before measurements exist, reserve enough stitch capacity to
                # overlap mosaic work with independent source decoding.
                work = (source_count * batch_size,
                        float(source_count * batch_size))
            output, inputs = self._estimated_stitch_pixels()
            composition = max(64 * 1024 ** 2, 16 * output + 9 * inputs)
            span = min(max(1, total), 2 * self.shared_config.cache_num * self.shared_config.cache_multiplier + 1)
            extract_cap = self._extract_slot_cap(indices, total_budget)
            if parallel_sources:
                extract_cap = self.perf_monitor.source_parallelism(indices, extract_cap)
            plan = optimize_thread_allocation(total_budget, *work, 0.0,
                max_extract_tasks=extract_cap,
                max_stitch_tasks=span, current=(self._extract_threads, self._stitch_threads),
                prefer_capacity=True, memory_budget=self._planning_memory_budget(),
                extract_memory=self._decoder_working_set(), stitch_memory=composition)
            extract_threads, stitch_threads = plan.extract, plan.stitch

        if (extract_threads, stitch_threads) == (self._extract_threads, self._stitch_threads):
            self._apply_thread_plan(extract_threads, stitch_threads)
            return
        busy = bool(self._pending_extract or self._window_stitches or self.cache_update_pending())
        if busy and getattr(self, '_cache_executor', None) is not None:
            self._request_thread_plan(extract_threads, stitch_threads)
        else:
            self._apply_thread_plan(extract_threads, stitch_threads)

    def _request_thread_plan(self, extract, stitch):
        # Existing tasks retain their permits until finished. New admissions
        # immediately follow the new stage quotas and shared total budget.
        # There is no cancel/drain/rebuild barrier on the cache coordinator.
        with self._cache_guard:
            if getattr(self, '_closed', False):
                return
            self._pending_thread_plan = None
            self._rebalance_queued = False
            self._apply_thread_plan(extract, stitch)
            self._cooldown_deadline = time.perf_counter() + 2.0

    def _rebalance_thread_pools(self):
        # Compatibility with old queued coordinator callbacks.
        self._pending_thread_plan = None
        self._rebalance_queued = False

    def _apply_interval_recommendation(self, recommended, reschedule=True):
        try:
            if not math.isfinite(recommended):
                return
            recommended = max(.001, recommended)
            manual = getattr(self.shared_config, 'manual_interval', None)
            if manual is not None:
                recommended = max(recommended, manual)
            current = float(getattr(self.shared_config, "interval", recommended) or recommended)
            if abs(current - recommended) < 1e-9:
                return
            self.shared_config.interval = recommended
            self._notify_owner('playback_interval_changed', recommended, reschedule)
        except Exception as exc:
            pass

    def _compute_buffer_depth(self):
        cache = getattr(self.shared_config, "cache_img", [])
        pending = getattr(self, "_pending_pages", {})
        if not cache and not pending:
            return 0
        current = int(getattr(self.shared_config, "batch_idx", 0))
        depth = 0
        direction = 1 if int(getattr(self.shared_config, 'play_direction', 1)) >= 0 else -1
        idx = current + direction
        while idx >= 0 and (idx in pending or (idx < len(cache) and cache[idx])):
            depth += 1
            idx += direction
        return depth

    def _record_buffer_depth(self):
        depth = self._compute_buffer_depth()
        self.perf_monitor.record_buffer_depth(depth)

    @staticmethod
    def _video_batch_sources(batch, cfg):
        return raw_dependencies(cfg.video_num_list, cfg.count_per_action, batch,
                                cfg.parallel_to_sequential)

    def _raw_buffer_inventory(self, stitched_depth):
        """Unused raw pages AFTER the contiguous PNG frontier; state-only on GUI."""
        if not hasattr(self, '_raw_ready_batches'):
            return None
        cfg = self.shared_config
        current = int(cfg.batch_idx)
        direction = 1 if int(cfg.play_direction) >= 0 else -1
        with self._cache_guard:
            lo, hi = self._stitch_window
            if not lo <= current <= hi:
                return None
            ready = set(self._raw_ready_batches)
        capacity = hi - current if direction > 0 else current - lo
        raw_capacity = max(0, capacity - stitched_depth)
        raw = 0
        for distance in range(stitched_depth + 1, capacity + 1):
            batch = current + direction * distance
            sources = self._video_batch_sources(batch, cfg)
            if not sources or not all(source in ready for source in sources):
                break
            raw += 1
        return raw, raw_capacity, capacity

    def _mark_raw_batch_ready(self, vid, local, token, ready):
        with self._cache_guard:
            if token != self._window_token:
                return
            k = max(1, int(self.shared_config.count_per_action))
            start, end = self._batch_range(int(self.shared_config.video_num_list[vid]), k, local)
            lo, hi = self._raw_windows.get(vid, (0, 0))
            ready = (ready and lo <= start and end < hi
                     and not self._raw_error(vid, local))
            if ready:
                self._raw_ready_batches.add((vid, local))
            else:
                self._raw_ready_batches.discard((vid, local))

    def _mark_batch_processed(self):
        self.perf_monitor.mark_processed_batch()
        self._record_buffer_depth()
        self._maybe_tune_admission()
        self._maybe_evaluate_performance()
        self._refresh_playback_interval()

    def _pacing_context(self, token=None, config=None):
        config = self.shared_config if config is None else config
        return (self._window_token if token is None else token,
                1 if int(config.play_direction) >= 0 else -1)

    def _next_stitch_eta(self, batch, now):
        """Estimate the first missing PNG using in-memory queue/dependency state."""
        with self._cache_guard:
            target = self._window_stitches.get((self._window_token, batch))
            if target is None:
                return None
            current = int(self.shared_config.batch_idx)
            low, high = sorted((current, batch))
            # Queued pages beyond the first hole have lower priority. Already
            # running work still occupies slots until it releases them.
            stitched = [f for (_, page), f in self._window_stitches.items()
                        if (low <= page <= high or getattr(f, 'video_timing', {}).get('started_at') is not None)
                        and not f.done()]
            parents = {getattr(dep, 'video_parent', dep) for f in stitched
                       for dep in getattr(f, 'video_dependencies', ())}
            raw = [f for f in dict.fromkeys(self._pending_extract.values())
                   if (f in parents or getattr(f, 'video_timing', {}).get('started_at') is not None)
                   and not f.done()]
        raw_default, stitch_default, _ = self.perf_monitor.buffer_latencies()
        pacer = getattr(self, '_playback_pacer', None)
        resumed = pacer.timing_floor(now) if pacer is not None else None
        def active_start(stamp):
            return max(stamp, resumed) if stamp is not None and resumed is not None else stamp
        def describe(future, default):
            timing = dict(getattr(future, 'video_timing', {}))
            return ProductionJob(future, timing.get('queued_at', now), active_start(timing.get('started_at')),
                timing.get('expected_seconds') or max(.001, default),
                tuple(getattr(future, 'video_dependencies', ())))
        inputs = completion_estimates([describe(f, raw_default) for f in raw], self._extract_threads, now)
        # One extraction job can publish many pages incrementally. A page
        # must not inherit the ETA of the ENTIRE outer-window job.
        for future in stitched:
            for dependency in getattr(future, 'video_dependencies', ()):
                parent = getattr(dependency, 'video_parent', dependency)
                if dependency.done():
                    inputs[dependency] = 0.
                    continue
                timing = dict(getattr(parent, 'video_timing', {}))
                period = timing.get('page_period')
                local = getattr(dependency, 'video_local_batch', None)
                if period is not None and local is not None:
                    pages = max(1, local-timing['page_ready_local'])
                    job = ProductionJob(dependency, now, active_start(timing['page_ready_at']), pages*period)
                    inputs[dependency] = completion_estimates([job], 1, now)[dependency]
                else:
                    finish = inputs.get(parent, 0.)
                    first = timing.get('first_local')
                    if first is not None and local is not None:
                        # A queued run has to wait for its worker, but its first
                        # page does not wait for the remaining frames in the run.
                        pages = timing['last_local'] - first + 1
                        tail = max(0, timing['last_local'] - local)
                        duration = timing.get('expected_seconds') or raw_default
                        # Keep queue delay intact and retain a positive ETA
                        # when an active decoder is late producing its first page.
                        finish -= min(finish, duration) * tail / pages
                    inputs[dependency] = finish
        snapshot=getattr(self,'_render_snapshot',None)
        params=snapshot[0].layout_params if snapshot is not None else ()
        supply=pacer.supply_period(now) if pacer is not None else None
        if (len(params)>38 and supply is not None and (params[32] or params[38]
                or getattr(snapshot[0], '_custom_algorithm_registry', None) is not None
                and getattr(getattr(self._ui(), 'image_pipeline', None), 'processing', None) is not None)):
            # Parent wall time includes algorithm/device/permit waits. Treating
            # it as a fresh CPU duration for every parent double-counted those
            # waits. Forecast multi-stage output from measured completions.
            cfg=self.shared_config;direction=1 if int(cfg.play_direction)>=0 else -1
            with self._cache_guard:
                rank=sum(0<direction*(getattr(f,'video_batch',batch)-int(cfg.batch_idx))<=direction*(batch-int(cfg.batch_idx))
                         and not self._page_ready(getattr(f,'video_batch',batch)) for f in stitched)
            raw_eta=max((inputs.get(dep,0.) for dep in getattr(target,'video_dependencies',())),default=0.)
            return max(raw_eta,supply*max(1,rank))
        outputs = completion_estimates([describe(f, stitch_default) for f in stitched], self._stitch_threads, now, inputs)
        return outputs.get(target)

    def _refresh_playback_interval(self, model_period=None, reschedule=True, *, polling=False):
        cfg = self.shared_config
        pacer = getattr(self, '_playback_pacer', None)
        if pacer is None or not cfg.video_mode or not cfg.is_playing:
            return
        now = time.perf_counter()
        # Publication and playback changes still update immediately. Status
        # polling on either frontend can reuse the estimate between updates.
        page = cfg.batch_idx
        if (polling and page == getattr(self, '_pacing_sample_page', None)
                and now - getattr(self, '_pacing_sample_at', 0) < .012):
            return
        self._pacing_sample_at, self._pacing_sample_page = now, page
        if model_period is not None:
            self._pacing_model_period = model_period
        _, total = self._playback_video_indices()
        direction = 1 if int(cfg.play_direction) >= 0 else -1
        remaining = max(0, total - 1 - int(cfg.batch_idx) if direction > 0 else int(cfg.batch_idx))
        depth = min(remaining, self._compute_buffer_depth())
        with self.perf_monitor._lock:
            display = sorted(list(self.perf_monitor.display_history)[-12:])
        display_cost = display[int((len(display)-1)*.75)] if display else .001
        # When stock is healthy, measured completions already describe supply.
        # Queue estimates include whole extraction runs and can make a distant
        # missing page throttle every ready page. Recheck as stock is consumed.
        target_depth = max(1, int(cfg.cache_num))
        measured_period = pacer.supply_period()
        throughput_first = (cfg.power_mode == 4 and cfg.manual_interval is not None
                            and cfg.manual_interval <= max(.005, measured_period or 0.))
        eta = None
        # A ready page and observed supply at the requested pace are stronger
        # evidence than a coarse estimate for a more distant queue dependency.
        # An actual stall still raises the active supply estimate below.
        needs_deadline_guard = measured_period is None or measured_period > max(cfg.manual_interval or 0., display_cost)
        if (remaining > depth and 0 < depth <= (target_depth + 1) // 2
                and needs_deadline_guard and not throughput_first):
            eta = self._next_stitch_eta(int(cfg.batch_idx) + direction * (depth + 1), now)
        fallback = self._pacing_model_period or max(display_cost,
            self.perf_monitor.service_estimates() / max(1, self._stitch_threads))
        with self._cache_guard:
            producing=bool(self._pending_extract) or bool(getattr(self,'_pending_stitch_async',0))
        interval, details = pacer.recommend(self._pacing_context(), now, depth,
            target_depth, remaining, cfg.manual_interval, display_cost, fallback, eta,
            # Only a low but nonempty buffer needs the unfinished refill's
            # speculative penalty. With enough ready pages, use measured
            # supply. With no ready pages, let the producer wake presentation.
            production_active=producing and 0 < depth < target_depth and not throughput_first)
        # Keep fractional frame periods for both clocks. Only round the
        # text shown in the editor, never the scheduling deadline.
        cfg.interval_recommend = max(.001, interval)
        cfg.interval_prediction = details
        self._apply_interval_recommendation(cfg.interval_recommend, reschedule=reschedule)

    def _playback_video_indices(self):
        cfg = self.shared_config
        total = page_count(cfg.video_num_list, cfg.count_per_action, cfg.parallel_to_sequential)
        segments = page_segments(cfg.video_num_list, cfg.count_per_action,
                                 int(cfg.batch_idx), cfg.parallel_to_sequential)
        return list(dict.fromkeys(video for video, _, _ in segments)), total

    def _decoder_working_set(self):
        dimensions = getattr(self, '_video_dimensions', {})
        pixels = max((int(w) * int(h) for w, h in dimensions.values()), default=1920 * 1080)
        base = max(64 * 1024**2, pixels * 32)
        cfg = self.shared_config
        budget = getattr(cfg, 'memory_budget', None)
        paths = getattr(cfg, 'real_video_path', ())
        if (budget and len(paths) > 1 and not cfg.parallel_to_sequential
                and len(paths) * base > budget and self._decoder_bank.available):
            # Under codec churn, the outgoing picture and the new conversion
            # surface can coexist. Charge the two surfaces to each active lane.
            # One large source in a mixed grid need not force that policy.
            resident = 0
            for path in paths:
                width, height = dimensions.get(str(path), (1920, 1080))
                resident += max(8 * 1024**2, int(width) * int(height) * 32)
                if resident > budget:
                    return base + pixels * 8
        return base

    def _extract_slot_cap(self, indices, budget):
        # Native jobs use weighted CPU permits, including frame preparation.
        # The old per-video task cap incorrectly capped a single codec at five
        # CPU slots even when most composition slots had nothing ready to do.
        if getattr(getattr(self, '_decoder_bank', None), 'available', False):
            return max(1, int(budget)-1)
        return max(1, len(indices)) * (5 if self.shared_config.cache_multiplier > 1 else 3)

    def _planning_memory_budget(self):
        memory = getattr(self.shared_config, 'memory_budget', None)
        if memory is None:
            return None
        available = available_memory_bytes()
        # The bank already reclaims idle codecs against the shared budget.
        # Leave room for codecs being opened or retired concurrently, without
        # making every active decode lane pay for the entire idle reservation.
        pixels = getattr(getattr(self, '_pixel_cache', None), 'limit', 0)
        bank = getattr(self, '_decoder_bank', None)
        idle_reserve = getattr(bank, 'limit', 0)
        if getattr(bank, 'idle_policy', None) is not None:
            idle_reserve = min(idle_reserve, 2 * self._decoder_working_set())
        pixels += self._deferred_reservation() + self._writer_reservation()
        memory = max(1, memory - pixels - idle_reserve)
        if available is None:
            return memory
        # This is a TOTAL working-set limit, not an additional allocation.
        # Counting only free RAM makes a warm pipeline reduce its own budget.
        # Idle codec RAM is reclaimable before leasing the next decoder.
        group = getattr(self, '_pipeline_workers', None)
        active = 0
        if group is not None:
            active, _ = group.memory_snapshot()
        idle = getattr(getattr(self, '_decoder_bank', None), 'idle_bytes', 0)
        return min(memory, int((available+active+idle) * .9))

    def _extract_memory_limit(self):
        memory = self._planning_memory_budget()
        if memory is None:
            return max(1, int(self.shared_config.thread) - 1)
        output, inputs = self._estimated_stitch_pixels()
        # Reserve a full composition before decoder lanes, including a dense
        # layout's decoded inputs, rather than reserving only a fixed 64 MiB.
        composition = max(64 * 1024 ** 2, 16 * output + 9 * inputs)
        return max(1, (memory - composition) // self._decoder_working_set())

    def _estimated_stitch_pixels(self):
        size = getattr(self, '_presented_size', None)
        dimensions = getattr(self, '_video_dimensions', {})
        areas = [int(dimensions.get(str(path), (0, 0))[0]) * int(dimensions.get(str(path), (0, 0))[1])
                 for path in self.shared_config.real_video_path]
        pixels = sum(areas) * max(1, int(self.shared_config.count_per_action))
        snapshot = getattr(self, '_render_snapshot', None)
        lazy = snapshot is not None and not snapshot[2] and not (len(snapshot[0].layout_params)>38 and snapshot[0].layout_params[38])
        valid_size = size is not None and len(size) == 2 and min(size) > 0
        output = int(size[0])*int(size[1]) if valid_size else pixels
        if lazy:
            # [-1,-1] is the initial GUI placeholder, NOT a one-pixel canvas.
            # A previous layout's measured size is also not evidence for the
            # new layout. Use geometry until a page from THIS context paints.
            pixels = max(areas, default=0)
            same_layout = (getattr(self, '_presented_token', None) is not None
                           and self._presented_token == self._window_token)
            if not valid_size or not same_layout:
                params = snapshot[0].layout_params
                resolution = params[6]
                slots = max(1, len(areas)*int(self.shared_config.count_per_action))
                grid_slots = 1
                for grid in params[:3]:
                    if isinstance(grid,(list,tuple)) and len(grid)==2:
                        grid_slots *= max(1,int(grid[0]))*max(1,int(grid[1]))
                slots = max(slots,grid_slots)
                if len(params) > 39 and params[38]:
                    rows, cols = map(int, params[39].split(','))
                    slots *= max(1,rows)*max(1,cols)
                known=[dimensions[str(path)] for path in self.shared_config.real_video_path if str(path) in dimensions]
                if known and len(resolution)==2:
                    # Canvas memory depends on DISPLAY geometry. Treating
                    # automatic resolution as full-size tiles ignored scale
                    # and could reserve gigabytes for a small preview, forcing
                    # every power mode down to a single stitch lane.
                    width=max(value[0] for value in known)
                    height=max(value[1] for value in known)
                    if min(resolution)>0:width,height=resolution
                    elif resolution[0]>0:height=height*resolution[0]/min(value[0] for value in known);width=resolution[0]
                    elif resolution[1]>0:width=width*resolution[1]/min(value[1] for value in known);height=resolution[1]
                    scale=params[4] if len(params)>4 and params[4] is not None else (1,1)
                    gap=max([0]+[float(value) for value in params[3]]) if params[3] is not None else 0
                    title=params[17] if len(params)>17 else None
                    extra=2*float(title[8]) if title is not None and title[1] else 0
                    width=max(1,width*scale[0])+2*gap
                    height=max(1,height*scale[1])+2*gap+extra
                    if (len(params)>30 and not snapshot[1] and params[16]
                            and params[2][1]==1 and not params[30]):
                        # A vertical unit without boxes has one full image plus
                        # its title. Empty magnifier cells have zero height.
                        cells = max(1, math.prod(params[0])*math.prod(params[1]))
                        output = math.ceil(width*height*cells)
                    else:
                        output=math.ceil(width*height*slots*4)
                else:
                    output = max(areas,default=0)*slots*4
        return output, pixels or output

    def _stitch_thread_limit(self, maximum, extract_threads=None):
        output, pixels = self._estimated_stitch_pixels()
        memory = self._planning_memory_budget()
        available = available_memory_bytes()
        if memory is not None:
            memory = max(1, memory - (extract_threads or self._extract_threads) * self._decoder_working_set())
            available = memory * 2
        return stitch_memory_limit(output, pixels or output, available, maximum)

    def _four_stage_proposal(self,extract_work,budget,extract_cap,priority):
        snapshot=getattr(self,'_render_snapshot',None)
        if snapshot is None or not (snapshot[0].layout_params[32] or snapshot[0].layout_params[38]):return None
        owner=self._ui()
        processing=getattr(getattr(owner,'image_pipeline',None),'processing',None)
        if processing is None:return None
        model=processing.budget.model_snapshot()
        caps=model['caps']
        if caps is None:return None
        required=[stage for stage in range(3) if caps[stage]>0]
        if not all(stage in model['work'] for stage in required):return None
        # Buffer feedback changes urgency, never the user playback interval.
        raw_weight=2. if priority=='raw' else 1.
        downstream_weight=2. if priority=='stitch' else 1.
        cfg=self.shared_config
        streams=1 if cfg.parallel_to_sequential else max(1,len(cfg.real_video_path))
        native_slots=max(1,self._extract_threads//streams) if self._decoder_bank.available else 1
        work=[max(1e-9,extract_work)*native_slots*raw_weight]+[model['work'].get(stage,0.)*downstream_weight for stage in range(3)]
        memory=[self._decoder_working_set()]+[model['memory'].get(stage,0) for stage in range(3)]
        plan=allocate_stages(budget,work,[extract_cap]+list(caps),memory,self._planning_memory_budget())
        if plan.reason!='minimax' or not plan.targets[0] or not sum(plan.targets[1:]):return None
        processing.budget.set_target_capacity(sum(plan.targets[1:]))
        self.shared_config.stage_allocation_target=dict(zip(('decode','process','stitch','compose'),plan.targets))
        return ThreadAllocation(plan.targets[0],sum(plan.targets[1:]),plan.period,'four-stage')

    def _maybe_evaluate_performance(self, force=False):
        """Seek the fastest measured pipeline rate, excluding pacing/wait time."""
        cfg = self.shared_config
        monitor = self.perf_monitor
        if not cfg.video_mode or not cfg.is_playing:
            return
        depth = self._compute_buffer_depth()
        inner = max(1, int(cfg.cache_num))
        play_direction = 1 if int(cfg.play_direction) >= 0 else -1
        current_page = int(cfg.batch_idx)
        # Measure the next refill, allowing at least one wave of stitches.
        # A large speculative backlog is not a near-term supply shortage.
        horizon = depth + max(inner * 2, self._stitch_threads + 1)
        with self._cache_guard:
            pressure = [f for f in self._window_stitches.values()
                        if 0 <= (getattr(f, 'video_batch', current_page) - current_page) * play_direction <= horizon
                        and not f.done()]
            extract_backlog = len(set(self._pending_extract.values()))
            ready_pressure = sum(not getattr(f, 'video_waiting_for_extract', False) for f in pressure)
        urgent_pressure = depth < inner and ready_pressure > self._stitch_threads
        inventory = self._raw_buffer_inventory(depth)
        stitched_thresholds = raw_thresholds = None
        priority = None
        if inventory is not None:
            raw_depth, raw_capacity, capacity = inventory
            stitched_thresholds, raw_thresholds = monitor.stage_buffer_levels(
                inner, capacity, raw_capacity, cfg.interval, play_direction)
            previous = getattr(getattr(self, '_thread_allocator', None), 'buffer_priority', None)
            priority = buffer_priority(depth, raw_depth, stitched_thresholds, raw_thresholds, previous)
            urgent_pressure = ((priority == 'stitch' and ready_pressure > self._stitch_threads)
                               or (priority == 'raw' and extract_backlog > self._extract_threads))
        if not force and not urgent_pressure and not monitor.should_evaluate():
            return
        if len(monitor.stitch_history) < (1 if force or urgent_pressure else 3):
            return
        indices, total = self._playback_video_indices()
        direction = 1 if int(cfg.play_direction) >= 0 else -1
        remaining = (total - 1 - int(cfg.batch_idx)) if direction > 0 else int(cfg.batch_idx)
        depth = self._compute_buffer_depth()
        cached = remaining >= 0 and depth >= remaining
        current = (self._extract_threads, self._stitch_threads)
        fresh_costs = monitor.stage_costs(indices, cached=cached, plan=current)
        costs = fresh_costs or monitor.stage_costs(indices, cached=cached)
        if costs is None:
            return
        monitor.mark_evaluated()
        extract_work, stitch_work, display_cost = costs
        budget = max(2, int(cfg.thread))
        extract_threads, stitch_threads = self._extract_threads, self._stitch_threads
        inner = max(1, int(cfg.cache_num))
        multiplier = max(1, int(getattr(cfg, 'cache_multiplier', 1)))
        span = max(1, min(total - 1, int(cfg.batch_idx) + inner * multiplier)
                   - max(0, int(cfg.batch_idx) - inner * multiplier) + 1)
        window = getattr(self, '_stitch_window', (0, -1))
        if window[0] <= int(cfg.batch_idx) <= window[1]:
            span = window[1] - window[0] + 1
        if not cached:
            # Joint solver considers other extraction counts; do not constrain
            # it to RAM left over by the CURRENT, possibly oversized decoder pool.
            span = self._stitch_thread_limit(span, extract_threads=1)
        extract_cap = self._extract_slot_cap(indices, budget)
        extract_cap = min(extract_cap, self._extract_memory_limit())
        if not cfg.parallel_to_sequential:
            extract_cap = monitor.source_parallelism(indices, extract_cap)
        # Configured workers beyond available work/memory do not add capacity.
        model_costs = (extract_work * extract_threads / min(extract_threads, extract_cap),
                       stitch_work * stitch_threads / min(stitch_threads, span), display_cost)

        actual_period = max(model_costs[0] / extract_threads, model_costs[1] / stitch_threads, display_cost)
        if not cached:
            profile = tuple(indices)
            if profile != getattr(self, '_thread_profile', profile):
                self._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
                self._optimizer_seen = {}
            self._thread_profile = profile
            allocator = getattr(self, '_thread_allocator', None)
            if allocator is None:
                allocator = self._thread_allocator = AdaptiveThreadAllocator(throughput_first=True)
            revisions = getattr(monitor, 'plan_revisions', {})
            revision = revisions.get(current, (len(monitor.extract_history), len(monitor.stitch_history)))
            seen = getattr(self, '_optimizer_seen', {})
            stamp = (id(monitor), current, profile)
            usable = fresh_costs is not None or not revisions
            if usable and seen.get(stamp) != revision:
                allocator.observe(current, *model_costs)
                seen[stamp] = revision
                self._optimizer_seen = seen
            output, inputs = self._estimated_stitch_pixels()
            owner = self._ui()
            resource_monitor = getattr(owner, 'resource_monitor', None) if owner is not None else None
            resource_stats = resource_monitor.read_snapshot() if resource_monitor is not None else {}
            cpu_usage = resource_stats.get('cpu')
            cpu_target = min(100., budget / max(1, os.cpu_count() or 1) * 100)
            cpu_headroom = cpu_usage is not None and cpu_usage < cpu_target * .85
            proposal = allocator.recommend(budget, model_costs, current, extract_cap, span,
                                             allow_probe=usable and depth >= min(inner, max(1, remaining)),
                                             extract_backlog=extract_backlog,
                                             stitch_waiting=len(pressure) - ready_pressure, stitch_ready=ready_pressure,
                                             buffer_depth=depth, buffer_target=inner,
                                             memory_budget=self._planning_memory_budget(),
                                             extract_memory=self._decoder_working_set(),
                                             stitch_memory=max(64 * 1024 ** 2, 16 * output + 9 * inputs),
                                             raw_buffer_depth=inventory[0] if inventory is not None else None,
                                             stitched_levels=stitched_thresholds, raw_levels=raw_thresholds,
                                             cpu_headroom=cpu_headroom, power_mode=getattr(cfg, 'power_mode', 2))
            proposal=self._four_stage_proposal(extract_work,budget,extract_cap,priority) or proposal
            self.shared_config.thread_allocation_recommend = {
                'extract': proposal.extract, 'stitch': proposal.stitch,
                'estimated_period': proposal.period, 'reason': proposal.reason,
                'stitch_task_limit': span,
                'raw_buffer': inventory[0] if inventory is not None else None,
                'stitched_buffer': depth,
                'stitched_levels': stitched_thresholds,
                'raw_levels': raw_thresholds,
                'cpu_headroom': cpu_headroom,
            }
            busy = bool(self._pending_extract or self._window_stitches or self.cache_update_pending())
            now = time.perf_counter()
            urgent = proposal.reason in ('downstream-starved', 'ready-backlog', 'upstream-starved', 'capacity',
                                         'stitch-buffer-low', 'raw-buffer-low') or (proposal.reason=='four-stage' and priority in ('raw','stitch'))
            may_apply = usable or proposal.reason in ('downstream-starved', 'ready-backlog',
                                                     'stitch-buffer-low', 'raw-buffer-low', 'ready-capacity', 'four-stage')
            critical = (stitched_thresholds is not None and priority == 'stitch' and depth <= stitched_thresholds.critical
                        or raw_thresholds is not None and priority == 'raw' and inventory[0] <= raw_thresholds.critical)
            stable = (now - getattr(self, '_last_thread_resize', 0.0) >= (.1 if critical else .25) if urgent
                      else now >= self._cooldown_deadline and depth >= min(inner, max(1, remaining)))
            if ((proposal.extract, proposal.stitch) != current and may_apply
                    and getattr(self, '_pending_thread_plan', None) is None
                    and stable):
                if busy:
                    self._request_thread_plan(proposal.extract, proposal.stitch)
                else:
                    self._apply_thread_plan(proposal.extract, proposal.stitch)
                    self._cooldown_deadline = now + 2.0
                    actual_period = max(proposal.period, display_cost)

        if getattr(self, '_playback_pacer', None) is not None:
            self._refresh_playback_interval(actual_period)
            return
        # Compatibility for model-only, headless owners without the live pacer.
        target = max(0.001, math.ceil(actual_period * 1.02 * 1000 - 1e-9) / 1000.0)
        cfg.interval_recommend = target
        # Speed up when production has at least one future frame ready. An empty
        # queue can slow playback, but must not trigger an unverified speed-up.
        if target < float(cfg.interval) and remaining > 0 and depth == 0:
            return
        self._apply_interval_recommendation(target)

    def _debug_video(self, message):
        if getattr(self.shared_config, "debug_video", False):
            print(message)

    def calc_max_extractable_frames_single(self, video_path):
        '''Using FFmpeg to retrieve video information, replacing cv2.VideoCapture'''
        step = self.shared_config.skip_frames + 1
        fps, total = self._get_meta(video_path)
        viewable = max(1, (total + step - 1) // step) if total > 0 else 1
        self.shared_config.video_fps_list.append(fps)
        self.shared_config.video_num_list.append(viewable)

    def probe_selection_metadata(self, paths, skip_frames, workers):
        """Prepare frame counts without changing the active playback configuration."""
        unique = list(dict.fromkeys(paths))
        workers = min(len(unique), 4, max(1, int(workers or 1)))
        def probe(path):
            try:
                return self._get_meta(path), None
            except Exception as error:
                return (0.0, 0), str(error)

        if workers > 1:
            with ThreadPoolExecutor(workers, thread_name_prefix='video-header') as pool:
                metadata = dict(zip(unique, pool.map(probe, unique)))
        else:
            metadata = {path: probe(path) for path in unique}
        step = skip_frames + 1
        return [(fps, 0 if error is not None else max(1, (total + step - 1) // step), error)
                for (fps, total), error in (metadata[path] for path in paths)]

    def _load_selection_metadata(self, paths):
        metadata = self.probe_selection_metadata(paths, self.shared_config.skip_frames, self.shared_config.thread)
        for path, (fps, count, error) in zip(paths, metadata):
            if error is not None:
                self._set_video_status(f"Video meta failed: {Path(path).name}: {error}")
            self.shared_config.video_fps_list.append(fps)
            self.shared_config.video_num_list.append(count)

    def _video_command(self, name):
        return getattr(self, '_video_tools', {}).get(name, name)

    def _video_process_options(self):
        return dict(env=getattr(self, '_video_tools_env', None),
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    def _probe_json(self, args, what="ffprobe"):
        '''Run ffprobe and parse its JSON output.

        ffprobe writes UTF-8. On a Chinese-locale Windows the default text codec
        is cp936(GBK), so letting subprocess decode it raises UnicodeDecodeError
        inside its reader thread, which leaves stdout as None and used to
        surface as a bogus "no video stream found".
        '''
        command = [self._video_command('ffprobe'), "-v", "error", *map(str, args)]
        for attempt in range(2):
            cp = run_video_process(command, capture_output=True, encoding="utf-8",
                                   errors="replace", timeout=15, **self._video_process_options())
            if cp.returncode != 0:
                raise RuntimeError(f"{what} failed (code={cp.returncode}): {(cp.stderr or '').strip()}")
            try:
                return json.loads(cp.stdout or "")
            except json.JSONDecodeError as error:
                # A successful process can still leave incomplete output.
                if attempt:
                    raise RuntimeError(f"{what} json parse failed: {error}") from error

    def _get_meta(self, video_path):
        '''How to get the FPS and total frame count of a video using FFmpeg'''
        if video_path in self._meta_cache:
            return self._meta_cache[video_path]

        # Probe headers only. Counting decoded frames can scan hours of video
        # on the GUI thread when a container does not store nb_frames.
        p = self._decoder_bank.probe_metadata(video_path)
        if p is None:
            p = self._probe_json([
                "-print_format", "json", "-show_streams", "-show_format", str(video_path),
            ], what="ffprobe")

        vs, fps, total = stream_metadata(p)
        self._video_dimensions[str(video_path)] = (int(vs.get('width') or 0), int(vs.get('height') or 0))

        # Seeking by timestamp is reliable for ordinary CFR streams whose
        # reported frame rates and duration agree. Keep uncertain streams on
        # the absolute-frame path below.
        try:
            average_rate = Fraction(vs.get('avg_frame_rate') or '0/1')
            nominal_rate = Fraction(vs.get('r_frame_rate') or '0/1')
            reported_frames = int(vs.get('nb_frames') or 0)
            stream_duration = float(vs.get('duration') or 0)
            stream_start = float(vs.get('start_time') or 0)
            self._fast_seek_paths[str(video_path)] = (
                average_rate > 0
                and average_rate == nominal_rate
                and reported_frames > 0
                and stream_duration > 0
                and abs(stream_start) < 0.001
                and abs(reported_frames / fps - stream_duration) <= max(0.1, 2 / fps)
            )
        except (TypeError, ValueError, ZeroDivisionError):
            self._fast_seek_paths[str(video_path)] = False

        self._meta_cache[video_path] = (fps, total)
        return self._meta_cache[video_path]

    def init_video_frame_cache(self):
        # Publish invalidation before deleting names used by the old recipe.
        # Old readers report cancellation rather than a new-layout failure.
        with self._cache_guard:
            self._window_token=None
            self._retire_writes()
            self._window_generation=getattr(self,'_window_generation',0)+1
        with self._cache_io_lock:
            return self._init_video_frame_cache_locked()

    def video_frame_directories(self, paths):
        return [str(MediaLayout(self.cache_dir).frames(name)) for name in video_source_names(paths)]

    def _init_video_frame_cache_locked(self):
        """Initialize source directories and discard frames from the previous selection."""
        output_list = self.video_frame_directories(self.shared_config.real_video_path)
        # A short sharing violation can outlive the previous decoder. Bound
        # the total retry delay across all sources, even on a large selection.
        retries = 3
        for directory in output_list:
            out_dir = Path(directory)
            if not out_dir.is_dir():continue
            for path in out_dir.iterdir():
                temporary = path.name.startswith("__tmp_")
                if not temporary and path.suffix.lower() not in (".jpeg", ".png"):
                    continue
                if path.is_dir():
                    continue
                while True:
                    try:
                        path.unlink(missing_ok=True)
                        break
                    except OSError as error:
                        if temporary:
                            self._debug_video(f"[CacheDir] cleanup failed {path}: {error}")
                            break
                        # Different inputs can reuse the same stem. A leftover
                        # nonempty file would be accepted as a decoded frame.
                        if not isinstance(error, PermissionError) or not retries:
                            raise
                        retries -= 1
                        time.sleep(.02)
        self.shared_config.video_path = output_list

    def update_thread_count(self, frame_num=-1):
        '''
        Adjust the thread budget so extract/stitch threads do not exceed user settings.
        '''
        try:
            new_total = max(2, int(getattr(self.shared_config, "thread", 2) or 2))
        except Exception:
            new_total = 2
        self._total_threads = new_total
        self._enforce_thread_budget()

        # Immediately print the new thread allocation
        if getattr(self.shared_config, "debug_thread", False):
            print(f"[ThreadUpdate] total_budget={self._total_threads}, extract={self._extract_threads}, stitch={self._stitch_threads}")

    def update_cache(self):
        """Capture GUI inputs and coalesce requests; never scan files on the GUI."""
        if (getattr(self, '_closed', False) or not self.shared_config.video_mode
                or not self.shared_config.video_path):
            return
        self._cache_context_changed()
        capture = getattr(self, "_capture", None)
        if capture is not None and not capture(self):
            return
        config = copy.copy(self.shared_config)
        for name in ('video_path', 'real_video_path', 'video_num_list', 'video_fps_list'):
            setattr(config, name, tuple(getattr(config, name)))
        self._enqueue_cache_config(config)

    def _enqueue_cache_config(self, config, only_if_empty=False):
        """Worker-safe rescheduling after queued work yields to a new plan."""
        with self._cache_request_lock:
            if only_if_empty and self._cache_request is not None:
                return
            self._cache_request_serial += 1
            self._cache_request = (self._cache_request_serial, config,
                                   getattr(self, '_window_generation', 0))
            if self._cache_update_future is None or self._cache_update_future.done():
                def drain():
                    while True:
                        if getattr(self, '_pending_thread_plan', None) is not None:
                            self._rebalance_thread_pools()
                        with self._cache_request_lock:
                            request = self._cache_request
                            self._cache_request = None
                            if request is None or getattr(self, '_closed', False):
                                self._cache_update_future = None
                                return
                        try:
                            self._update_cache_worker(*request)
                        except Exception as ex:
                            self._set_video_status(f'Video cache update failed: {ex}')
                self._cache_update_future = self._cache_executor.submit(drain)

    def cache_update_pending(self):
        future = getattr(self, '_cache_update_future', None)
        return future is not None and not future.done()

    def _prepare_raw_quality(self,config):
        if not self._raw_format_current(config):return False
        policies=getattr(self,'_raw_quality_policies',None)
        if policies is None:
            policies={};self._raw_quality_policies=policies
        extension, quality = self._raw_encoding(config)
        default = 1 if extension == 'png' else 100
        for vid,directory in enumerate(config.video_path):
            key = directory, extension
            if policies.get(key, default) == quality:continue
            while True:
                if getattr(self,'_closed',False) or not self._raw_format_current(config):return False
                with self._raw_io_lock(vid,config):
                    # Writers own their staging files until atomic publication.
                    # They can still be writing outside the directory lock.
                    paths = [path for path in Path(directory).glob(f'*.{extension}')
                             if not path.name.startswith('__tmp_')]
                    with self._cache_guard:
                        busy=any(getattr(self,'_raw_readers',{}).get(str(path),0) for path in paths)
                    if not busy:
                        # Old producers recheck quality before publication.
                        # Wait outside locks while cancelled old pages release
                        # their source leases; never delete a reader's input.
                        for path in paths:
                            try:path.unlink()
                            except FileNotFoundError:pass
                        policies[key]=quality
                        break
                time.sleep(.01)
        return self._raw_format_current(config)

    def _update_cache_worker(self, serial, cfg, generation):
        """Prioritize the inner window; batch-prefetch and retain the outer window.

        No decoding, stitching, image loading or cleanup blocks the caller.
        Each contiguous missing run reuses one decoder lease. Per-batch
        completion handles release stitches before the entire run finishes.
        """
        if getattr(self, '_closed', False) or not cfg.video_mode or not cfg.video_path:
            return
        if not cfg.video_num_list or not cfg.video_fps_list:
            for path in cfg.real_video_path:
                self.calc_max_extractable_frames_single(path)
            self._notify_owner('video_layout_required')
            return
        if not self._prepare_raw_quality(cfg):return
        output, inputs = self._estimated_stitch_pixels()
        geometry = (int(self.shared_config.thread),self.shared_config.memory_budget,output,inputs)
        if geometry != getattr(self,'_admission_geometry',None):
            self._admission_geometry = geometry
            snapshot=getattr(self,'_render_snapshot',None)
            params=snapshot[0].layout_params if snapshot is not None else ()
            processing=len(params)>38 and (snapshot[2] or params[38])
            if processing or self._extract_threads+self._stitch_threads < int(self.shared_config.thread):
                # The initial policy may have been seeded before the GUI's
                # layout snapshot existed. Replan NOW, not after first paint.
                self._enforce_thread_budget()
        self._initialize_thread_pools()
        k = max(1, int(cfg.count_per_action))
        inner = max(1, int(cfg.cache_num))
        multiplier = max(1, int(getattr(cfg, "cache_multiplier", 1)))
        outer = inner * multiplier
        counts = [(int(n) + k - 1) // k for n in cfg.video_num_list]
        sequential = bool(cfg.parallel_to_sequential)
        total = page_count(cfg.video_num_list, k, sequential)
        if total <= 0:
            return
        b = max(0, min(int(cfg.batch_idx), total - 1))
        direction = 1 if int(cfg.play_direction) >= 0 else -1
        streaming = cfg.is_playing and self._decoder_bank.available
        decoder_residency = self._extract_memory_limit() if self._decoder_bank.available else 1
        decoder_slots = max(1, min(self._pipeline_workers.total_budget, decoder_residency))
        competing_decoders = streaming and not sequential and len(cfg.video_path) > decoder_slots
        # Retain the complete reverse inner window, but spend some of the
        # outer window on earlier forward refills whenever sources queue.
        bias = (outer - inner) // 2 if competing_decoders else 0
        lo, hi = max(0, b - outer + direction * bias), min(total - 1, b + outer + direction * bias)
        window_policy = outer, direction * bias

        # In uniform-resolution parallel input the normalized tile size is
        # identical on every page. Avoid scanning and sorting all N sources
        # inside each of the N frame writers for each page.
        dimensions = {self._video_dimensions.get(str(path)) for path in cfg.real_video_path}
        cfg.uniform_source_size = dimensions.pop() if len(dimensions) == 1 else None
        page_sources = {}
        def sources(batch):
            if batch not in page_sources:
                page_sources[batch] = self._video_batch_sources(batch, cfg)
            return page_sources[batch]

        with self._cache_guard:
            if (getattr(self, '_closed', False) or serial != self._cache_request_serial
                    or generation != getattr(self, '_window_generation', 0)
                    or self._cache_context_token(cfg) != self._cache_context_token()):
                return
            token = (self._cache_context_token(cfg), generation)
            # For multiplier >= 2, refill when either expandable edge is at
            # most cache_num batches away (including equality).
            # Moving the outer boundary at every step would still launch one
            # decoder per new edge frame, defeating the purpose of batching.
            old_lo, old_hi = self._stitch_window
            guard = inner
            if cfg.is_playing and multiplier >= 2:
                lead = self._playback_pacer.first_ready_delay()
                supply = self._playback_pacer.supply_period()
                if lead is not None:
                    capacity_period = self._pacing_model_period or float(cfg.interval)
                    if supply is not None:
                        capacity_period = min(supply, capacity_period)
                    period = max(cfg.manual_interval or .001, capacity_period)
                    guard = refill_guard(inner, multiplier, period, lead)
                if (streaming and len(cfg.video_path) == 1 and cfg.power_mode == 4
                        and cfg.manual_interval is not None and cfg.manual_interval <= .005
                        and self._memory_delivery()):
                    # A full-window burst can stall painting even with many
                    # ready pages. Refill after at most half a writer queue
                    # has been consumed, keeping the same cache boundaries
                    # relative to the new position in either direction.
                    guard = max(guard, outer - self._page_writer.capacity // 2)
            if bias:
                # Give a dense refill time to reach the last decoder wave.
                # Move cache capacity forward without growing the total window.
                guard = max(guard, outer - bias)
            near_edge = multiplier >= 2 and (
                (old_lo > 0 and b - old_lo <= guard and (not bias or direction < 0))
                or (old_hi < total - 1 and old_hi - b <= guard and (not bias or direction > 0))
            )
            if (token == self._window_token and window_policy == getattr(self, '_window_policy', None)
                    and not near_edge
                    and old_lo <= max(0, b - inner)
                    and min(total - 1, b + inner) <= old_hi):
                lo, hi = old_lo, old_hi
            if self._frame_renderer is None:
                if b < old_lo - 1 or b > old_hi + 1:
                    # A distant seek has no useful stock. Reuse the first-paint
                    # admission rule so neighbors cannot seek the same codecs
                    # away from the target before both frontends can present it.
                    # A single step can beat the first acknowledgement's
                    # refill. Keep that page and its outstanding writes live.
                    self._presented_token = None
                if self._presented_token != token:
                    lo = hi = b
            self._window_policy = window_policy
            context_changed = token != self._window_token
            if context_changed:
                for future in set(self._pending_extract.values()):
                    future.cancel()
                self._pending_extract.clear()
                self._retire_writes()
                self._window_token = token
                self._pacing_notification_pending = False
            if context_changed or not isinstance(self.shared_config.cache_img, VideoPageCache):
                self._batch_render_states = {}
                self.shared_config.cache_img = VideoPageCache(self._batch_render_states)
            cfg.cache_img = self.shared_config.cache_img
            self._stitch_window = (lo, hi)
            for (old_token, batch), future in list(self._window_stitches.items()):
                if old_token != token or not lo <= batch <= hi:
                    future.cancel()
            window_changed = context_changed or (old_lo, old_hi) != (lo, hi)
            if window_changed:
                self._pipeline_workers.discard_outside_window(lo, hi)
                # Disk cleanup can be delayed past a second seek back to this
                # page. Withdraw both the path and the geometry synchronously.
                cfg.cache_img.retain(lo, hi)
                if self._failed_page is not None and not lo <= self._failed_page.batch <= hi:
                    self._failed_page = None
                for page in tuple(self._pending_pages):
                    if not lo <= page <= hi:
                        self._pending_pages.pop(page)
                        self._batch_render_states.pop(page, None)
            if window_changed or not self._raw_windows:
                raw_windows = {}
                for batch in range(lo, hi + 1):
                    for vid, local in sources(batch):
                        start, end = self._batch_range(int(cfg.video_num_list[vid]), k, local)
                        old = raw_windows.get(vid, (start, end + 1))
                        raw_windows[vid] = (min(old[0], start), max(old[1], end + 1))
                # Cancellation probes must see the old or new COMPLETE window.
                self._raw_windows = raw_windows
                for identity in tuple(self._write_errors):
                    if isinstance(identity, tuple):
                        vid, index = identity
                        first, stop = raw_windows.get(vid, (0, 0))
                        keep = first <= index < stop
                    else:
                        keep = lo <= identity <= hi
                    if not keep:
                        self._write_errors.pop(identity)
                self.cache_write_error = next(reversed(self._write_errors.values()), '')
                for path, (frame, _) in tuple(self._pending_raw.items()):
                    start, stop = raw_windows.get(frame.video, (0, 0))
                    if not start <= frame.index < stop:
                        self._pending_raw.pop(path)
                self._raw_ready_batches = {(vid, local) for vid, local in self._raw_ready_batches
                    if vid in self._raw_windows
                    and self._raw_windows[vid][0] <= local * k
                    and min((local + 1) * k, int(cfg.video_num_list[vid])) <= self._raw_windows[vid][1]}
            # Invalidation cleanup can exit when the replacement token arrives.
            # Requeue after installing that token even if the window is identical.
            if window_changed:
                self._schedule_video_cleanup()

        ui=self._ui()
        processing=getattr(getattr(ui,'image_pipeline',None),'processing',None)
        snapshot=getattr(self,'_render_snapshot',None)
        if processing is not None:
            # Only this serial planner binds video resources. Source changes
            # drain it, but a page on the shared scheduler can outlive it.
            if (snapshot is not None and len(snapshot[0].layout_params) > 38
                    and getattr(snapshot[0], '_custom_algorithm_registry', None) is not None):
                workers = self._pipeline_workers
                processing.configure(workers.total_budget, self._planning_memory_budget(),
                                     capacity=workers.downstream_capacity,
                                     reservation=workers.reserve_downstream)
                with self._cache_guard:
                    if self._closed:
                        return
                    processing.pixel_cache = self._pixel_cache
            processing.set_window('video',('video',tuple(cfg.real_video_path),cfg.skip_frames),(lo,hi),b,
                active_cache_names(snapshot[0]) if snapshot is not None else None,
                direction=cfg.play_direction if cfg.is_playing else 0)
            processing.request_prune()
        catalog_key=(tuple(cfg.real_video_path),tuple(cfg.video_path),tuple(cfg.video_fps_list),tuple(cfg.video_num_list),
            cfg.skip_frames,cfg.cache_save_format,cfg.parallel_to_sequential,
            bool(snapshot and snapshot[0].layout_params[22]),
            tuple(getattr(snapshot[0],'_cache_original_paths',())) if snapshot else ())
        if snapshot is not None and catalog_key!=getattr(self,'_source_catalog_key',None):
            self._source_catalog_key=catalog_key
            write_source_catalog(snapshot[0],self.cache_dir,prune=True)
        if window_changed:
            allowed_pixels = {str(self._get_disk_cache_path(batch)) for batch in range(lo, hi+1)}
            for vid, (first, last) in self._raw_windows.items():
                allowed_pixels.update(os.path.join(cfg.video_path[vid], self._filename_converter(i, vid, cfg))
                                      for i in range(first, last))
            with self._cache_guard:
                if (serial != self._cache_request_serial or token != self._window_token
                        or self._stitch_window != (lo, hi)):
                    return
                self._pixel_cache.prune(allowed_pixels)
                if self._deferred is not None:
                    self._deferred.prune({os.path.normpath(path) for path in allowed_pixels})
        # The GUI displays the previous frame while the requested one is prepared.
        direction = -1 if int(getattr(cfg, 'play_direction', 1)) < 0 else 1
        # Registration and PNG publication share the same state lock. A PNG
        # finishing between the missing scan and request must not leave a
        # phantom pending page that makes full-cache idle look like production.
        with self._cache_guard:
            # A registered stitch already owns its per-page extraction
            # dependencies. Avoid rebuilding the same per-source runs on each tick.
            if serial != self._cache_request_serial or token != self._window_token:
                return
            registered = {page for (epoch, page) in self._window_stitches if epoch == token}
            wanted = [batch for batch in range(lo, hi+1)
                      if direction*(batch-b)>=0 and not self._page_ready(batch)]
            if cfg.is_playing:
                capacity = hi - b if direction > 0 else b - lo
                nearest = min((abs(page - b) for page in wanted if page != b), default=capacity + 1)
                ready_ahead = nearest - 1
                stitched_levels, raw_levels = self.perf_monitor.stage_buffer_levels(
                    inner, capacity, capacity - ready_ahead, cfg.interval, direction)
                # Raw stock starts AFTER the last contiguous playable page.
                self._pipeline_workers.set_playback_focus(
                    b, direction, stitched_levels.low, ready_ahead + raw_levels.low)
            else:
                ready_ahead = 0
                self._pipeline_workers.set_playback_focus(b, 0, inner)
            self._playback_pacer.request(self._pacing_context(token, cfg), wanted, (lo, hi),
                                         b, direction, time.perf_counter())
        if not self._page_ready(b):
            # Start historically slow sources first on seeks, too. A serial
            # page can straddle two local pages of the same source.
            current_runs = {}
            for vid, local in sources(b):
                current_runs.setdefault(vid, []).append(local)
            for vid in self.perf_monitor.extraction_order(current_runs):
                locals_ = current_runs[vid]
                self._queue_extract_run(vid, min(locals_), max(locals_), token, cfg)
            self._queue_window_stitch(b, sources(b), token)

        direction = -1 if int(getattr(cfg, "play_direction", 1)) < 0 else 1
        # Playback prioritizes forward supply before reverse prefetch.
        stages = []
        ranges = ((1, inner), (inner + 1, max(b-lo, hi-b)))
        ordering = ([(sign, first, last) for sign in (direction, -direction) for first, last in ranges]
                    if cfg.is_playing else
                    [(sign, first, last) for first, last in ranges for sign in (direction, -direction)])
        for sign, first, last in ordering:
            stages.append([b + sign * d for d in range(first, last + 1)
                           if lo <= b + sign * d <= hi])
        if self._decoder_bank.available:
            stages = [[b] + [b + direction*d for d in range(1, max(b-lo, hi-b)+1)
                              if lo <= b + direction*d <= hi],
                      [b - direction*d for d in range(1, max(b-lo, hi-b)+1)
                       if lo <= b - direction*d <= hi]]
            # Backward prefetch rewinds each resident decoder after its forward
            # run. The next refill must then seek and decode the GOP again.
            # Retain existing past caches while playing; fill missing past
            # pages on pause, or on demand after a direction change.
            if streaming:
                stages = stages[:1]
        sample_next_refill = cfg.is_playing
        for batches in stages:
            if serial != self._cache_request_serial or token != self._window_token:
                return
            needed = [t for t in batches if t != b and t not in registered
                      and not self._page_ready(t)]
            if not needed:
                continue
            groups = [needed]
            if self._decoder_bank.available:
                groups = prefetch_groups(
                    needed, sources=len(sources(needed[0])), slots=decoder_slots,
                    residency=decoder_residency, streaming=streaming, inner=inner,
                    outer=outer, bias=bias, ready=ready_ahead, low=raw_levels.low if streaming else 0)
            for pages in groups:
                if serial != self._cache_request_serial or token != self._window_token:
                    return
                runs = {}
                for batch in pages:
                    for vid, local in sources(batch):
                        runs.setdefault(vid, []).append(local)
                # Time the leading page of the next forward refill, including
                # queueing and its slowest source. Exclude speculative tails,
                # the opposite direction and the separately requested seek page.
                probe = sample_next_refill and direction * (pages[0] - b) > 0
                refill = None
                if probe:
                    with self._cache_guard:
                        if any(source not in self._raw_ready_batches for source in sources(pages[0])):
                            refill = (direction, time.perf_counter())
                    sample_next_refill = False
                for vid in self.perf_monitor.extraction_order(runs):
                    locals_ = runs[vid]
                    self._queue_extract_run(vid, min(locals_), max(locals_), token, cfg)
                for batch in pages:
                    self._queue_window_stitch(batch, sources(batch), token,
                                              refill if batch == pages[0] else None)
        self._last_batch = b
        if serial == self._cache_request_serial and int(self.shared_config.batch_idx) == b:
            self._notify_page(b, token)

    def _trim_video_window(self):
        """Scan and mutate files on workers; state locks never span file I/O."""
        with self._cache_guard:
            token = self._window_token
            if self._closed:
                return
            config = copy.copy(self.shared_config)
            generation = getattr(self, '_window_generation', 0)
            paths = tuple(config.video_path)
        def current():
            return (not self._closed and token == self._window_token
                    and generation == getattr(self, '_window_generation', 0)
                    and paths == tuple(self.shared_config.video_path))
        self._decoder_bank.trim(set(str(p) for p in config.real_video_path))
        for path in self.disk_cache_dir.glob("page_*.*"):
            if path.suffix=='.json':continue
            try:
                idx = int(path.stem.split('_')[1])-1
                with self._cache_io_lock.entry(idx):
                    with self._cache_guard:
                        if not current():
                            return
                        window = self._stitch_window
                        cache = self.shared_config.cache_img
                        remove = not window[0] <= idx <= window[1] or idx >= len(cache) or cache[idx] != str(path)
                    if remove:
                        # Logical eviction happened at the window change. A
                        # different encoding of this index may already be live.
                        path.unlink()
                        remove_page_catalog(path)
            except (OSError, ValueError):
                pass
        for vid, directory in enumerate(config.video_path):
            # A moving window must not restart every sweep at source zero.
            # Reuse names only for this source and bounds. A boundary change
            # during lookup defers just this file to the queued follow-up.
            with self._cache_guard:
                if not current():
                    return
            bounds = None
            if not Path(directory).is_dir():continue
            for path in Path(directory).iterdir():
                if path.suffix.lower() not in ('.jpeg', '.png') or path.name.startswith('__tmp_'):
                    continue
                with self._cache_guard:
                    if self._closed:
                        return
                    live = self._raw_windows.get(vid, (0, 0))
                if bounds != live:
                    bounds = live
                    names = {self._filename_converter(i, vid, config) for i in range(*bounds)}
                if path.name in names:
                    continue
                with self._raw_io_lock(vid, config):
                    with self._cache_guard:
                        if not current():
                            return
                        if (bounds != self._raw_windows.get(vid, (0, 0))
                                or getattr(self, '_raw_readers', {}).get(str(path), 0)):
                            continue
                    try:
                        path.unlink()
                    except OSError:
                        pass

        # Retire obsolete directories quickly, then delete them without holding
        # the state lock. Both resolved targets must remain inside cache_dir.
        reserved_paths = [Path(p) for p in config.video_path]
        reserved_paths.extend(self._shared_cache_directories())
        # Active directories need no filesystem canonicalization on every
        # refill. Unknown candidates still receive ALL resolved-path safety
        # checks before any rename/delete, including aliases/junctions.
        reserved_names = {os.path.normcase(os.path.abspath(p)) for p in reserved_paths}
        try:
            directories = [p for p in self.cache_dir.iterdir()
                           if os.path.normcase(os.path.abspath(p)) not in reserved_names]
        except OSError:
            return
        if not directories:
            self._cleanup_source_folders(config.video_path,current)
            return
        root = self.cache_dir.resolve()
        reserved = {p.resolve() for p in reserved_paths}
        for directory in directories:
            if not directory.is_dir() or directory.resolve().parent != root:
                continue
            if directory.resolve() in reserved:
                continue
            retired = self.cache_dir / f"__discard_{os.getpid()}_{time.time_ns()}"
            if retired.resolve().parent != root:
                continue
            with self._cache_io_lock:
                with self._cache_guard:
                    if not current():
                        return
                try:
                    directory.rename(retired)
                except OSError:
                    continue
                if not current():
                    if not directory.exists():
                        retired.rename(directory)
                    return
            shutil.rmtree(str(retired), ignore_errors=True)
        if current():self._cleanup_source_folders(config.video_path,current)

    def _cleanup_source_folders(self, paths, valid=lambda:True):
        source_root=MediaLayout(self.cache_dir).sources
        active={os.path.normcase(os.path.abspath(p)) for p in paths}
        if not source_root.exists():return
        for directory in source_root.glob('*/frames'):
            if os.path.normcase(os.path.abspath(directory)) in active:continue
            if directory.is_dir() and directory.resolve().parent==directory.parent.absolute() and directory.resolve().parent.parent==source_root.resolve():
                retired=self.cache_dir/f'__discard_source_{os.getpid()}_{time.time_ns()}'
                if retired.resolve().parent!=self.cache_dir.resolve():continue
                with self._cache_io_lock:
                    if not valid() or tuple(paths)!=tuple(self.shared_config.video_path):return
                    try:directory.rename(retired)
                    except OSError:continue
                shutil.rmtree(str(retired),ignore_errors=True)
                try:directory.parent.rmdir()
                except OSError:pass

    def _schedule_video_cleanup(self):
        with self._cache_guard:
            if getattr(self, '_closed', False):
                return
            self._cleanup_revision = getattr(self, "_cleanup_revision", 0) + 1
            if self._cleanup_future is None or self._cleanup_future.done():
                def drain():
                    while True:
                        with self._cache_guard:
                            if self._closed:
                                return
                            revision = self._cleanup_revision
                        self._trim_video_window()
                        with self._cache_guard:
                            if revision == self._cleanup_revision:
                                self._cleanup_future = None
                                return
                self._cleanup_future = self._maintenance_executor.submit(drain)

    def _decode_plan(self, path, config, slots, frames):
        width, height = self._video_dimensions.get(str(path), (1920, 1080))
        # With three slots the generic plan uses a single codec thread
        # and a preparation worker. Large PNGs already have dedicated writers.
        if (slots == 3 and width * height >= 3840 * 2160 and not config.parallel_to_sequential
                and len(config.real_video_path) > 1 and cache_extension(config) == 'png'
                and self._raw_writer.limit > self._base_raw_limit
                and self._raw_writer.limit >= 2 * (15 * width * height + 65536)
                and self._supports_raw_handoff(config, width * height)):
            slots = 2
        return decode_allocation(slots, width * height, frames, jpeg=cache_extension(config) == 'jpeg',
                                 multiple_sources=not config.parallel_to_sequential and len(config.real_video_path) > 1)

    def _queue_extract_run(self, vid, first, last, token, config=None):
        """Coalesce unknown neighboring batches and publish each batch early."""
        futures = []
        config = self.shared_config if config is None else config
        k = max(1, int(config.count_per_action))
        n = int(config.video_num_list[vid])
        with self._cache_guard:
            if token != self._window_token:
                return []
            run = []

            def submit():
                if not run:
                    return
                keys = tuple((vid, t) for t in run)
                batch_futures = {key: Future() for key in keys}
                self._raw_batch_futures.update(batch_futures)
                worker_plan = (self._extract_threads, self._stitch_threads)
                timing = dict(queued_at=time.perf_counter(), started_at=None, page_ready_local=run[0]-1,
                              first_local=run[0], last_local=run[-1],
                              expected_seconds=self.perf_monitor.extraction_estimate(vid, len(run)))
                start = run[0] * k
                end = min(n - 1, (run[-1] + 1) * k - 1)
                path = config.real_video_path[vid]
                streams = 1 if config.parallel_to_sequential else max(1, len(config.real_video_path))
                native = self._decoder_bank.available and str(path) not in self._decoder_bank.disabled
                slots = max(1, self._extract_threads // streams) if native else 1
                # Charge only workers this range can use. Reserving idle
                # writers can leave no capacity to compose a ready page.
                cost = self._decode_plan(path, config, slots, end - start + 1).cpu_cost if slots > 1 else 1

                def extract():
                    timing['started_at'] = time.perf_counter()
                    worker_plan = (self._extract_threads, self._stitch_threads)
                    self._worker_context.token = token
                    self._worker_context.plan = worker_plan
                    try:
                        with self._cache_guard:
                            keep_start, keep_end = self._raw_windows.get(vid, (0, 0))
                            active_start, active_end = max(start, keep_start), min(end, keep_end - 1)
                        self._worker_context.native_threads = getattr(future,'pipeline_cpu_cost',1)
                        self._worker_context.planned_threads = slots
                        if token == self._window_token and active_start <= active_end:
                            # Directory probes belong to the per-source worker:
                            # one slow disk must not delay submitting every other video.
                            observed_window = self._raw_windows
                            absent = self._list_missing_range(vid, active_start, active_end, config)
                            if absent:
                                if len(absent) == active_end - active_start + 1:
                                    self._worker_context.absent_range = (active_start, active_end, observed_window)
                                self._save_frame(path, active_start, active_end, vid, config=config)
                            for _, local in keys:
                                self._publish_raw_ready(vid, local, token, config)
                    finally:
                        # Window/context changes already request a coalesced
                        # cleanup. Every frame publication checks that window;
                        # do not rescan 100 directories after EACH decoder run.
                        del self._worker_context.token
                        del self._worker_context.plan
                        self._worker_context.absent_range = None
                        del self._worker_context.native_threads
                        del self._worker_context.planned_threads

                if config.parallel_to_sequential:
                    first_frame = sum(config.video_num_list[:vid])
                    span = ((first_frame + start) // k, (first_frame + end) // k)
                else:
                    # A short source repeats its final local page until the
                    # longest source ends. It remains a current dependency.
                    last_page = (max(config.video_num_list) - 1) // k if end == n - 1 else run[-1]
                    span = (run[0], last_page)
                future = self.executor.submit(extract, resource_key=str(path), cpu_cost=cost,
                                              page_span=span, window_bound=True)
                future.video_timing = timing
                for key in keys:
                    self._raw_batch_futures[key].video_parent = future
                    self._raw_batch_futures[key].video_local_batch = key[1]
                for key in keys:
                    self._pending_extract[key] = future
                futures.append(future)

                def done(completed):
                    with self._cache_guard:
                        for key in keys:
                            if self._pending_extract.get(key) is completed:
                                self._pending_extract.pop(key, None)
                        for key, handle in batch_futures.items():
                            if self._raw_batch_futures.get(key) is handle:
                                self._raw_batch_futures.pop(key, None)
                        for frame_future in batch_futures.values():
                            if frame_future is not None and not frame_future.done():
                                if completed.cancelled():
                                    frame_future.cancel()
                                else:
                                    frame_future.set_result(False)
                future.add_done_callback(done)
                run.clear()

            for local in range(first, last + 1):
                pending = self._pending_extract.get((vid, local))
                if pending is not None or (vid, local) in self._raw_ready_batches:
                    submit()
                    if pending is not None:
                        futures.append(pending)
                else:
                    run.append(local)
            submit()
        return futures

    def _run_window_stitch(self,batch,sources,token,plan=None):
        return self._run_window_stitch_impl(batch,sources,token,plan)

    def _run_window_stitch_async(self,batch,sources,token,plan):
        processing=self._ui().image_pipeline.processing
        return processing.scheduler.start(self._run_window_stitch_steps,batch,sources,token,plan,
            priority=lambda:processing._image_priority('video',batch))

    def _run_window_stitch_impl(self,*args,**kwargs):
        return run_inline(self._run_window_stitch_steps(*args,**kwargs))

    def _run_window_stitch_steps(self,batch,sources,token,*args,**kwargs):
        # Pin metadata only, never keep full-size pixels or hold an IO lock
        # while algorithms run. Window cleanup skips these active readers.
        config = copy.copy(self.shared_config)
        leased, ranges, raw_groups = [], [], []
        k = max(1, int(config.count_per_action))
        try:
            for vid, local in sources:
                first, last = self._batch_range(int(config.video_num_list[vid]), k, local)
                if first is None:
                    raw_groups.append([])
                    continue
                ranges.append((vid, first, last))
                paths = [os.path.join(config.video_path[vid], self._filename_converter(index, vid, config))
                         for index in range(first, last + 1)]
                raw_groups.append(paths)
                # Cleanup compares reader keys using the platform's path syntax.
                reader_paths = [os.path.normpath(path) for path in paths]
                # Pending originals are already readable. Register the lease
                # atomically with that observation, without waiting for a
                # writer holding the file lock during a slow rename.
                with self._cache_guard:
                    if token != self._window_token:
                        raise CancelledError()
                    if all(path in self._pending_raw for path in reader_paths):
                        for path in reader_paths:
                            self._raw_readers[path] = self._raw_readers.get(path, 0) + 1
                        leased.extend(reader_paths)
                        continue
                with self._raw_io_lock(vid, config):
                    with self._cache_guard:
                        if token!=self._window_token:raise CancelledError()
                        for path in reader_paths:
                            self._raw_readers[path] = self._raw_readers.get(path, 0) + 1
                        leased.extend(reader_paths)
            return (yield from self._run_window_stitch_leased_steps(
                batch, sources, token, config, raw_groups, *args, **kwargs))
        except FileNotFoundError:
            with self._cache_guard:
                if token!=self._window_token or not self._stitch_window[0]<=batch<=self._stitch_window[1]:
                    raise CancelledError()
            raise
        finally:
            with self._cache_guard:
                readers=getattr(self,'_raw_readers',{})
                for path in leased:
                    count=readers.get(path,1)-1
                    if count:readers[path]=count
                    else:readers.pop(path,None)
            retired=token!=self._window_token or any(
                first<self._raw_windows.get(vid,(0,0))[0] or last>=self._raw_windows.get(vid,(0,0))[1]
                for vid,first,last in ranges)
            if leased and retired and not getattr(self,'_closed',False):
                try:self._schedule_video_cleanup()
                except RuntimeError:pass

    def _run_window_stitch_leased_steps(self, batch, sources, token, config, raw_groups, plan=None):
        with self._cache_guard:
            lo, hi = self._stitch_window
            if token != self._window_token or not lo <= batch <= hi:
                return
            if self._page_ready(batch):
                return
            # Do not publish incomplete multi-video composites after decode failure.
            snapshot = self._render_snapshot
            single = config.parallel_to_sequential or len(config.video_path) == 1
        k = max(1, int(config.count_per_action))
        for vid, local in sources:
            start, end = self._batch_range(int(config.video_num_list[vid]), k, local)
            with self._cache_guard:
                known_ready = (vid, local) in self._raw_ready_batches
            missing = [] if known_ready else self._list_missing_range(vid, start, end, config)
            self._mark_raw_batch_ready(vid, local, token, not missing)
            if missing:
                return
        frames = {}
        for (vid, local), group in zip(sources, raw_groups):
            first, last = self._batch_range(int(config.video_num_list[vid]), k, local)
            frames.update({(vid, first+offset): path for offset, path in enumerate(group)})
        segments = page_segments(config.video_num_list, k, batch, config.parallel_to_sequential)
        display_sources = [(vid, index) for vid, first, stop in segments for index in range(first, stop)]
        groups = ([[frames[(vid, index)] for index in range(first, stop)] for vid, first, stop in segments]
                  if snapshot is not None else raw_groups)

        def cancelled():
            start, end = self._stitch_window
            return (getattr(self, '_closed', False) or token != self._window_token
                    or not start <= batch <= end)

        if cancelled():
            raise CancelledError()
        ui = self._ui()
        processing = getattr(getattr(ui, 'image_pipeline', None), 'processing', None)
        if snapshot is not None and processing is not None:
            template = snapshot[0]
            params = template.layout_params
            if len(params)>38 and getattr(template,'_custom_algorithm_registry',None) is not None:
                epoch=('video',tuple(config.real_video_path),config.skip_frames)
                flist=[path for group in groups for path in group]
                template = copy.copy(template)
                with self._cache_guard:
                    # Pin the exact pixels before the writer can swap the
                    # pending entry for a file. Never use a speculative path.
                    deferred = (self._deferred.page(flist, token, self._pixel_cache.get)
                                if self._deferred is not None else None)
                    if self._pending_raw:
                        for name in flist:
                            key = os.path.normpath(name)
                            item = self._pending_raw.get(key)
                            if item is not None and item[0].token == token:
                                if deferred is None:
                                    deferred = DeferredPage({}, self._pixel_cache.get)
                                deferred.frames[key] = item[0]
                        item = None
                    if deferred is not None:
                        template._video_deferred_page = deferred
                if deferred is not None and min(params[6]) <= 0 and template.img_stitch_mode == 0:
                    # Rotation, edits or variable-size streams can invalidate the
                    # header-based forecast. Never stretch a speculative thumbnail.
                    yield from self._verify_preview_geometry(deferred, flist, params, cancelled)
                # The planner may prune the pixel cache between mosaic completion
                # and final publication. Keep this in-flight raster with its
                # destination page for exactly as long as the window allows.
                # Pipeline snapshots carry private per-page publication metadata.
                template._video_pixel_owner = str(self._get_disk_cache_path(batch, config))  # skipcq: PYL-W0212
                if self._memory_delivery() and not (params[32] or params[38]):
                    def publish(pixels, state, persist, started, preparation):
                        # This is the only mosaic. Its raw pixel leases need
                        # not stay alive through PNG encoding and disk I/O.
                        if deferred is not None:
                            deferred.frames.clear()
                        return self._publish_stitched_page(
                            batch, sources, token, plan, config, display_sources, pixels,
                            dict(state), 0, started, preparation, persist=persist)
                    template._publish_video_mosaic = publish  # skipcq: PYL-W0212
                processing_started=time.perf_counter()
                with ExitStack() as stack:
                    mosaic_plan, results = yield from ViewerBackend.prepare_page(
                        stack, processing, template, flist, batch, 'video', epoch, snapshot[1], cancelled)
                    if mosaic_plan.published:
                        return
                    def compose():
                        single_original = not (params[32] or params[38])
                        started = time.perf_counter() if single_original else processing_started
                        if cancelled():raise CancelledError()
                        with mosaic_plan.composed(results) as output:
                            if cancelled():raise CancelledError()
                            return self._publish_stitched_page(batch, sources, token,
                                (self._extract_threads, self._stitch_threads), config,
                                display_sources, *output, 0, started,
                                mosaic_plan.reference_work_seconds if single_original else 0.)
                    publication = yield self.stitch_executor.submit(compose,coordinator='ready',page_span=(batch, batch))
                    if isinstance(publication, Future):
                        # Keep the graph and its leases alive while the writer
                        # persists the composite. No stitch worker waits here.
                        yield publication
                    return
        # No cache guard spans pixel processing or PNG compression.
        started = time.perf_counter()
        if snapshot is None:
            if self._frame_renderer is None:
                return  # Settings have not supplied a render snapshot yet.
            pil_img, flag = self._frame_renderer(batch, flist=groups[0] if single else groups)
            state = {}
        else:
            template, points, custom = snapshot
            manager = template.video_stitch_snapshot()
            manager._video_lazy_frames = not custom and not (len(template.layout_params) > 38 and template.layout_params[38])
            manager._video_pixel_provider = self._pixel_cache.get
            working = self._planning_memory_budget()
            if working is not None:
                _, inputs = self._estimated_stitch_pixels()
                per_page = min(working, self._pipeline_workers.costs[1])
                manager._custom_memory_budget = per_page
                if not manager._video_lazy_frames and inputs*9 >= per_page:
                    self._set_video_status('Video layout/custom processing exceeds the memory budget; reduce layout or preview size')
                    return
                manager._video_memory_budget = max(1, per_page - inputs*9)
            manager.set_action_count(batch)
            flist = [path for group in groups for path in group] if single else groups
            if custom:
                manager.layout_params[32] = True
                manager.stitch_images(0, copy.deepcopy(points), flist=flist)
                manager.layout_params[32] = False
            flag = manager.stitch_images(0, copy.deepcopy(points), flist=flist)
            pil_img = manager.show_stitch_img_and_customfunc_img(custom) if flag == 0 else None
            state = {name: getattr(manager, name) for name in (
                'xy_grid', 'xy_grids_id_list', 'crop_points', 'img_resolution_origin',
                'img_resolution_show', 'gap_color', 'title_setting', 'title_max_size', 'pdf_title_layers',
                '_last_title_layout', 'flist', '_flist_groups', '_status_source_slots',
                '_show_all_func_enabled', '_show_all_func_layout', '_original_row_col',
                '_show_all_func_expanded_row_col', '_func_layout_vertical', '_blank_img_ids', '_status_source_images',
            ) if hasattr(manager, name)}
        return self._publish_stitched_page(batch, sources, token, plan, config,
            display_sources if snapshot is not None else None, pil_img, state, flag, started)

    def _publish_stitched_page(self, batch, sources, token, plan, config,
                               display_sources, pil_img, state, flag, started, prior_work=0., *, persist=None):
        """Publish within the caller's raw-frame lease and captured layout."""
        if display_sources is not None:
            state['_status_video_sources'] = tuple(display_sources)
            state['_status_video_paths'] = tuple(config.real_video_path)
            state['_status_video_counts'] = tuple(config.video_num_list)
            state['_status_video_fps'] = tuple(config.video_fps_list)
            state['_status_video_step'] = max(1, int(config.skip_frames)+1)
            state['_status_input_mode'] = getattr(config, 'status_input_mode', 0)
        if pil_img is None or flag != 0:
            with self._cache_guard:
                if token == self._window_token:
                    self._raw_ready_batches.difference_update(sources)
            self._set_video_status(f"Video stitch failed: batch={batch}, flag={flag}")
            return
        state['_rendered_canvas_size'] = pil_img.size
        pixels = pil_img if isinstance(pil_img, Image.Image) else None
        if self._memory_delivery() and pixels is not None and not isinstance(pixels, DiskCanvas):
            future = self._queue_page(batch, token, plan, config, pixels, state,
                                      prior_work + time.perf_counter() - started, persist)
            if future is not None or persist is not None:
                return future
        page = PublishedPage(batch, token, None, state, pixels)
        try:
            self._page_writer.retry(lambda: self._commit_page(page, config, pil_img),
                                    lambda: self._page_current(page))
        except CancelledError:
            return
        with self._cache_guard:
            if not self._page_current(page):
                return
            self._record_page_ready(page, plan, config, prior_work + time.perf_counter() - started)
        self._signal_page_ready(batch, token)

    def _memory_delivery(self):
        return getattr(self._ui(), 'memory_frames', False)

    def _page_ready(self, batch):
        with self._cache_guard:
            return (batch in getattr(self, '_pending_pages', {}) or
                    self._cached_batch_path(batch, validate=False) is not None)

    def _record_page_ready(self, page, plan, config, elapsed):
        """The only supply clock edge, independent of file completion."""
        self._batch_render_states[page.batch] = page.state
        if page.batch in self._write_errors:
            # Rebuilding a previously published page repairs its files.
            return
        self._produced_pages += 1
        self.perf_monitor.record_stitch(elapsed, plan=plan)
        self._playback_pacer.publish(self._pacing_context(page.token), page.batch,
                                     time.perf_counter(), max(2, min(4, (int(config.cache_num)+1)//2)),
                                     new_page=True)

    def _signal_page_ready(self, batch, token):
        if self.page_event is not None:
            self.page_event.set()
        buffer_ready = self._event_handler('video_buffer_changed')
        if buffer_ready is not None and self.shared_config.is_playing:
            with self._cache_guard:
                notify_pacing = token == self._window_token and not self._pacing_notification_pending
                if notify_pacing:
                    self._pacing_notification_pending = True
            if notify_pacing:
                buffer_ready(token)
        if int(self.shared_config.batch_idx) == batch:
            self._notify_page(batch, token)

    def _raw_error(self, vid, local):
        if getattr(self, '_write_errors', None):
            k = max(1, int(self.shared_config.count_per_action))
            for index in range(local*k, (local+1)*k):
                error = self._write_errors.get((vid, index))
                if error:
                    return error

    def cache_error_for(self, batch):
        """Do not let a prefetch failure hide a missing current dependency."""
        with self._cache_guard:
            if not self._write_errors:
                return None
            if batch in self._write_errors:
                return self._write_errors[batch]
            for vid, local in self._video_batch_sources(batch, self.shared_config):
                error = self._raw_error(vid, local)
                if error:
                    return error

    def _cache_failure(self, token, identity, error=None):
        with self._cache_guard:
            if self._closed or token != self._window_token:
                return
            if error is not None:
                if isinstance(identity, tuple):
                    vid, index = identity
                    first, stop = self._raw_windows.get(vid, (0, 0))
                    if not first <= index < stop:
                        return
                elif not self._stitch_window[0] <= identity <= self._stitch_window[1]:
                    return
                self._write_errors[identity] = f'Video cache write failed ({identity}): {error}'
                if isinstance(identity, tuple):
                    self._raw_ready_batches.discard((vid, index // max(1, int(self.shared_config.count_per_action))))
            elif self._write_errors.pop(identity, None) is None:
                return
            self.cache_write_error = message = next(reversed(self._write_errors.values()), '')
        if self.page_event is not None:
            self.page_event.set()
        self._notify_owner('video_cache_error', message)

    def _page_current(self, page):
        with self._cache_guard:
            lo, hi = self._stitch_window
            return (not self._closed and page.token == self._window_token and lo <= page.batch <= hi
                    and (page.encoding is None or self._pending_pages.get(page.batch) is page))

    def _commit_page(self, page, config, canvas):
        """Replace only the live version. Publish the path after its catalog."""
        batch = page.batch
        destination = self._get_disk_cache_path(batch, config)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f'__tmp_batch_{batch}_{threading.get_ident()}_{time.time_ns()}{destination.suffix}')
        try:
            if page.encoding is not None and canvas is page.pixels:
                temporary.write_bytes(page.encoding.get_bytes())
            else:
                save_cache_image(canvas, str(temporary), cache_extension(config),
                                 jpeg_quality=jpeg_quality(config), png_level=cache_png_level(config))
            with self._cache_io_lock.entry(batch):
                if not self._page_current(page):
                    raise CancelledError()
                os.replace(temporary, destination)
                try:
                    write_page_catalog(destination, batch, 'video', page.state.get('flist', ()), canvas.size)
                    with self._cache_guard:
                        if not self._page_current(page):
                            raise CancelledError()
                        pixels = page.pixels
                        if pixels is None:
                            pixels = self._pixel_cache.take(canvas.path)
                        if pixels is not None and (not isinstance(pixels, DiskCanvas)
                                                   or batch == self.shared_config.batch_idx):
                            self._pixel_cache.put(str(destination), pixels, priority=True)
                        self.shared_config.cache_img[batch] = str(destination)
                        self._batch_render_states[batch] = page.state
                        self._pending_pages.pop(batch, None)
                        if self._failed_page is not None and self._failed_page.batch == batch:
                            self._failed_page = None
                        self._committed_pages += 1
                except BaseException:
                    destination.unlink(missing_ok=True)
                    remove_page_catalog(destination)
                    raise
        finally:
            # POSIX rename can leave both hard links in place.
            temporary.unlink(missing_ok=True)

    def _queue_page(self, batch, token, plan, config, pixels, state, elapsed, persist):
        # Bound the retained Pillow raster, possible compressed payload, and
        # the encoder's scratch space. Huge/mapped canvases stream to disk.
        weight = pixels.width * pixels.height * 12 + 65536
        encoding = PageEncoding(pixels, cache_extension(config), jpeg_quality(config), cache_png_level(config))
        page = PublishedPage(batch, token, None, state, pixels, encoding)

        def current():
            return self._page_current(page)

        def write():
            try:
                artifact = None
                canvas = pixels
                if persist is not None:
                    artifact = self._page_writer.retry(lambda: persist(encoding), current)
                    canvas = CachedCanvas(artifact[0], pixels.size)
                self._page_writer.retry(lambda: self._commit_page(page, config, canvas), current)
                self._cache_failure(token, batch)
                return artifact
            except BaseException as error:
                with self._cache_guard:
                    live = current()
                    if live and not isinstance(error, CancelledError) and batch == self.shared_config.batch_idx:
                        self._failed_page = page
                    if self._pending_pages.get(batch) is page:
                        self._pending_pages.pop(batch)
                        self._batch_render_states.pop(batch, None)
                if live and not isinstance(error, CancelledError):
                    self._cache_failure(token, batch, error)
                raise

        with self._cache_guard:
            if (self._closed or token != self._window_token or self._page_ready(batch)
                    or not self._stitch_window[0] <= batch <= self._stitch_window[1]):
                raise CancelledError()
            future = self._page_writer.submit(weight, write)
            if future is None:
                return None
            self._pending_pages[batch] = page
            self._record_page_ready(page, plan, config, elapsed)
        self._signal_page_ready(batch, token)
        return future

    def _defer_custom_past(self,batch):
        snapshot=getattr(self,'_render_snapshot',None)
        if snapshot is None or not self.shared_config.is_playing:return False
        params=snapshot[0].layout_params
        direction=1 if int(self.shared_config.play_direction)>=0 else -1
        # Already displayed past pages stay cached. Unvisited past pages are
        # filled when paused, or become priority work on a direction change.
        return len(params)>38 and (params[32] or params[38]) and direction*(batch-int(self.shared_config.batch_idx))<0

    def _queue_window_stitch(self, batch, sources, token, refill=None):
        snapshot=getattr(self,'_render_snapshot',None)
        if snapshot is not None and current_only(snapshot[0]) and batch!=int(self.shared_config.batch_idx):return
        if self._defer_custom_past(batch):return
        # A completion handle tracks both dependency waiting and actual execution.
        # Waiting batches never occupy a stitch executor worker.
        with self._cache_guard:
            lo, hi = self._stitch_window
            if getattr(self, '_closed', False) or token != self._window_token or not lo <= batch <= hi:
                return
            key = (token, batch)
            if key in self._window_stitches:
                return
            dependencies = {self._raw_batch_futures.get((vid, local), self._pending_extract.get((vid, local)))
                            for vid, local in sources if (vid, local) not in self._raw_ready_batches}
            dependencies.discard(None)
            completion = Future()
            completion.video_batch = batch
            completion.video_dependencies = tuple(dependencies)
            timing = dict(queued_at=time.perf_counter(), started_at=None,
                          expected_seconds=self.perf_monitor.service_estimates())
            completion.video_timing = timing
            completion.video_waiting_for_extract = bool(dependencies)
            self._window_stitches[key] = completion
            with self._pending_lock:
                self._pending_stitch_async += 1
            remaining = set(dependencies)
            dispatched = [False]

        def done(completed):
            with self._cache_guard:
                if self._window_stitches.get(key) is completed:
                    self._window_stitches.pop(key, None)
            with self._pending_lock:
                self._pending_stitch_async = max(0, self._pending_stitch_async - 1)
        completion.add_done_callback(done)

        def ready(dependency=None):
            with self._cache_guard:
                if dependency is not None:
                    remaining.discard(dependency)
                if completion.done() or remaining or dispatched[0]:
                    return
                dispatched[0] = True
                completion.video_waiting_for_extract = False
                lo, hi = self._stitch_window
                if getattr(self, '_closed', False) or token != self._window_token or not lo <= batch <= hi:
                    completion.cancel()
                    return
                if any(f.cancelled() or f.exception() is not None for f in dependencies):
                    completion.cancel()
                    return
                worker_plan = (self._extract_threads, self._stitch_threads)
                timing['queued_at'] = time.perf_counter()
                if (refill is not None and self.shared_config.is_playing
                        and self.shared_config.play_direction == refill[0]
                        and all(source in self._raw_ready_batches for source in sources)):
                    self.perf_monitor.record_raw_refill(refill[0], timing['queued_at'] - refill[1])
                timing['expected_seconds'] = self.perf_monitor.service_estimates()
                def finished(future):
                    try:future.result()  # Completion callback, never waits.
                    except BaseException as ex:
                        if token != self._window_token or getattr(self, '_closed', False):
                            ex=CancelledError()
                        snapshot=getattr(self,'_render_snapshot',None)
                        params=snapshot[0].layout_params if snapshot is not None else ()
                        custom_active=len(params)>38 and (snapshot[2] or params[38])
                        write_failure = self.cache_error_for(batch) is not None
                        if not write_failure and not isinstance(ex,MemoryError) and (not custom_active or isinstance(ex,FileNotFoundError)):
                            with self._cache_guard:
                                if token==self._window_token:self._raw_ready_batches.difference_update(sources)
                        completion.set_exception(ex)
                        self._debug_video(f'[WindowStitch] batch={batch}: {ex}')
                        if not write_failure and not isinstance(ex,CancelledError):self._set_video_status(f'Video pipeline failed: {ex}')
                    else:completion.set_result(None)
                def stitch():
                    if not completion.set_running_or_notify_cancel():return
                    if self._defer_custom_past(batch):
                        completion.set_result(None);return
                    timing['started_at']=time.perf_counter()
                    worker_plan=(self._extract_threads,self._stitch_threads)
                    try:
                        snapshot=getattr(self,'_render_snapshot',None)
                        params=snapshot[0].layout_params if snapshot is not None else ()
                        async_page=(len(params)>38 and getattr(snapshot[0],'_custom_algorithm_registry',None) is not None and
                            getattr(getattr(self._ui(),'image_pipeline',None),'processing',None) is not None)
                        if async_page:
                            self._run_window_stitch_async(batch,sources,token,worker_plan).add_done_callback(finished)
                            return
                        self._run_window_stitch(batch,sources,token,worker_plan)
                        result=Future();result.set_result(None)
                    except BaseException as ex:
                        result=Future();result.set_exception(ex)
                    finished(result)
                try:
                    snapshot=getattr(self,'_render_snapshot',None)
                    params=snapshot[0].layout_params if snapshot is not None else ()
                    if (len(params)>38 and getattr(snapshot[0],'_custom_algorithm_registry',None) is not None
                            and getattr(getattr(self._ui(),'image_pipeline',None),'processing',None) is not None):stitch()
                    else:self.stitch_executor.submit(stitch, page_span=(batch, batch))
                except RuntimeError as ex:completion.set_exception(ex)
        for dependency in dependencies:
            dependency.add_done_callback(ready)
        ready()

    def prepare_video_image(self, path, gap_color, expected_size=None):
        """Decode the complete layout and create RGBA bytes off the GUI thread."""
        cached = path if isinstance(path, Image.Image) else self._pixel_cache.get(str(path))
        if cached is None:
            with open_rendered_canvas(path, expected_size) as opened:
                original,rgba=rgba_display(opened)
        else:
            original,rgba=rgba_display(cached)
        # Background-colored slots belong to the configured layout. Cropping
        # them loses blank algorithm panes and invalidates hit-test coordinates.
        return original, original, rgba

    def worker_pools(self):
        """Return workers owned by this manager for coordinated cache cleanup."""
        return (self._cache_executor, self.executor, self.stitch_executor,
                self._maintenance_executor, self._display_executor,
                self._page_writer, self._raw_writer)

    def shutdown(self, wait=False):
        """Invalidate callbacks and stop accepting work without waiting on the GUI."""
        with self._cache_guard:
            if not getattr(self, '_closed', False):
                self._window_token = None
                self._display_serial += 1
                self._display_delivery_pending = False
                self._display_key = None
                self._closed = True
                self._retire_writes()
                if self._deferred is not None:
                    self._deferred.prune(set())
                self._decoder_bank.configure(0)
                self._maintenance_executor.submit(self._decoder_bank.close)
                # Both synchronous and asynchronous close drain maintenance.
                # Keep large deallocations off the GUI thread and prevent late
                # planner updates from rebinding or reopening a retired cache.
                self._maintenance_executor.submit(self._pixel_cache.close)
                processing = getattr(getattr(self._ui(), 'image_pipeline', None), 'processing', None)
                if getattr(processing, 'pixel_cache', None) is self._pixel_cache:
                    processing.pixel_cache = None
        kwargs = {'wait': wait}
        if sys.version_info >= (3, 9):
            kwargs['cancel_futures'] = True
        for pool in self.worker_pools():
            if pool is not None:
                if pool is self._maintenance_executor:
                    pool.shutdown(wait=wait)
                else:
                    pool.shutdown(**kwargs)

    def _ensure_batch_extracted(self, video_idx: int, local_b: int, wait: bool = True):
        n = self.shared_config.video_num_list[video_idx]
        k = max(1, int(self.shared_config.count_per_action))
        cs, ce = self._batch_range(n, k, local_b)
        if cs is None or ce is None:
            self._set_video_status(
                f"Video extract range invalid: video={video_idx}, local_batch={local_b}, n={n}, k={k}"
            )
            return (None, None)

        key = (video_idx, local_b)

        with self._pending_lock:
            pending = self._pending_extract.get(key)

        if pending:
            if wait:
                pending.result()
                with self._pending_lock:
                    if self._pending_extract.get(key) is pending:
                        self._pending_extract.pop(key, None)
            else:
                return pending

        miss = self._list_missing_range(video_idx, cs, ce)
        if len(miss) > 0:
            frame_names = [self._filename_converter(idx, video_idx) for idx in miss]
            thread_count = getattr(self.executor, "_max_workers", 0)
            if thread_count and not self._reported_extract_threads:
                if getattr(self.shared_config, "debug_thread", False):
                    print(f"Extract thread count: {thread_count}")
                self._reported_extract_threads = True
            if wait:
                fut = self.executor.submit(
                    self._save_frame,
                    self.shared_config.real_video_path[video_idx],
                    cs, ce, video_idx
                )
                fut.result()
                self._debug_video(
                    f"[Extract] done video={video_idx} batch={local_b} frames={frame_names} threads={thread_count}"
                )
            else:
                fut = self.executor.submit(
                    self._save_frame,
                    self.shared_config.real_video_path[video_idx],
                    cs, ce, video_idx
                )
                with self._pending_lock:
                    self._pending_extract[key] = fut

                def _cleanup(fut_done, key=key, names=frame_names, self_ref=weakref.ref(self)):
                    self_obj = self_ref()
                    if not self_obj:
                        return
                    with self_obj._pending_lock:
                        if self_obj._pending_extract.get(key) is fut_done:
                            self_obj._pending_extract.pop(key, None)
                    self_obj._debug_video(
                        f"[Extract] done video={video_idx} batch={local_b} frames={names}"
                    )

                fut.add_done_callback(_cleanup)
                return fut
        else:
            frame_names = [self._filename_converter(idx, video_idx) for idx in range(cs, ce + 1)]
            if wait:
                self._debug_video(
                    f"[Extract] already cached video={video_idx} batch={local_b} frames={frame_names}"
                )

        return (cs, ce)

    def _cleanup_out_of_range_cache(self, video_idx, keep_start_idx, keep_end_idx):
        '''Delete cached files outside the keep range.'''
        cache_dir = self.shared_config.video_path[video_idx]
        if not os.path.isdir(cache_dir):
            return

        if keep_start_idx is None or keep_end_idx is None:
            return
        keep_start_idx = max(0, keep_start_idx)
        keep_end_idx = max(keep_start_idx, keep_end_idx)

        keep_names = set()
        for logical_idx in range(keep_start_idx, keep_end_idx):
            filename = self._filename_converter(logical_idx, video_idx)
            keep_names.add(filename)

        deleted = kept = 0
        for filename in os.listdir(cache_dir):
            if filename.startswith("__tmp_"):
                continue
            if filename not in keep_names:
                try:
                    os.remove(os.path.join(cache_dir, filename))
                    deleted += 1
                except Exception as ex:
                    self._debug_video(f"[_cleanup_out_of_range_cache] delete failed {filename}: {ex}")
            else:
                kept += 1
        self._cleanup_dead_directories()

    def _shared_cache_directories(self):
        """Stage-owned roots; raw-frame cleanup must never retire these."""
        return (self.cache_dir/'composed',self.disk_cache_dir,self.image_disk_cache_dir,self.custom_disk_cache_dir,
                self.cache_dir/"sources",self.cache_dir/".work")

    def _cleanup_dead_directories(self):
        """Delete directories that are no longer in the current video_path list."""
        root=self.cache_dir.resolve()
        reserved={Path(p).resolve() for p in list(self.shared_config.video_path)+list(self._shared_cache_directories())}
        try:
            directories=list(self.cache_dir.iterdir())
        except FileNotFoundError:
            return
        for item in directories:
            target=item.resolve()
            if item.is_dir() and target.parent==root and target not in reserved:
                shutil.rmtree(str(target),ignore_errors=True)
        self._cleanup_source_folders(self.shared_config.video_path)

    def _filename_converter(self, input_value, video_idx, config=None):
        '''Bidirectional conversion: logical index <-> timestamp/frame filename.'''
        config = config if config is not None else self.shared_config
        if isinstance(input_value, int):
            return frame_filename(input_value, config.video_fps_list[video_idx], config.skip_frames+1,cache_extension(config))

        else:
            if 's_frame_' in input_value:
                parts = input_value.split('s_frame_')
                sec_str = parts[0]

                fps = float(self.shared_config.video_fps_list[video_idx] or 0)
                fps_safe = fps if fps > 0 else 1.0
                step = self.shared_config.skip_frames + 1

                time_seconds = float(sec_str)
                logical_idx = round(time_seconds * fps_safe / step)

                return logical_idx
            else:
                return int(input_value.split('.')[0])

    def _publish_raw_ready(self, vid, local, token, config, *, committed=False):
        # Native writers already publish each completed page. The end-of-run
        # fallback also visits these keys; only probe unresolved dependencies.
        key = (vid, local)
        with self._cache_guard:
            if token != self._window_token:
                return
            handle = self._raw_batch_futures.get(key)
            if key in self._raw_ready_batches and (handle is None or handle.done()):
                return
        k = max(1, int(config.count_per_action))
        start, end = self._batch_range(int(config.video_num_list[vid]), k, local)
        if not committed and self._list_missing_range(vid, start, end, config):
            return
        with self._cache_guard:
            self._mark_raw_batch_ready(vid, local, token, True)
            if key not in self._raw_ready_batches:
                return
            future = self._raw_batch_futures.get(key) if token == self._window_token else None
            if future is None or future.done():
                return
            parent = getattr(future, 'video_parent', future)
            timing = getattr(parent, 'video_timing', None)
            if timing is not None and local > timing.get('page_ready_local', local):
                now = time.perf_counter()
                previous = timing.get('page_ready_at', timing.get('started_at'))
                pacer = getattr(self, '_playback_pacer', None)
                resumed = pacer.timing_floor(now) if pacer is not None else None
                if previous is not None and (resumed is None or previous >= resumed):
                    timing['page_period'] = max(.001, (now-previous)/(local-timing['page_ready_local']))
                timing['page_ready_at'], timing['page_ready_local'] = now, local
        # Future callbacks may start the composition. Avoid serializing
        # unrelated frame writers while they register downstream work.
        try:
            future.set_result(True)
        except InvalidStateError:
            # A concurrent seek can cancel the old dependency after we unlock.
            pass

    def _preview_resize_target(self,vid,index,config,image):
        """Precompute the exact display resize while full pixels are available.

        Disk originals remain full resolution. Only a byte-bounded optional
        preview is retained, shared by all later layout reads of this frame.
        """
        return self._preview_target_for_size(vid, index, config, image.size)

    def _preview_target_for_size(self, vid, index, config, size):
        snapshot=self._render_snapshot
        if snapshot is None:return None
        manager=snapshot[0];params=manager.layout_params
        mode=getattr(manager,'img_stitch_mode',0)
        if mode==1:return None  # crop is not a resize operation
        if min(params[6])>0:resolution=params[6]
        elif mode==2:resolution=size
        elif not size or min(size) <= 0:
            return None
        elif getattr(config, 'uniform_source_size', None) == size:
            resolution = source_resolution([size], params[6], mode)
        else:
            k=max(1,int(config.count_per_action))
            page=((sum(config.video_num_list[:vid])+index)//k if config.parallel_to_sequential else index//k)
            segments=page_segments(config.video_num_list,k,page,config.parallel_to_sequential)
            sizes=[]
            for source,begin,end in segments:
                dimensions=(size if source==vid else self._video_dimensions.get(str(config.real_video_path[source])))
                if not dimensions or min(dimensions) <= 0:return None
                sizes.extend([dimensions]*(end-begin))
            if not sizes:return None
            resolution=source_resolution(sizes,params[6],mode)
        return tuple(max(1,int(v*scale)) for v,scale in zip(resolution,params[4]))

    def _verify_preview_geometry(self, page, paths, params, cancelled):
        deferred = [(path, frame) for path, frame in page.frames.items() if frame.original is None]
        if not deferred:
            return
        sizes = []
        for path in paths:
            header = page.pixel(('header', path))
            if header is not None:
                sizes.append(header.size)
            else:
                with Image.open(path) as source:
                    sizes.append(source.size)
        resolution = source_resolution(sizes, params[6])
        target = tuple(max(1, int(v * scale)) for v, scale in zip(resolution, params[4]))
        for path, frame in deferred:
            if frame.preview.size != target:
                if cancelled():
                    raise CancelledError()
                job = self.request_original(path, (frame.video, frame.index))
                if job is not None:
                    yield job
                del page.frames[path]

    def retire_deferred_frames(self):
        """Drop idle frames. Future visits decode absent frame files again."""
        if self._deferred is not None:
            with self._cache_guard:
                if self._pending_extract or self._window_stitches or self.cache_update_pending():
                    return
                self._deferred.retire_previews()
                self._raw_ready_batches.clear()

    def _defer_mode(self, config):
        snapshot = self._render_snapshot
        if (not getattr(config, 'video_defer_original_frames', False)
                or getattr(config, '_require_original', False) or self._defer_blocker(snapshot)):
            return None
        manager, boxes, _ = snapshot
        params = manager.layout_params
        if boxes or not params[16] or params[20] or manager.img_stitch_mode == 1:
            return 'original'
        return 'preview'

    def _defer_blocker(self, snapshot):
        """File-based metadata and plugins require committed inputs."""
        if self._deferred is None or snapshot is None:
            return 'Video decoding'
        if snapshot[2] or self._frame_renderer is not None:
            return 'Custom Functions'
        manager = snapshot[0]
        params = manager.layout_params
        if len(params) <= 38 or getattr(manager, '_custom_algorithm_registry', None) is None:
            return 'Video decoding'
        if params[32] or params[38]:
            return 'Custom Functions'
        if params[17][11]:
            return 'EXIF'
        if params[17][12]:
            return 'Rename'
        return None

    def deferred_status(self, batch):
        with self._cache_guard:
            state = self._batch_render_states.get(batch)
            paths = state.get('flist') if state else None
            if not paths:
                return None
            blocker = self._defer_blocker(self._render_snapshot)
            if blocker:
                return 0, len(paths), {blocker}
            count, reasons = self._deferred.status(paths, self._window_token)
            if count < len(paths) and not reasons:
                reasons.add('Video decoding' if self._decoder_bank.disabled else 'Cached')
            return count, len(paths), reasons

    def check_deferred_source(self, source, *, register=False):
        """An absent original must still refer to the recorded video contents."""
        from .deferred_frames import require_source_version, source_version
        with self._cache_guard:
            expected = self._deferred_versions.get(str(source))
        if expected is None and register:
            actual = source_version(source)
            with self._cache_guard:
                expected = self._deferred_versions.setdefault(str(source), actual)
            if expected == actual:
                return
        require_source_version(source, expected)

    def export_frame_current(self, config, token, video, index):
        """Only share frames belonging to this export's live playback window."""
        with self._cache_guard:
            live = self.shared_config
            first, stop = self._raw_windows.get(video, (0, 0))
            return (token is not None and token == self._window_token and not self._closed
                    and first <= index < stop and live.skip_frames == config.skip_frames
                    and video < len(live.video_path) and video < len(live.real_video_path)
                    and live.video_path[video] == config.video_path[video]
                    and live.real_video_path[video] == config.real_video_path[video]
                    and cache_extension(live) == cache_extension(config)
                    and (cache_extension(live) == 'png' or jpeg_quality(live) == jpeg_quality(config)))

    def request_original(self, path, source_frame=None, *, export=None):
        """Schedule full-frame materialization under the regular decoder budget."""
        with self._cache_guard:
            if export is not None and not self.export_frame_current(*export, *source_frame):
                return
            pending = self._pending_raw.get(os.path.normpath(path))
            if pending is not None:
                return pending[1]
        if self._deferred is None and export is None:
            return
        frame = self._deferred.get(path) if self._deferred is not None else None
        if frame is None and (source_frame is None or os.path.isfile(path)):
            return
        with self._cache_guard:
            if export is not None and not self.export_frame_current(*export, *source_frame):
                return
            config = copy.copy(self.shared_config)
            video, index = (frame.video, frame.index) if frame is not None else source_frame
            token = frame.token if frame is not None else self._window_token
            if token is None or token != self._window_token or video >= len(config.video_path):
                raise ValueError('Video frame is no longer available on the selected page')
            expected = os.path.join(config.video_path[video], self._filename_converter(index, video, config))
            if os.path.normcase(os.path.abspath(expected)) != os.path.normcase(os.path.abspath(path)):
                raise ValueError('Video frame no longer matches the selected source')
        config._require_original = True
        source = config.real_video_path[video]

        def materialize():
            self._worker_context.token = token
            try:
                self.check_deferred_source(source)
                if frame is not None and frame.original is not None:
                    self._commit_raw(index, frame.original, video, config, token, index, index,
                                     path, frame.original.size, None, None)
                else:
                    self._save_frame(source, index, index, video, config=config)
                with self._cache_guard:
                    if token != self._window_token or not os.path.isfile(path):
                        raise ValueError('Video frame is no longer available on the selected page')
                    if self._deferred is not None:
                        self._deferred.discard(path)
            finally:
                del self._worker_context.token

        key = (token, os.path.normpath(path))
        with self._cache_guard:
            future = self._original_requests.get(key)
            if future is None:
                future = self.executor.submit(materialize, resource_key=str(source), cpu_cost=1,
                                              page_span=(config.batch_idx, config.batch_idx))
                self._original_requests[key] = future

                def release(done):
                    with self._cache_guard:
                        if self._original_requests.get(key) is done:
                            self._original_requests.pop(key, None)

                future.add_done_callback(release)
            return future

    def _store_decoded_frame(self, index, image, vid, config, token, first, last):
        """Hand immutable originals to the writer, independently of their previews."""
        with self._cache_guard:
            lo, hi = self._raw_windows.get(vid, (first, last+1))
            if not self._raw_format_current(config) or (token is not None and
                    (token != self._window_token or not lo <= index < hi)):
                return False
        destination = os.path.join(config.video_path[vid], self._filename_converter(index, vid, config))
        extension = cache_extension(config)
        defer = self._defer_mode(config) if token is not None else None
        target = None if defer == 'original' else self._preview_resize_target(vid, index, config, image)
        if target is not None:
            area = target[0] * target[1]
            if 4 * area > self._pixel_cache.limit or (defer and area >= image.width * image.height):
                target = None

        preview = None
        if target is not None and target != image.size:
            reduction = video_preview_gap(image.size, target, lossy=extension == 'jpeg')
            preview = image.resize(target, Image.BICUBIC, reducing_gap=reduction)
        elif isinstance(image, NativePreview):
            image = image.to_image()
        if defer:
            with self._cache_guard:
                lo, hi = self._raw_windows.get(vid, (0, 0))
                if token != self._window_token or not lo <= index < hi:
                    return False
                if self._deferred.put(destination, image, preview, vid, index, token):
                    return True

        if isinstance(image, NativePreview):
            image = image.to_image()
        if self._can_queue_raw(config, token, image.width * image.height):
            key = os.path.normpath(destination)
            frame = DeferredFrame(CachedImageInfo(image.size, image.mode), preview,
                                  f'{token[1]}:{time.time_ns()}', vid, index, token, image)
            # The RGB plane can have padded rows. Reserve the full image,
            # encoder scratch and output, plus the actual plane and preview.
            plane = getattr(image, '_video_cache_rgb', None)
            weight = 12 * image.width * image.height + 65536
            if plane is not None:
                weight += sum(p.buffer_size for p in plane.planes)
            if preview is not None:
                weight += 4 * preview.width * preview.height

            def current():
                with self._cache_guard:
                    item = self._pending_raw.get(key)
                    return item is not None and item[0] is frame and self._raw_format_current(config)

            def write():
                try:
                    if not current():
                        raise CancelledError()
                    packet = self._raw_packet(image, config)
                    def commit():
                        if not self._commit_raw(index, image, vid, config, token, first, last,
                                                destination, target, preview, packet, current):
                            raise CancelledError()
                        return True
                    self._raw_writer.retry(commit, current)
                    self._cache_failure(token, (vid, index))
                    return True
                except CancelledError:
                    raise
                except Exception as error:
                    if current():
                        self._cache_failure(token, (vid, index), error)
                    raise
                finally:
                    with self._cache_guard:
                        if self._pending_raw.get(key, (None,))[0] is frame:
                            self._pending_raw.pop(key)

            with self._cache_guard:
                lo, hi = self._raw_windows.get(vid, (0, 0))
                if self._closed or token != self._window_token or not lo <= index < hi:
                    return False
                if key in self._pending_raw:
                    return True
                future = self._raw_writer.submit(weight, write)
                if future is not None:
                    self._pending_raw[key] = frame, future
                    return True

        packet = self._raw_packet(image, config)
        return self._commit_raw(index, image, vid, config, token, first, last,
                                destination, target, preview, packet)

    def _can_queue_raw(self, config, token, pixels):
        return token is not None and self._supports_raw_handoff(config, pixels)

    def _supports_raw_handoff(self, config, pixels):
        snapshot = self._render_snapshot
        if (12 * pixels + 65536 > self._raw_writer.limit
                or not self._memory_delivery() or snapshot is None or snapshot[2]
                or getattr(config, '_require_original', False) or self._frame_renderer is not None):
            return False
        manager = snapshot[0]
        params = manager.layout_params
        # Custom algorithms can open arbitrary files. Hand those consumers
        # committed originals rather than advertising missing inputs.
        return (len(params) > 38 and not (params[32] or params[38] or any(params[17][11:13]))
                and getattr(manager, '_custom_algorithm_registry', None) is not None)

    def _raw_packet(self, image, config):
        rgb = vars(image).pop('_video_cache_rgb', None)
        if rgb is None:
            return DecoderSession.take_png(image)
        level = cache_png_level(config)
        encoder = getattr(self._worker_context, 'png_encoder', None)
        if encoder is None or encoder.level != level:
            encoder = self._worker_context.png_encoder = NativePngEncoder(level)
        return encoder.encode(rgb)

    def _commit_raw(self, index, image, vid, config, token, first, last,
                    destination, target, preview, packet, current=None):
        extension = cache_extension(config)
        quality = jpeg_quality(config)
        temporary = os.path.join(config.video_path[vid], ('__tmp_native_%s_%s.' + extension) %
                                 (threading.get_ident(), time.time_ns()))
        try:
            # Keep the descriptor numeric: given a string .name, Pillow
            # resolves every parent directory on every single frame.
            flags = os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_BINARY', 0)
            try:
                descriptor = os.open(temporary, flags, 0o666)
            except FileNotFoundError:
                # The source directory normally survives across frames.
                Path(config.video_path[vid]).mkdir(parents=True, exist_ok=True)
                descriptor = os.open(temporary, flags, 0o666)
            with os.fdopen(descriptor, 'w+b') as output:
                if extension == 'png' and packet is not None:
                    output.write(memoryview(packet))
                elif extension == 'png':
                    save_cache_image(image, output, 'png', png_level=cache_png_level(config))
                else:
                    image.save(output, format='JPEG', quality=quality, subsampling=0)
            physical = index * max(1, int(config.skip_frames) + 1)
            with self._raw_io_lock(vid, config).entry(physical):
                with self._cache_guard:
                    lo, hi = self._raw_windows.get(vid, (first,last+1))
                    valid = (current is None or current()) and self._raw_format_current(config) and (token is None or
                        (token == self._window_token and lo <= index < hi))
                if valid:
                    os.replace(temporary, destination)
                    temporary = None
                    with self._cache_guard:
                        lo, hi = self._raw_windows.get(vid, (first,last+1))
                        valid = (current is None or current()) and self._raw_format_current(config) and (token is None or
                            (token == self._window_token and lo <= index < hi))
                        if valid:
                            snapshot = self._render_snapshot
                            preview_only = (preview is not None and snapshot is not None
                                            and not snapshot[1] and not snapshot[2]
                                            and not snapshot[0].layout_params[38]
                                            and preview.width * preview.height * 4 <= image.width * image.height)
                            if not preview_only:
                                # A late original can evict the very page it
                                # supplied. After committing its lossless
                                # file, prefer the assembled display.
                                protected = target == image.size and not (current is not None and extension == 'png')
                                self._pixel_cache.put(destination, image, priority=protected)
                            if preview is not None:
                                preview_key = ('preview', destination, target, int(Image.BICUBIC))
                                self._pixel_cache.put(preview_key, preview, owner=destination, priority=True)
                                # Keep dimensions with the small preview even if its
                                # full-resolution source is evicted before stitching.
                                self._pixel_cache.put_header(destination, image.size, image.mode)
                    if not valid:
                        try: os.remove(destination)
                        except OSError: pass
                return valid
        finally:
            if temporary is not None:
                try: os.remove(temporary)
                except OSError:
                    pass

    def _active_raw_indices(self, video, indices, token, config):
        """Revalidate disk observations after a seek/window cleanup can race them."""
        with self._cache_guard:
            if getattr(self,'_closed',False) or not self._raw_format_current(config):return []
            if token is None:return list(indices)
            if token!=self._window_token:return []
            lo,hi=self._raw_windows.get(video,(0,0))
            return [index for index in indices if lo<=index<hi]

    def _decode_incremental(self, path, first, last, vid, config):
        bank = self._decoder_bank
        if getattr(self,'_closed',False):
            return True
        if not bank.available or str(path) in bank.disabled:
            return False
        token = getattr(self._worker_context, 'token', None)
        if token is not None and token != self._window_token:
            return True
        observed_window = self._raw_windows
        observation = getattr(self._worker_context, 'absent_range', None)
        if observation and observation[:2] == (first, last) and observation[2] is observed_window:
            absent = range(first, last + 1)
        else:
            absent = self._list_missing_range(vid, first, last, config)
        missing = set(self._active_raw_indices(vid, absent, token, config))
        if not missing:
            return True
        if self._defer_mode(config):
            self.check_deferred_source(path, register=True)
        started = time.perf_counter()
        k, step = max(1, int(config.count_per_action)), max(1, int(config.skip_frames)+1)
        dimensions = self._video_dimensions.get(str(path), (1920, 1080))
        abandoned = False
        def cancelled():
            nonlocal abandoned
            if abandoned:return True
            if (getattr(self,'_closed',False) or not self._raw_format_current(config)
                    or (token is not None and token!=self._window_token)):
                abandoned = True
                return True
            lo, hi = self._raw_windows.get(vid, (first, last+1))
            abandoned = token is not None and (hi <= first or lo > last)
            return abandoned
        try:
            granted = max(1, int(getattr(self._worker_context, 'native_threads', 1)))
            planned = getattr(self._worker_context, 'planned_threads', granted)
            # Cache hits may shorten a run. Only repartition the codec if a
            # budget change while queued made the original plan too large.
            work = self._decode_plan(path, config, planned, len(missing))
            if work.cpu_cost > granted:
                work = self._decode_plan(path, config, granted, len(missing))
            codec_threads, writers = work.codec_threads, work.writers
            with ExitStack() as stack:
                decoder = stack.enter_context(bank.lease(path, float(config.video_fps_list[vid]),
                    self._fast_seek_paths.get(str(path), False), dimensions[0]*dimensions[1],
                    codec_threads, cpu_budget=granted))
                # Retain a warm codec across small allocation changes by
                # lending it preparation slots within this job's CPU grant.
                if decoder.threads > codec_threads:
                    writers = min(writers, max(0, granted - decoder.threads - 1))
                prepare = stack.enter_context(self._pipeline_workers.frame_preparation(writers)) if writers else None
                remaining = {}
                for index in missing:
                    local = index // k
                    remaining[local] = remaining.get(local, 0) + 1
                unpublished = set(missing)
                progress_lock = threading.Lock()

                def store(index, image):
                    committed = self._store_decoded_frame(
                        index, image, vid, config, token, first, last)
                    local = index // k
                    with progress_lock:
                        if committed:
                            unpublished.discard(index)
                        remaining[local] -= 1
                        complete = remaining[local] == 0
                    if complete:
                        # One-frame pages are complete at atomic publication.
                        # Multi-frame ranges can start/end mid-page, so verify
                        # their other frames before releasing dependent work.
                        if k == 1 and committed:
                            self._publish_raw_ready(vid, local, token, config, committed=True)
                        else:
                            self._publish_raw_ready(vid, local, token, config)

                physical_frames = missing if step == 1 else {index * step for index in missing}
                area = dimensions[0] * dimensions[1]
                preview_size = None
                defer = self._defer_mode(config) if token is not None else None
                if defer == 'preview':
                    # A decoder hint only. The writer checks each actual frame
                    # against its own page, including short final batches.
                    target = self._preview_target_for_size(vid, min(missing), config, dimensions)
                    if target and 4 * target[0] * target[1] <= min(area, self._pixel_cache.limit):
                        preview_size = target
                png_level = (cache_png_level(config) if cache_extension(config) == 'png'
                             and not defer else 0)
                # A retained RGB24 plane costs at least three extra bytes per
                # pixel. Keep the normal in-decoder encoder for oversized jobs.
                async_png = (png_level and 15 * area + 65536 <= self._raw_writer.limit
                             and self._can_queue_raw(config, token, area))
                for physical, image in decoder.frames(min(physical_frames), max(physical_frames), step, cancelled,
                                                      buffer_images=True, wanted=physical_frames,
                                                      shared_preview=preview_size,
                                                      encode_png=png_level if prepare is None and not async_png else 0,
                                                      writer_png='native' if async_png else
                                                      prepare is not None and png_level == 1):
                    index = physical // step
                    if prepare is None:
                        store(index, image)
                    else:
                        prepare(store, index, image)
            if cancelled():return True
            lo, hi = self._raw_windows.get(vid, (first, last+1)) if token is not None else (first, last+1)
            # Completed atomic writes already proved these frames exist. Recheck
            # disk on a short decode, discarded write or concurrent window change.
            missing_now = (self._list_missing_range(vid, max(first,lo), min(last,hi-1), config)
                           if unpublished or observed_window is not self._raw_windows else ())
            if not cancelled() and self._active_raw_indices(vid,missing_now,token,config):
                raise RuntimeError('Native decoder did not produce all requested ordinal frames')
            self.perf_monitor.record_extract(time.perf_counter()-started, len({i//k for i in missing}), vid,
                                            plan=getattr(self._worker_context, 'plan', None))
            return True
        except Exception as ex:
            if cancelled():
                return True
            bank.disable(path)
            self._debug_video('Native decode fallback: %s: %s' % (path, ex))
            return False

    def _save_frame(self, video_path, frame_start, frame_end, video_idx, max_retries=1, config=None):
        '''Decode incrementally when available, otherwise use the exact FFmpeg fallback.'''
        config = config if config is not None else copy.copy(self.shared_config)
        if not self._raw_format_current(config):return
        if self._decode_incremental(video_path, frame_start, frame_end, video_idx, config):
            return
        config = config if config is not None else copy.copy(self.shared_config)
        token = getattr(self._worker_context, "token", None)
        if token is not None and token != self._window_token:
            return
        step = config.skip_frames + 1
        start_time = time.perf_counter()
        cache_dir = config.video_path[video_idx]
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        filename_for = lambda idx: self._filename_converter(idx, video_idx, config)
        last_error = None
        owned_tmp_prefixes = []
        fast_seek = self._fast_seek_paths.get(str(video_path), False)
        has_ffmpeg_input = callable(getattr(ffmpeg, "input", None))

        def list_missing(a, b):
            if token is not None:
                with self._cache_guard:
                    if token != self._window_token:
                        return []
                    lo, hi = self._raw_windows.get(video_idx, (a, b+1))
                a, b = max(a,lo), min(b,hi-1)
            miss = []
            for idx in range(a, b + 1):
                dst = os.path.join(cache_dir, filename_for(idx))
                try:
                    if (not os.path.exists(dst)) or os.path.getsize(dst) == 0:
                        miss.append(idx)
                except Exception:
                    miss.append(idx)
            return self._active_raw_indices(video_idx,miss,token,config)

        def chunks(seq):
            if not seq: return []
            run = [seq[0]]; out = []
            for x in seq[1:]:
                if x == run[-1] + 1: run.append(x)
                else: out.append((run[0], run[-1])); run = [x]
            out.append((run[0], run[-1]))
            return out

        def extract_ranges(ranges, allow_fast_seek=True):
            nonlocal last_error
            for s, e in ranges:
                active=self._active_raw_indices(video_idx,range(s,e+1),token,config)
                if not active:continue
                s,e=active[0],active[-1]
                suffix = f"{os.getpid()}_{threading.get_ident()}_{time.time_ns()}"
                tmp_prefix = f"__tmp_{video_idx}_{suffix}_"
                owned_tmp_prefixes.append(tmp_prefix)
                extension = cache_extension(config)
                tmp_tpl = os.path.join(cache_dir, f"{tmp_prefix}%d.{extension}")
                if fast_seek and allow_fast_seek:
                    fps = float(config.video_fps_list[video_idx])
                    cmd = [
                        self._video_command('ffmpeg'), "-hide_banner", "-loglevel", "error",
                        "-threads", "1", "-ss", f"{s * step / fps:.9f}",
                        "-i", str(video_path), "-map", "0:v:0",
                    ]
                    if step > 1:
                        cmd.extend(["-vf", f"select=not(mod(n\\,{step}))"])
                    cmd.extend([
                        "-fps_mode", "passthrough", "-frames:v", str(e - s + 1),
                        "-threads:v", "1",
                        *(["-c:v","png","-pix_fmt","rgb24","-compression_level",str(cache_png_level(config))] if cache_extension(config)=="png" else ffmpeg_jpeg_args(config)), "-start_number", str(s), "-y", tmp_tpl,
                    ])
                    try:
                        cp = run_video_process(
                            cmd, capture_output=True, encoding="utf-8",
                            errors="replace", check=False,
                            **self._video_process_options(),
                        )
                        if cp.returncode != 0:
                            last_error = (cp.stderr or cp.stdout or "").strip() or f"ffmpeg exit code {cp.returncode}"
                    except Exception as ex:
                        last_error = str(ex)
                else:
                    # Each range is contiguous in logical frame space. Keep
                    # the filter bounded even for large prefetch windows.
                    sel = f'between(n,{s * step},{e * step})'
                    if step > 1:
                        sel += f'*not(mod(n,{step}))'
                    try:
                        if has_ffmpeg_input:
                            stream = ffmpeg.input(str(video_path), threads=1).filter('select', sel)
                            cmd = (
                                stream
                                .output(tmp_tpl, fps_mode='passthrough', vframes=e - s + 1, threads=1, **({'vcodec':'png','pix_fmt':'rgb24','compression_level':cache_png_level(config)} if cache_extension(config)=='png' else ffmpeg_jpeg_options(config)), start_number=s)
                                .global_args('-threads', '1', '-hide_banner', '-loglevel', 'error')
                                .overwrite_output()
                                .compile(cmd=self._video_command('ffmpeg'))
                            )
                            cp = run_video_process(cmd, capture_output=True, encoding='utf-8',
                                                errors='replace', check=False,
                                                **self._video_process_options())
                            if cp.returncode:
                                last_error = cp.stderr or cp.stdout
                        else:
                            # Keep absolute frame indexing even without ffmpeg-python.
                            cmd = [
                                self._video_command('ffmpeg'), '-hide_banner', '-loglevel', 'error',
                                '-threads', '1', '-i', str(video_path), '-map', '0:v:0',
                                '-vf', 'select=' + sel.replace(',', r'\,'),
                                '-fps_mode', 'passthrough', '-frames:v', str(e - s + 1),
                                '-threads:v', '1',
                                *(['-c:v','png','-pix_fmt','rgb24','-compression_level',str(cache_png_level(config))] if cache_extension(config)=='png' else ffmpeg_jpeg_args(config)), '-start_number', str(s), '-y', tmp_tpl,
                            ]
                            cp = run_video_process(cmd, capture_output=True, encoding='utf-8', errors='replace', check=False,
                                                **self._video_process_options())
                            if cp.returncode:
                                last_error = cp.stderr or cp.stdout
                    except Exception as ex:
                        stderr = getattr(ex, 'stderr', None)
                        last_error = stderr.decode('utf-8', errors='replace') if isinstance(stderr, bytes) else str(ex)
                        self._debug_video(f"[Extract] error: ffmpeg processing failed, reason={ex}")
                # All commands set start_number=s. A missing ordinal must
                # remain missing for absolute-frame retry, never slide later
                # frames into its slot.
                for idx in range(s, e + 1):
                    src = os.path.join(cache_dir, f'{tmp_prefix}{idx}.{extension}')
                    try:
                        if not os.path.getsize(src):
                            continue
                    except FileNotFoundError:
                        continue
                    dst = os.path.join(cache_dir, filename_for(idx))
                    try:
                        with self._raw_io_lock(video_idx, config):
                            with self._cache_guard:
                                keep_start, keep_end = self._raw_windows.get(video_idx, (0, 0))
                                valid = self._raw_format_current(config) and (token is None or (token == self._window_token and keep_start <= idx < keep_end))
                            if valid:
                                os.replace(src, dst)
                                with self._cache_guard:
                                    keep_start, keep_end = self._raw_windows.get(video_idx, (0, 0))
                                    valid = self._raw_format_current(config) and (token is None or (token == self._window_token and keep_start <= idx < keep_end))
                                if not valid:
                                    os.remove(dst)
                            else:
                                os.remove(src)
                    except Exception:
                        try:
                            os.remove(src)
                        except Exception:
                            pass

        missing = list_missing(frame_start, frame_end)
        k = max(1, int(config.count_per_action))
        requested_batches = len({idx // k for idx in missing})
        if missing:
            extract_ranges(chunks(missing))

        attempt = 0
        while attempt < max_retries:
            if token is not None and token != self._window_token:
                break
            missing = list_missing(frame_start, frame_end)
            if not missing:
                break
            # If timestamp seeking did not produce every requested frame,
            # retry with the original absolute-frame selection.
            extract_ranges(chunks(missing), allow_fast_seek=False)
            attempt += 1

        missing = self._active_raw_indices(video_idx,list_missing(frame_start,frame_end),token,config)
        if missing and self._raw_format_current(config) and (token is None or token == self._window_token):
            detail = f"video={video_idx}, source={video_path}, miss={missing[:5]}"
            reason=last_error or 'FFmpeg completed without producing all requested active frames'
            detail = f"{detail}, err={reason}"
            self._debug_video(f"[Extract] final failure {detail}")
            self._set_video_status(f"Video extract failed: {detail}")

        try:
            for name in os.listdir(cache_dir):
                if name.endswith('.'+cache_extension(config)) and any(name.startswith(prefix) for prefix in owned_tmp_prefixes):
                    try: os.remove(os.path.join(cache_dir, name))
                    except: pass
        except Exception:
            pass

        if token is not None:
            # Reuse the final missing-frame scan already performed above;
            # publishing readiness must not add per-frame filesystem scans.
            missing_batches = {idx // k for idx in missing}
            for local in range(frame_start // k, frame_end // k + 1):
                start, end = self._batch_range(int(config.video_num_list[video_idx]), k, local)
                if frame_start <= start and end <= frame_end:
                    self._mark_raw_batch_ready(video_idx, local, token, local not in missing_batches)

        if requested_batches and (token is None or token == self._window_token):
            self.perf_monitor.record_extract(time.perf_counter() - start_time,
                                             requested_batches, video_idx,
                                             plan=getattr(self._worker_context, 'plan', None))

    def validate_video_inputs(self, paths, *, translate=str):
        # Selection filters are only hints; manual paths may be image folders.
        if not paths:
            raise ValueError('No video files selected; choose video files or turn off Video mode for images')
        for path in paths:
            try:
                valid = Path(path).is_file() and Path(path).suffix.lower() in self.VIDEO_EXTENSIONS
            except (OSError, ValueError, TypeError):
                valid = False
            if not valid:
                raise UnsupportedVideoFile(path, translate)

    def _collect_batch_frame_paths(self, video_idx: int, batch_idx: int, config=None):
        config = self.shared_config if config is None else config
        if video_idx >= len(getattr(config, "video_path", [])):
            return []
        n = int(config.video_num_list[video_idx]) if video_idx < len(config.video_num_list) else 0
        k = max(1, int(getattr(config, "count_per_action", 1)))
        if n <= 0:
            return []
        max_batch = (n + k - 1) // k if n > 0 else 0
        if max_batch <= 0:
            return []
        clamped_idx = batch_idx if batch_idx < max_batch else (max_batch - 1)
        cs, ce = self._batch_range(n, k, clamped_idx)
        if cs is None or ce is None or cs > ce:
            return []

        v_dir = config.video_path[video_idx]
        with self._cache_guard:
            known_ready = (video_idx, clamped_idx) in self._raw_ready_batches
        if known_ready:
            return [os.path.join(v_dir, self._filename_converter(idx, video_idx, config)) for idx in range(cs,ce+1)]
        frames = []
        with self._raw_io_lock(video_idx, config):
            for idx in range(cs, ce + 1):
                fn = self._filename_converter(idx, video_idx, config)
                p = os.path.join(v_dir, fn)
                if os.path.exists(p):
                    frames.append(p)
        return frames

    def _batch_range(self, n, k, b):
        """Return the logical frame range [start, end] for batch b (inclusive). Invalid -> (None, None)."""
        if n <= 0 or k <= 0 or b < 0:
            return (None, None)
        start = b * k
        if start >= n:
            return (None, None)
        end = min(n - 1, start + k - 1)
        return (start, end)

    def _list_missing_range(self, video_idx, a, b, config=None):
        if a is None or b is None or a > b:
            return []
        config = self.shared_config if config is None else config
        cache_dir = os.path.abspath(config.video_path[video_idx])

        def scan(*, trust_files):
            miss = []
            for idx in range(a, b + 1):
                filename = self._filename_converter(idx, video_idx, config)
                path = os.path.join(cache_dir, filename)
                if not getattr(config, '_require_original', False):
                    key = os.path.normpath(os.path.join(config.video_path[video_idx], filename))
                    with self._cache_guard:
                        if key in self._pending_raw:
                            continue
                    frame = self._deferred.get(key) if self._deferred is not None else None
                    if frame is not None and frame.token == self._window_token:
                        continue
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                if size <= 0:
                    miss.append(idx)
                elif not trust_files:
                    return None
            return miss

        # A slow atomic rename for a different frame must not block the
        # next decode. A memory hit or an absent file needs no disk lease.
        # Recheck any positive file hit under the cleanup/commit lock.
        lock = self._raw_io_lock(video_idx, config)
        if not lock.acquire(blocking=False):
            if not getattr(config, '_require_original', False):
                missing = scan(trust_files=False)
                if missing is not None:
                    return missing
            lock.acquire()
        try:
            return scan(trust_files=True)
        finally:
            lock.release()
