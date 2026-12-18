"""Headless regressions using the production VideoManager and real FFmpeg.

Run with the application's Python environment and FFmpeg on PATH:
    python -m unittest test_video_cache -v
"""
import ast
import atexit
import copy
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref
import zlib
from collections import deque
from contextlib import ExitStack, closing
from concurrent.futures import ALL_COMPLETED, CancelledError, Future, InvalidStateError, ThreadPoolExecutor, wait
from fractions import Fraction
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ffmpeg
import numpy as np
from PIL import Image


# Load the actual classes without importing the GUI/application startup tree.
source = Path(__file__).resolve().parents[2] / 'src/mulimgviewer/src/video_manager.py'
sys.path.insert(0, str(source.parent))
from pipeline_executor import prepared, gather, run_inline
from mulimgviewer.src.data import SharedConfig
# The dynamically loaded production classes use these imports via globals().
from mulimgviewer.src.viewer_backend import PageEncoding, PublishedPage  # skipcq: PY-W2000
from mulimgviewer.src.cache_layout import MediaLayout, CachedCanvas  # skipcq: PY-W2000
from mulimgviewer.src.video_writer import CacheWriter, FileLocks  # skipcq: PY-W2000
from video_source import VIDEO_EXTENSIONS, folder_videos, page_count, page_segments, raw_dependencies, stream_metadata
from image_encoding import jpeg_quality, ffmpeg_jpeg_args, ffmpeg_jpeg_options
from video_source import frame_filename, video_source_names
from image_encoding import cache_extension, cache_png_level, cache_png_options
from mulimgviewer.src.cache_layout import open_rendered_canvas, page_name, save_cache_image, write_page_catalog, remove_page_catalog
from playback_policy import (AdaptiveThreadAllocator, optimize_thread_allocation,
                              available_memory_bytes, stitch_memory_limit, buffer_levels, buffer_priority, ThreadAllocation)
from resources import run_video_process
from playback_policy import allocate_stages, decode_allocation, prefetch_groups  # skipcq: PY-W2000
from pipeline_executor import PipelineWorkers
from playback_policy import AdaptiveAdmissionBudget
from video_decoder import DecoderBank, DecoderSession, NativePreview, NativePngEncoder  # skipcq: PY-W2000
from canvas import DiskCanvas, PixelCache, source_resolution, rgba_display, video_preview_gap  # skipcq: PY-W2000
from playback_policy import PlaybackPacer, ProductionJob, completion_estimates, refill_guard
tree = ast.parse(source.read_text(encoding='utf-8'))
classes = [node for node in tree.body if isinstance(node, ast.ClassDef)
           and node.name in ('PerformanceMonitor', 'VideoManager', 'VideoPageCache')]
exec(compile(ast.Module(body=classes, type_ignores=[]), str(source), 'exec'), globals())
VideoPageCache = globals()['VideoPageCache']
VideoManager = globals()['VideoManager']


class VideoMetadataTests(unittest.TestCase):
    def test_unavailable_average_rate_does_not_collapse_a_long_video_to_one_frame(self):
        for invalid, duration in (('0/0', '1001'), ('0/1', '0'), ('N/A', None), ('-1/1', '1001'), (None, 'N/A')):
            with self.subTest(rate=invalid, duration=duration):
                stream = dict(codec_type='video', avg_frame_rate=invalid, r_frame_rate='30000/1001',
                              duration=duration)
                _, fps, count = stream_metadata({'streams': [stream], 'format': {'duration': '1001'}})
                self.assertAlmostEqual(fps, 30000 / 1001)
                self.assertEqual(count, 30000)

    def test_longer_audio_track_does_not_slow_the_video_clock(self):
        stream = dict(codec_type='video', nb_frames='240', r_frame_rate='24/1')
        info = {'streams': [stream], 'format': {'duration': '20'}}
        self.assertEqual(stream_metadata(info)[1:], (24., 240))
        del stream['r_frame_rate']
        self.assertEqual(stream_metadata(info)[1:], (12., 240))

    def test_frame_count_and_duration_take_precedence_over_nominal_rate(self):
        stream = dict(codec_type='video', avg_frame_rate='0/0', r_frame_rate='50/1',
                      nb_frames='240', duration='10')
        self.assertEqual(stream_metadata({'streams': [stream]})[1:], (24., 240))
        stream.update(avg_frame_rate='25/1', duration='0')
        self.assertEqual(stream_metadata({'streams': [stream]})[1:], (25., 240))


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg executable required')
class VideoCacheTests(unittest.TestCase):
    def setUp(self):
        self.previous_dir = os.getcwd()
        self.temp = tempfile.TemporaryDirectory()
        os.chdir(self.temp.name)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=80x48:rate=10:duration=8', '-c:v', 'mpeg4',
                        '-y', 'sample.mp4'], check=True, capture_output=True)
        self.cfg = SharedConfig()
        self.cfg.video_mode = True
        self.cfg.cache_multiplier = 3
        self.cfg.batch_idx = 20
        self.cfg.video_fps_list = [10.0, 10.0]
        self.cfg.video_num_list = [80, 80]
        self.cfg.real_video_path = [str(Path('sample.mp4').resolve())] * 2
        self.cfg.video_path = ['cache_frames/a', 'cache_frames/b']
        for path in self.cfg.video_path:
            Path(path).mkdir(parents=True)
        manager = SimpleNamespace(layout_params=[None] * 33, action_count=0)
        manager.set_action_count = lambda value: setattr(manager, 'action_count', value)
        self.owner = SimpleNamespace()
        # SimpleNamespace cannot be weak-referenced.
        class Owner:
            pass
        self.owner = Owner()
        self.owner.ImgManager = manager
        self.owner.compose_current_frame = lambda *a, **k: (Image.new('RGB', (80, 48)), 0)
        self.vm = VideoManager(self.owner, self.cfg, manager, frame_renderer=self.owner.compose_current_frame)
        self.vm._mark_batch_processed = lambda: None
        self.vm._set_video_status = lambda message: None

    def tearDown(self):
        self.vm._cache_executor.shutdown(wait=True)
        self.vm.shutdown()
        self.vm.executor.shutdown(wait=True)
        self.vm.stitch_executor.shutdown(wait=True)
        self.vm._maintenance_executor.shutdown(wait=True)
        self.vm._display_executor.shutdown(wait=True)
        os.chdir(self.previous_dir)
        self.temp.cleanup()

    def settle(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with self.vm._cache_guard:
                futures = set(self.vm._pending_extract.values()) | set(self.vm._window_stitches.values())
                if self.vm._cache_update_future is not None:
                    futures.add(self.vm._cache_update_future)
                if self.vm._cleanup_future is not None:
                    futures.add(self.vm._cleanup_future)
            if not futures:
                return
            for future in futures:
                if not future.cancelled():
                    try:
                        future.result(timeout=20)
                    except CancelledError:
                        pass  # A moving window may cancel after the check above.
        self.fail('Background work did not settle')

    def assert_window(self, lo, hi):
        self.settle()
        files = {int(p.stem.split('_')[1])-1 for p in self.vm.disk_cache_dir.glob('page_*.'+cache_extension(self.cfg))}
        self.assertEqual(files, set(range(lo, hi + 1)))
        for vid, directory in enumerate(self.cfg.video_path):
            start, end = self.vm._raw_windows.get(vid, (0, 0))
            names = {self.vm._filename_converter(i, vid) for i in range(start, end)}
            self.assertEqual({p.name for p in Path(directory).glob('*.jpeg')}, names)
        self.assertFalse(list(Path('cache_frames').rglob('__tmp_*')))

    def test_legacy_extract_with_retired_format_cannot_publish(self):
        old=copy.copy(self.cfg)
        self.cfg.cache_save_format=1
        self.vm._save_frame(self.cfg.real_video_path[0],20,21,0,config=old)
        self.assertFalse(list(Path(self.cfg.video_path[0]).glob('*.jpeg')))

    def test_rapid_next_retired_frames_are_not_reported_as_legacy_extract_failures(self):
        vm=self.vm;vm._window_token='rapid-next';vm._raw_windows={0:(20,25)}
        vm._worker_context.token='rapid-next'
        original=vm._filename_converter;calls={};statuses=[]
        def filename(index,*args):
            calls[index]=calls.get(index,0)+1
            if index==20 and calls[index]==2:vm._raw_windows={0:(40,45)}
            return original(index,*args)
        try:
            with patch.object(vm,'_decode_incremental',return_value=False), \
                    patch.object(vm,'_filename_converter',side_effect=filename), \
                    patch.object(vm,'_set_video_status',side_effect=statuses.append), \
                    patch.dict(vm._save_frame.__globals__,run_video_process=lambda *args,**kwargs:SimpleNamespace(returncode=0,stderr='',stdout='')):
                vm._save_frame(self.cfg.real_video_path[0],20,24,0,max_retries=0,config=self.cfg)
            self.assertFalse(statuses,statuses)
        finally:del vm._worker_context.token

    def test_native_partial_window_shift_does_not_disable_incremental_decoder(self):
        vm=self.vm
        if not vm._decoder_bank.available:self.skipTest('PyAV required')
        vm._window_token='partial-next';vm._raw_windows={0:(20,25)}
        vm._worker_context.token='partial-next'
        scans=[]
        def missing(*args):
            scans.append(1)
            if len(scans)==1:return list(range(20,25))
            vm._raw_windows={0:(21,25)}
            return [20]  # A concurrently cleaned prefix, not a codec failure.
        try:
            with patch.object(vm,'_list_missing_range',side_effect=missing), \
                    patch.object(vm,'_publish_raw_ready'), \
                    patch('video_decoder.DecoderSession.frames',return_value=iter(())):
                self.assertTrue(vm._decode_incremental(self.cfg.real_video_path[0],20,24,0,self.cfg))
            self.assertNotIn(self.cfg.real_video_path[0],vm._decoder_bank.disabled)
        finally:del vm._worker_context.token

    def test_genuine_active_frame_extract_failure_is_not_suppressed(self):
        vm=self.vm;statuses=[]
        with patch.object(vm,'_decode_incremental',return_value=False), \
                patch.object(vm,'_set_video_status',side_effect=statuses.append), \
                patch.dict(vm._save_frame.__globals__,run_video_process=lambda *args,**kwargs:SimpleNamespace(returncode=1,stderr='test codec failure',stdout='')):
            vm._save_frame(self.cfg.real_video_path[0],20,24,0,max_retries=0,config=self.cfg)
        self.assertEqual(len(statuses),1)
        self.assertIn('Video extract failed',statuses[0])
        self.assertIn('test codec failure',statuses[0])
        self.assertIn('20',statuses[0])

    def test_long_container_without_frame_count_never_decodes_to_count_metadata(self):
        metadata = {'streams': [{'codec_type': 'video', 'width': 1280, 'height': 720,
                    'avg_frame_rate': '785649/32768', 'r_frame_rate': '785649/32768',
                    'duration': '10703.951000'}]}
        with patch.object(self.vm, '_probe_json', return_value=metadata) as probe, patch.dict(
                self.vm._get_meta.__globals__,
                run_video_process=lambda *args, **kwargs:self.fail('Scanned the video to count frames')):
            fps, total = self.vm._get_meta('three_hour_film.mp4')
        self.assertAlmostEqual(fps, 785649/32768)
        self.assertEqual(total, round(fps*10703.951))
        self.assertFalse(self.vm._fast_seek_paths['three_hour_film.mp4'])
        probe.assert_called_once()
        self.assertNotIn('-count_frames', probe.call_args[0][0])

    def test_raw_window_rebuild_never_exposes_a_partial_map_to_cancellation(self):
        self.vm._raw_windows = {0:(0,80),1:(0,80)}
        original = self.vm._batch_range
        observed = []
        def probe(*args):
            observed.append(len(self.vm._raw_windows))
            return original(*args)
        with patch.object(self.vm,'_batch_range',side_effect=probe):
            self.vm.update_cache()
            self.assert_window(14,26)
        self.assertTrue(observed)
        self.assertTrue(all(count==2 for count in observed))

    def test_transient_seek_cancellation_does_not_disable_native_decoder(self):
        if not self.vm._decoder_bank.available:self.skipTest('PyAV required')
        self.vm._window_token = 'cancel'
        self.vm._worker_context.token = 'cancel'
        self.vm._raw_windows = {0:(0,80),1:(0,80)}
        def interrupted(_decoder,*args,**_kwargs):
            cancelled = args[3]
            self.vm._raw_windows = {0:(50,60),1:(0,80)}
            self.assertTrue(cancelled())
            self.vm._raw_windows = {0:(0,80),1:(0,80)}
            return iter(())
        try:
            with patch('video_decoder.DecoderSession.frames',interrupted):
                self.assertTrue(self.vm._decode_incremental(self.cfg.real_video_path[0],0,0,0,self.cfg))
            self.assertNotIn(self.cfg.real_video_path[0],self.vm._decoder_bank.disabled)
        finally:del self.vm._worker_context.token

    def test_parallel_frame_preparation_preserves_pixels_and_publishes_complete_pages(self):
        self.cfg.cache_save_format = 1
        self.cfg.count_per_action = 3
        if not self.vm._decoder_bank.available:self.skipTest('PyAV required')
        original_store = self.vm._store_decoded_frame
        entered,release = threading.Event(),threading.Event()
        active = set()
        seen = []
        lock = threading.Lock()
        def store(*args):
            with lock:
                active.add(threading.get_ident())
                if len(active)==2:entered.set()
            if not release.wait(3):raise TimeoutError('Parallel frame writers did not start')
            return original_store(*args)
        def publish(video,local,token,config):
            first,last = self.vm._batch_range(config.video_num_list[video],3,local)
            self.assertFalse(self.vm._list_missing_range(video,first,last,config))
            seen.append(local)
        self.vm._worker_context.native_threads = 5
        # A tiny fixture models a 4K stream's allocation without a large asset.
        self.vm._video_dimensions[self.cfg.real_video_path[0]] = (4096,2304)
        def allow():
            entered.wait(3);release.set()
        waiter = threading.Thread(target=allow);waiter.start()
        try:
            with patch.object(self.vm,'_store_decoded_frame',side_effect=store), patch.object(
                    self.vm,'_publish_raw_ready',side_effect=publish):
                self.assertTrue(self.vm._decode_incremental(self.cfg.real_video_path[0],0,5,0,self.cfg))
            self.assertTrue(entered.is_set())
            self.assertLessEqual(len(active),2)
            self.assertTrue({0,1}.issubset(seen))
            with DecoderBank(0).lease(self.cfg.real_video_path[0],10.,False,80*48) as decoder:
                for index,image in decoder.frames(0,5,1,lambda:False,buffer_images=True):
                    try:
                        with Image.open(Path(self.cfg.video_path[0])/self.vm._filename_converter(index,0)) as cached:
                            self.assertEqual(cached.tobytes(),image.tobytes())
                    finally:image.close()
        finally:
            release.set();waiter.join(4)
            del self.vm._worker_context.native_threads

    def test_jpeg_native_and_ffmpeg_paths_use_quality_and_full_chroma(self):
        for native in (True,False):
            tables=[]
            for quality in (20,95):
                with self.subTest(native=native,quality=quality):
                    for folder in self.cfg.video_path:
                        for path in Path(folder).iterdir():path.unlink()
                    self.cfg.save_quality=quality
                    with patch.object(self.vm,'_decode_incremental',return_value=False) if not native else ExitStack():
                        self.vm._save_frame(self.cfg.real_video_path[0],20,21,0,config=self.cfg)
                    path=Path(self.cfg.video_path[0])/self.vm._filename_converter(20,0)
                    with Image.open(path) as image:
                        # FFmpeg may use identical non-unit MCU sampling factors
                        # for all three channels: still full-resolution 4:4:4.
                        factors=[(h,v) for _,h,v,_ in image.layer]
                        self.assertEqual(len(factors),3)
                        self.assertEqual(len(set(factors)),1)
                        tables.append(sum(image.quantization[0]))
            self.assertGreater(tables[0],tables[1])

    def test_quality_change_invalidates_raw_files_and_rejects_old_producers(self):
        path=Path(self.cfg.video_path[0])/'cached.jpeg';path.write_bytes(b'old')
        temporary = path.with_name('__tmp_native_active.jpeg')
        temporary.write_bytes(b'pending')
        old=copy.copy(self.cfg)
        self.cfg.save_quality=70
        self.assertNotEqual(self.vm._cache_context_token(old),self.vm._cache_context_token())
        self.assertFalse(self.vm._raw_format_current(old))
        self.assertTrue(self.vm._prepare_raw_quality(self.cfg))
        self.assertFalse(path.exists())
        self.assertTrue(temporary.exists(), 'Only the active producer may retire its temporary file')
        path.write_bytes(b'new')
        self.assertTrue(self.vm._prepare_raw_quality(self.cfg))
        self.assertEqual(path.read_bytes(),b'new')
        self.cfg.save_quality=100
        self.assertTrue(self.vm._prepare_raw_quality(self.cfg))
        self.assertFalse(path.exists())

    def test_raw_ready_callback_does_not_hold_other_frame_writers(self):
        token = 'ready'
        self.vm._window_token = token
        self.vm._raw_windows = {0: (0, 80)}
        self.cfg.count_per_action = 1
        future = Future()
        self.vm._raw_batch_futures[(0, 2)] = future
        observed = []

        def acquire_from_other_writer():
            acquired = self.vm._cache_guard.acquire(blocking=False)
            if acquired:
                self.vm._cache_guard.release()
            return acquired

        with ThreadPoolExecutor(1) as concurrent:
            future.add_done_callback(lambda _: observed.append(
                concurrent.submit(acquire_from_other_writer).result(timeout=2)))
            self.vm._publish_raw_ready(0, 2, token, self.cfg, committed=True)
        self.assertEqual(observed, [True])

    def test_png_compression_change_retires_old_raw_cache(self):
        self.cfg.cache_save_format = 1
        path = Path(self.cfg.video_path[0]) / 'cached.png'
        path.write_bytes(b'fast')
        old = copy.copy(self.cfg)
        self.cfg.cache_png_compression_level = 6
        self.assertFalse(self.vm._raw_format_current(old))
        self.assertNotEqual(self.vm._cache_context_token(old), self.vm._cache_context_token())
        self.assertTrue(self.vm._prepare_raw_quality(self.cfg))
        self.assertFalse(path.exists())
        path.write_bytes(b'balanced')
        self.assertTrue(self.vm._prepare_raw_quality(self.cfg))
        self.assertEqual(path.read_bytes(), b'balanced')

    def test_png_native_and_ffmpeg_paths_write_real_lossless_png(self):
        self.cfg.cache_save_format=1
        from itertools import product
        for native, level in product((True, False), (1, 6, 9)):
            with self.subTest(native=native, level=level):
                self.cfg.cache_png_compression_level = level
                if native and not self.vm._decoder_bank.available:continue
                for folder in self.cfg.video_path:
                    for p in Path(folder).iterdir():p.unlink()
                if native:
                    self.vm._save_frame(self.cfg.real_video_path[0],20,21,0,config=self.cfg)
                else:
                    with patch.object(self.vm,'_decode_incremental',return_value=False):
                        self.vm._save_frame(self.cfg.real_video_path[0],20,21,0,config=self.cfg)
                for index in (20,21):
                    path=Path(self.cfg.video_path[0])/self.vm._filename_converter(index,0)
                    self.assertEqual(path.suffix,'.png')
                    with Image.open(path) as image:
                        self.assertEqual(image.format,'PNG')
                        self.assertEqual(image.size,(80,48))
                if native:
                    import av
                    with av.open(self.cfg.real_video_path[0]) as container:
                        reference=next(frame for i,frame in enumerate(container.decode(video=0)) if i==20).to_image()
                    with Image.open(Path(self.cfg.video_path[0])/self.vm._filename_converter(20,0)) as image:
                        self.assertEqual(image.convert('RGB').tobytes(),reference.convert('RGB').tobytes())

    def test_format_change_reschedules_cleanup_even_when_window_bounds_do_not_move(self):
        self.vm.update_cache();self.settle()
        previous=self.vm._stitch_window
        self.cfg.cache_save_format=1
        with patch.object(self.vm,'_schedule_video_cleanup') as schedule:
            self.assertTrue(self.vm._cache_context_changed())
            schedule.reset_mock()  # Initial invalidation cleanup may already have exited.
            self.vm.update_cache();self.settle()
            self.assertEqual(self.vm._stitch_window,previous)
            schedule.assert_called()
        self.vm._schedule_video_cleanup();self.settle()
        for folder in self.cfg.video_path:
            self.assertFalse(list(Path(folder).glob('*.jpeg')))
            self.assertTrue(list(Path(folder).glob('*.png')))

    def test_png_window_refills_and_cleans_outside_frames(self):
        self.cfg.cache_save_format=1
        self.vm.update_cache();self.settle()
        for video,directory in enumerate(self.cfg.video_path):
            first,last=self.vm._raw_windows[video]
            self.assertEqual({p.name for p in Path(directory).glob('*.png')},
                {self.vm._filename_converter(i,video) for i in range(first,last)})
            self.assertFalse(list(Path(directory).glob('*.jpeg')))
        self.cfg.batch_idx=60;self.vm.update_cache();self.settle()
        for video,directory in enumerate(self.cfg.video_path):
            first,last=self.vm._raw_windows[video]
            self.assertEqual({p.name for p in Path(directory).glob('*.png')},
                {self.vm._filename_converter(i,video) for i in range(first,last)})

    def test_raw_readers_survive_window_trim_and_are_removed_after_release(self):
        self.vm.update_cache();self.settle()
        token=self.vm._window_token
        first,last=self.vm._batch_range(80,self.cfg.count_per_action,20)
        path=Path(self.cfg.video_path[0])/self.vm._filename_converter(first,0)
        def waiting(*args,**kwargs):
            yield Future()
        with patch.object(self.vm,'_run_window_stitch_leased_steps',side_effect=waiting):
            steps=self.vm._run_window_stitch_steps(20,[(0,20)],token)
            next(steps)
        try:
            self.cfg.batch_idx=60;self.vm.update_cache();self.settle()
            self.vm._trim_video_window()
            self.assertTrue(path.is_file(),'Cleanup deleted a frame with an active reader')
        finally:steps.close()
        self.vm._maintenance_executor.submit(lambda:None).result(timeout=5)
        self.assertFalse(path.exists())
        self.assertFalse(self.vm._raw_readers)

    def test_cleanup_active_directories_need_no_repeated_realpath_but_stale_dirs_retire(self):
        self.vm.update_cache()
        self.settle()
        with patch.object(Path,'resolve',side_effect=AssertionError('unexpected active-directory resolution')):
            self.vm._trim_video_window()
        obsolete=Path('cache_frames/obsolete')
        obsolete.mkdir()
        (obsolete/'old.jpeg').write_bytes(b'old')
        self.vm._trim_video_window()
        self.assertFalse(obsolete.exists())
        self.assertTrue(all(Path(p).exists() for p in self.cfg.video_path))

    def test_equal_video_basenames_have_distinct_source_folders(self):
        self.cfg.real_video_path=['first/clip.mp4','second/clip.mp4']
        self.vm.init_video_frame_cache()
        a,b=map(Path,self.cfg.video_path)
        self.assertNotEqual(a,b)
        self.assertEqual(a,Path('cache_frames/sources/clip/frames'))
        self.assertEqual(b,Path('cache_frames/sources/clip_002/frames'))

    def test_reusing_source_folder_retries_locked_frames_and_skips_busy_temporaries(self):
        self.cfg.real_video_path = ['first/clip.mp4']
        self.vm.init_video_frame_cache()
        directory = Path(self.cfg.video_path[0])
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / '__tmp_old.png'
        frames = [directory / self.vm._filename_converter(index, 0) for index in range(2)]
        for path in [temporary, *frames]:
            path.write_bytes(b'old')
        self.cfg.real_video_path = ['second/clip.mp4']
        unlink = Path.unlink
        attempts = []

        def busy(path, *args, **kwargs):
            if path == temporary:
                raise PermissionError('temporary still in use')
            if path == frames[0]:
                attempts.append(path)
                if len(attempts) == 1:
                    raise PermissionError('recently closed frame')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', busy):
            self.vm.init_video_frame_cache()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.vm._list_missing_range(0, 0, 1), [0, 1])
        self.assertTrue(temporary.exists())

    def test_reusing_source_folder_rejects_a_persistently_locked_frame(self):
        self.cfg.real_video_path = ['first/clip.mp4']
        self.vm.init_video_frame_cache()
        Path(self.cfg.video_path[0]).mkdir(parents=True, exist_ok=True)
        frame = Path(self.cfg.video_path[0]) / self.vm._filename_converter(0, 0)
        frame.write_bytes(b'old')
        self.cfg.real_video_path = ['second/clip.mp4']
        with patch.object(Path, 'unlink', side_effect=PermissionError('frame still in use')), \
                self.assertRaisesRegex(PermissionError, 'frame still in use'):
            self.vm.init_video_frame_cache()
        self.assertIsNone(self.vm._window_token)
        self.assertEqual(frame.read_bytes(), b'old')
        self.vm.init_video_frame_cache()
        self.assertEqual(self.vm._list_missing_range(0, 0, 0), [0])

    def test_byte_identical_files_are_independent_playback_sources(self):
        from mulimgviewer.src.video_manager import VideoManager as SessionVideoManager
        from mulimgviewer.src.viewer_session import ViewerSession

        original = Path('sample.mp4').resolve()
        replica = Path(shutil.copyfile(original, 'copy.mp4')).resolve()
        nested = Path('another')
        nested.mkdir()
        same_name = Path(shutil.copyfile(original, nested / original.name)).resolve()
        paths = list(map(str, (original, replica, same_name)))
        original_extract = SessionVideoManager._save_frame
        extracted = set()
        lock = threading.Lock()
        page = 60

        def extract(pipeline, path, first, last, video_idx, *args, **kwargs):
            if first <= page - 1 <= last:
                with lock:
                    extracted.add((path, video_idx))
            return original_extract(pipeline, path, first, last, video_idx, *args, **kwargs)

        with patch.object(SessionVideoManager, '_save_frame', extract), closing(ViewerSession()) as session:
            session.load(paths, dict(video_mode=True, choice_input_mode=2, row_col='1,3', power_mode=4))
            session.seek(page)
            session.render(layout_ready=True)
            self.assertEqual(session.presented_batch, page - 1)
            self.assertEqual(extracted, {(path, i) for i, path in enumerate(paths)})
            config = session.video_pipeline.shared_config
            self.assertEqual(list(map(str, config.real_video_path)), paths)
            self.assertEqual(len(set(config.video_path)), len(paths))

    def test_raw_cleanup_preserves_custom_results_and_inflight_temporaries(self):
        self.vm.update_cache();self.settle()
        for cleanup in (self.vm._trim_video_window,self.vm._cleanup_dead_directories):
            with self.subTest(cleanup=cleanup.__name__):
                root=self.vm.cache_dir/'algorithms'
                temporary=root/'tmp_live';temporary.mkdir(parents=True,exist_ok=True)
                marker=temporary/'writing.png';marker.write_bytes(b'in progress')
                result=root/'result_ready';result.mkdir(exist_ok=True)
                cached=result/'0.png';cached.write_bytes(b'cached')
                cleanup()
                self.assertTrue(marker.is_file(),'Raw cleanup removed an active custom processing directory')
                self.assertTrue(cached.is_file(),'Raw cleanup removed algorithm results owned by another stage')

    def test_unknown_cleanup_candidate_outside_resolved_root_is_preserved(self):
        self.vm.update_cache()
        self.settle()
        escape=Path('cache_frames/escape')
        escape.mkdir()
        (escape/'marker').write_bytes(b'keep')
        outside=Path('outside_cache')
        outside.mkdir()
        target=outside.resolve()
        original=Path.resolve
        def resolve(path,*args,**kwargs):
            if path==escape:return target
            return original(path,*args,**kwargs)
        with patch.object(Path,'resolve',new=resolve):self.vm._trim_video_window()
        self.assertTrue((escape/'marker').exists())
        self.assertTrue(outside.exists())

    def test_outer_window_batches_decode_and_reuses(self):
        with patch.object(self.vm, '_save_frame', wraps=self.vm._save_frame) as decode:
            self.vm.update_cache()
            self.assert_window(14, 26)
            # Native prefetch merges inner and outer pages on each side.
            # The FFmpeg fallback keeps separate inner and outer runs.
            initial_runs = 6 if self.vm._decoder_bank.available else 10
            self.assertEqual(decode.call_count, initial_runs)
            self.vm.update_cache()
            self.settle()
            self.assertEqual(decode.call_count, initial_runs)
            self.cfg.batch_idx = 23
            self.vm.update_cache()
            self.assert_window(14, 26)
            self.assertEqual(decode.call_count, initial_runs)
            self.cfg.batch_idx = 24
            self.vm.update_cache()
            self.assert_window(18, 30)
            self.assertEqual(decode.call_count, initial_runs + 2)
        self.cfg.batch_idx = 20
        self.cfg.cache_multiplier = 1
        self.vm.update_cache()
        self.assert_window(18, 22)

    def test_single_stream_throughput_refills_in_small_waves_without_changing_capacity(self):
        cfg = self.cfg
        cfg.video_path, cfg.real_video_path = cfg.video_path[:1], cfg.real_video_path[:1]
        cfg.video_num_list, cfg.video_fps_list = [80], [10.]
        cfg.is_playing, cfg.power_mode, cfg.manual_interval = True, 4, .001
        cfg.cache_num, cfg.cache_multiplier = 10, 2
        self.owner.memory_frames = True
        with patch.object(type(self.vm._decoder_bank), 'available', True), \
                patch.object(self.vm, '_queue_extract_run'), patch.object(self.vm, '_queue_window_stitch'):
            for direction in (1, -1):
                cfg.play_direction = direction
                self.vm._invalidate_stitch_cache()
                for step, shift in ((0, 0), (3, 0), (4, 4)):
                    cfg.batch_idx = 40 + direction * step
                    self.vm.update_cache()
                    self.settle()
                    center = 40 + direction * shift
                    self.assertEqual(self.vm._stitch_window, (center - 20, center + 20))
            cfg.manual_interval = .034
            cfg.batch_idx = 32
            self.vm.update_cache()
            self.settle()
            self.assertEqual(self.vm._stitch_window, (16, 56))

    def test_refill_threshold_in_both_directions(self):
        for multiplier in (2, 3):
            with self.subTest(multiplier=multiplier):
                self.cfg.cache_multiplier = multiplier
                self.cfg.batch_idx = 20
                self.vm._invalidate_stitch_cache()
                self.vm.update_cache()
                outer = 2 * multiplier
                self.assert_window(20 - outer, 20 + outer)
                # One batch beyond the threshold: retain the existing window.
                self.cfg.batch_idx = 20 - outer + 3
                self.cfg.play_direction = -1
                self.vm.update_cache()
                self.assert_window(20 - outer, 20 + outer)
                # Exactly cache_num batches from the left edge: refill now.
                self.cfg.batch_idx = 20 - outer + 2
                self.vm.update_cache()
                center = self.cfg.batch_idx
                self.assert_window(center - outer, center + outer)

    def test_video_end_does_not_force_window_to_move(self):
        self.cfg.batch_idx = 1
        self.vm.update_cache()
        self.assert_window(0, 7)
        self.cfg.batch_idx = 2
        self.vm.update_cache()
        self.assert_window(0, 7)
        self.cfg.batch_idx = 78
        self.vm.update_cache()
        self.assert_window(72, 79)
        self.cfg.batch_idx = 77
        self.vm.update_cache()
        self.assert_window(72, 79)

    def test_jump_while_workers_active(self):
        self.vm.update_cache()
        self.cfg.batch_idx = 60
        self.vm.update_cache()
        self.assert_window(54, 66)

    def test_cache_request_does_not_wait_for_decode(self):
        entered, release = threading.Event(), threading.Event()
        original = self.vm._save_frame
        def slow_decode(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('Test did not release decoder')
            return original(*args, **kwargs)
        try:
            with patch.object(self.vm, '_save_frame', slow_decode):
                self.vm.update_cache()
                self.assertTrue(entered.wait(2))
                # update_cache has returned while its decoder is still blocked.
                self.assertFalse(release.is_set())
                self.assertTrue(self.vm._cache_guard.acquire(timeout=0.2))
                self.vm._cache_guard.release()
                release.set()
                self.assert_window(14, 26)
        finally:
            release.set()

    def test_stitch_does_not_hold_cache_guard(self):
        entered, release = threading.Event(), threading.Event()
        compose = self.vm._frame_renderer
        def slow_compose(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('Test did not release compositor')
            return compose(*args, **kwargs)
        try:
            self.vm._frame_renderer = slow_compose
            self.vm.update_cache()
            self.assertTrue(entered.wait(3))
            self.assertTrue(self.vm._cache_guard.acquire(timeout=0.2))
            self.vm._cache_guard.release()
            # A jump is schedulable even while an old compositor is blocked.
            self.cfg.batch_idx = 60
            self.vm.update_cache()
            release.set()
            self.assert_window(54, 66)
        finally:
            release.set()

    def test_prepared_video_pixels_preserve_blank_layout_background(self):
        image = Image.new('RGBA', (80, 48), (0, 0, 0, 0))
        image.paste((240, 120, 60, 255), (12, 8, 68, 40))
        image.save('prepared.png')
        original, prepared, rgba = self.vm.prepare_video_image('prepared.png', (0, 0, 0, 0))
        self.assertEqual(original.size, (80, 48))
        self.assertEqual(prepared.size, (80, 48))
        self.assertEqual(prepared.tobytes(), image.tobytes())
        self.assertEqual(rgba, prepared.tobytes())
        self.assertTrue(prepared.readonly,'Display pixels should share their immutable RGBA buffer')

    def test_rgba_display_shares_one_buffer_preserves_alpha_and_keeps_cached_pixels_immutable(self):
        from canvas import rgba_display
        for mode,color in (('RGB',(40,80,120)),('RGBA',(40,80,120,42)),('L',50),('I;16',1000)):
            with self.subTest(mode=mode):
                source=Image.new(mode,(8,6),color)
                expected=source.convert('RGBA').tobytes()
                image,data=rgba_display(source)
                self.assertEqual(data,expected)
                self.assertTrue(image.readonly)
                source.close()
                self.assertEqual(image.tobytes(),expected)
                image.putpixel((0,0),(1,2,3,4))
                self.assertEqual(data,expected,'Copy-on-write must not mutate a retained buffer')
                image.close()

    def test_context_change_while_workers_active(self):
        self.vm.update_cache()
        self.cfg.skip_frames = 1
        self.cfg.video_num_list = [40, 40]
        self.vm.update_cache()
        self.assert_window(14, 26)

    def test_layout_invalidation_rebuilds_stitches(self):
        self.vm.update_cache()
        self.settle()
        self.vm._invalidate_stitch_cache()
        with patch.object(self.vm, '_save_frame', wraps=self.vm._save_frame) as decode:
            self.vm.update_cache()
            self.assert_window(14, 26)
            self.assertEqual(decode.call_count, 0)

    def test_skip_and_unequal_lengths(self):
        self.cfg.skip_frames = 2
        self.cfg.video_num_list = [27, 9]
        self.cfg.batch_idx = 22
        self.vm.update_cache()
        self.assert_window(16, 26)
        self.assertEqual(self.vm._raw_windows.get(1), (8, 9))

    def test_sequential_crosses_video_boundary(self):
        self.cfg.parallel_to_sequential = True
        self.cfg.video_num_list = [8, 8]
        self.cfg.batch_idx = 8
        self.vm.update_cache()
        self.assert_window(2, 14)

    def test_multi_frame_batches_and_end(self):
        self.cfg.count_per_action = 3
        self.cfg.batch_idx = 25
        self.vm.update_cache()
        self.assert_window(19, 26)

    def test_cli_missing_middle_frame_retries_only_that_ordinal(self):
        calls = []

        def write_partial(cmd, **kwargs):
            start = int(cmd[cmd.index('-start_number') + 1])
            calls.append(start)
            for index in ((2, 4) if len(calls) == 1 else (start,)):
                Path(cmd[-1].replace('%d', str(index))).write_bytes(bytes([index]))
            return SimpleNamespace(returncode=0)

        with patch.object(self.vm, '_decode_incremental', return_value=False), \
                patch.object(ffmpeg, 'input', None), \
                patch.object(sys.modules[__name__], 'run_video_process', write_partial):
            self.vm._save_frame(self.cfg.real_video_path[0], 2, 4, 0)
        directory = Path(self.cfg.video_path[0])
        self.assertEqual(calls, [2, 3])
        for index in range(2, 5):
            self.assertEqual((directory / self.vm._filename_converter(index, 0)).read_bytes(), bytes([index]))
        self.assertFalse(list(directory.glob('__tmp_*')))

    def test_cli_fallback_matches_absolute_frame_selection(self):
        self.vm._decoder_bank.disabled.update(self.cfg.real_video_path)
        self.cfg.video_path = self.cfg.video_path[:1]
        self.cfg.video_num_list = [40]
        self.cfg.skip_frames = 1
        self.cfg.batch_idx = 15
        with patch.object(ffmpeg, 'input', None):
            self.vm.update_cache()
            self.assert_window(9, 21)

    def test_fast_seek_matches_conservative_frames(self):
        self.cfg.skip_frames = 2
        self.cfg.video_num_list = [27, 27]
        self.vm._save_frame(self.cfg.real_video_path[0], 8, 12, 0)
        self.vm._fast_seek_paths[self.cfg.real_video_path[1]] = True
        self.vm._save_frame(self.cfg.real_video_path[1], 8, 12, 1)
        for index in range(8, 13):
            a = Path(self.cfg.video_path[0]) / self.vm._filename_converter(index, 0)
            b = Path(self.cfg.video_path[1]) / self.vm._filename_converter(index, 1)
            self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_conservative_output_limit(self):
        self.vm._decoder_bank.disabled.update(self.cfg.real_video_path)
        with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            self.vm._save_frame(self.cfg.real_video_path[0], 2, 5, 0)
        self.assertEqual(launch.call_count, 1)
        cmd = launch.call_args[0][0]
        self.assertEqual(cmd[cmd.index('-vframes') + 1], '4')
        self.assertNotIn('-vsync',cmd)
        self.assertEqual(cmd[cmd.index('-fps_mode')+1],'passthrough')

    def test_blocked_jpeg_publication_does_not_block_state_or_another_video(self):
        if not self.vm._decoder_bank.available:
            self.skipTest('PyAV required')
        second=Path('second.mp4').resolve()
        shutil.copyfile(self.cfg.real_video_path[0],second)
        self.cfg.real_video_path[1]=str(second)
        entered,release,other=threading.Event(),threading.Event(),threading.Event()
        first_dir=os.path.abspath(self.cfg.video_path[0])+os.sep
        second_dir=os.path.abspath(self.cfg.video_path[1])+os.sep
        original=os.replace
        def delayed(src,dst):
            target=os.path.abspath(str(dst))
            if target.startswith(first_dir) and target.endswith('.jpeg') and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('JPEG publication held the shared state lock')
            result=original(src,dst)
            if target.startswith(second_dir) and target.endswith('.jpeg'):
                other.set()
            return result
        try:
            with patch.object(os,'replace',delayed):
                self.vm.update_cache()
                self.assertTrue(entered.wait(3))
                acquired=self.vm._cache_guard.acquire(timeout=.5)
                if acquired:self.vm._cache_guard.release()
                self.assertTrue(acquired,'GUI/shared state waited for disk publication')
                self.assertTrue(other.wait(2),'An unrelated video waited for another directory')
                release.set()
                self.assert_window(14,26)
        finally:
            release.set()

    def test_missing_source_after_readiness_is_revalidated_on_retry(self):
        original=self.vm._frame_renderer
        def verify_sources(*args,**kwargs):
            for group in kwargs['flist']:
                for path in group:
                    with Image.open(path) as opened:
                        opened.load()
            return original(*args,**kwargs)
        self.vm._frame_renderer=verify_sources
        self.vm.update_cache()
        self.assert_window(14,26)
        raw=Path(self.cfg.video_path[0])/self.vm._filename_converter(20,0)
        raw.unlink()
        Path(self.vm._cached_batch_path(20,validate=False)).unlink()
        self.cfg.cache_img[20]=None
        self.vm.update_cache()
        try:
            self.settle()
        except (OSError,ValueError):
            pass  # First compositor detects the missing source descriptor.
        self.vm.update_cache()
        self.assert_window(14,26)
        self.assertTrue(raw.exists())

    def test_moving_window_retires_path_and_geometry_before_disk_cleanup(self):
        self.vm.update_cache()
        self.assert_window(14, 26)
        old = self.vm.published_page(20)
        self.assertEqual(old.state['_rendered_canvas_size'], (80, 48))
        with patch.object(self.vm, '_schedule_video_cleanup'):
            self.cfg.batch_idx = 55
            self.vm.update_cache()
            self.settle()
            self.assertTrue(Path(old.path).is_file())
            self.assertIsNone(self.vm.published_page(20))
            self.assertIsNone(self.vm._cached_batch_path(20, validate=False))
            self.cfg.batch_idx = 20
            self.vm.update_cache()
            self.settle()
        current = self.vm.published_page(20)
        self.assertEqual(current.state['_rendered_canvas_size'], (80, 48))
        self.assertTrue(Path(current.path).is_file())

    def test_missing_page_invalidates_its_render_state(self):
        self.vm.update_cache()
        self.assert_window(14, 26)
        cache = self.cfg.cache_img
        self.assertEqual(cache, list(cache))
        Path(self.vm.published_page(20).path).unlink()
        self.assertIsNone(self.vm._cached_batch_path(20))
        self.assertIsNone(cache[20])
        self.assertNotIn(20, self.vm._batch_render_states)
        self.assertIsNone(self.vm.published_page(20))
        self.assertIsNotNone(self.vm.published_page(21))

    def test_cleanup_of_old_encoding_preserves_current_page(self):
        self.vm.update_cache()
        self.assert_window(14, 26)
        current = self.vm.published_page(20)
        stale = Path(current.path).with_suffix('.png')
        Image.new('RGB', (16, 16)).save(stale)
        self.vm._trim_video_window()
        self.assertFalse(stale.exists())
        self.assertEqual(self.vm.published_page(20), current)
        self.assertTrue(Path(current.path).is_file())

    def test_far_seek_tracks_only_active_pages(self):
        self.cfg.video_num_list = [2_000_000] * 2
        self.cfg.batch_idx = 1_500_000
        with patch.object(self.vm, '_queue_extract_run'), patch.object(self.vm, '_queue_window_stitch'):
            self.vm.update_cache()
            self.settle()
        batch = self.cfg.batch_idx
        self.assertLess(sys.getsizeof(self.cfg.cache_img), 1024**2)
        self.vm._publish_stitched_page(batch, [], self.vm._window_token, None, self.cfg,
                                      None, Image.new('RGB', (16, 16)), {}, 0, time.perf_counter())
        self.assertEqual(set(self.cfg.cache_img._paths), {batch})
        self.assertEqual(set(self.vm._batch_render_states), {batch})
        self.assertEqual(self.vm.published_page(batch).path, self.cfg.cache_img[batch])
        self.assertEqual(self.vm._compute_buffer_depth(), 0)
        self.cfg.batch_idx = batch + 100
        self.cfg.play_direction = -1
        self.assertEqual(self.vm._compute_buffer_depth(), 0)

    def test_stale_buffer_notification_cannot_suppress_new_window_notifications(self):
        callbacks = []
        self.owner.video_buffer_changed = callbacks.append
        self.cfg.is_playing = True
        self.vm.update_cache()
        self.settle()
        first_token = self.vm._window_token
        self.assertEqual(callbacks, [first_token])
        # The event for the previous generation is still queued on the GUI.
        self.vm._invalidate_stitch_cache()
        self.vm.update_cache()
        self.settle()
        self.assertNotEqual(self.vm._window_token, first_token)
        self.assertEqual(callbacks, [first_token, self.vm._window_token])

    def test_known_ready_and_pending_raw_batches_do_not_rescan_disk(self):
        self.vm.update_cache()
        self.assert_window(14,26)
        token=self.vm._window_token
        with patch.object(self.vm,'_list_missing_range',side_effect=AssertionError('Redundant disk scan')):
            self.assertEqual(self.vm._queue_extract_run(0,14,26,token),[])
        pending=Future()
        self.vm._pending_extract[(0,20)]=pending
        self.vm._raw_ready_batches.discard((0,20))
        try:
            with patch.object(self.vm,'_list_missing_range',side_effect=AssertionError('Pending decode was rescanned')):
                self.assertEqual(self.vm._queue_extract_run(0,20,20,token),[pending])
            self.assertNotIn((0,20),self.vm._raw_ready_batches)
        finally:
            self.vm._pending_extract.pop((0,20),None)
            pending.cancel()

    def test_decoder_charges_follow_preparation_thresholds(self):
        for slots, height, frames, jpeg, parallel, expected in (
                (3, 2160, 3, False, True, (1, 0, 1)),
                (3, 2160, 4, False, True, (1, 1, 3)),
                (2, 2160, 1, True, False, (1, 0, 1)),
                (2, 2160, 2, True, False, (1, 1, 2)),
                (2, 720, 1, True, True, (1, 0, 1)),
                (2, 720, 1, True, False, (2, 0, 2)),
                (4, 720, 1, False, True, (2, 0, 3)),
                (3, 360, 3, False, True, (3, 0, 3))):
            with self.subTest(slots=slots, height=height, frames=frames, jpeg=jpeg, parallel=parallel):
                plan = decode_allocation(slots, height * (height * 16 // 9), frames,
                                         jpeg=jpeg, multiple_sources=parallel)
                self.assertEqual(plan, expected)

    def test_prefetch_keeps_cold_ranges_together_without_expanding_the_window(self):
        for direction in (1, -1):
            pages = list(range(15, 15 + direction * 9, direction))
            for count, slots, residency, playing, lengths in (
                    (12, 12, 12, True, [9]),
                    (14, 12, 24, True, [2, 2, 2, 2, 1]),
                    (14, 12, 12, True, [4, 4, 1]),
                    (18, 6, 10, True, [4, 4, 1]),
                    (18, 6, 18, True, [2, 2, 2, 2, 1]),
                    (18, 6, 10, False, [2, 2, 2, 2, 1])):
                with self.subTest(count=count, slots=slots, residency=residency, playing=playing):
                    runs = prefetch_groups(pages, sources=count, slots=slots, residency=residency,
                                           streaming=playing, inner=2, outer=6, bias=2, ready=0, low=2)
                    self.assertEqual([len(run) for run in runs], lengths)
                    self.assertEqual([i for run in runs for i in run], pages)

    def test_conversion_reserve_only_applies_to_concurrent_codec_pressure(self):
        cfg = self.cfg
        cfg.memory_budget = 512 * 1024**2
        cfg.real_video_path = ['a', 'b', 'c', 'd']
        self.vm._video_dimensions = {path: (3840, 2160) for path in cfg.real_video_path}
        area = 3840 * 2160
        with patch.object(self.vm, '_decoder_bank', SimpleNamespace(available=True)):
            self.assertEqual(self.vm._decoder_working_set(), 40 * area)
            cfg.parallel_to_sequential = True
            self.assertEqual(self.vm._decoder_working_set(), 32 * area)
            cfg.parallel_to_sequential = False
            for path in cfg.real_video_path[1:]:
                self.vm._video_dimensions[path] = (640, 360)
            self.assertEqual(self.vm._decoder_working_set(), 32 * area)

    def test_short_parallel_runs_leave_capacity_for_ready_composition(self):
        cfg, vm = self.cfg, self.vm
        cfg.cache_save_format = 1
        cfg.real_video_path = [f'{i}.mp4' for i in range(4)]
        cfg.video_path = [f'cache_frames/v{i}' for i in range(4)]
        cfg.video_num_list = [80] * 4
        cfg.parallel_to_sequential = False
        cfg.count_per_action = 1
        vm._video_dimensions = {path: (4096, 2304) for path in cfg.real_video_path}
        vm._window_token = token = ('admission', 0)
        vm._raw_windows = {i: (0, 6) for i in range(4)}
        vm._extract_threads = 14
        vm._pipeline_workers.configure(14, 2, total_budget=12)
        entered = [threading.Event() for _ in range(4)]
        release = threading.Event()

        def blocked(path, first, last, vid, **kwargs):
            entered[vid].set()
            if not release.wait(5):
                raise TimeoutError('Composition did not start during the short runs')

        with patch.object(vm, '_list_missing_range', return_value=[0, 1, 2]), \
                patch.object(vm, '_save_frame', side_effect=blocked), patch.object(vm, '_publish_raw_ready'):
            try:
                jobs = [vm._queue_extract_run(i, 0, 2, token)[0] for i in range(4)]
                self.assertTrue(all(event.wait(2) for event in entered))
                self.assertEqual([job.pipeline_cpu_cost for job in jobs], [1] * 4)
                self.assertTrue(vm.stitch_executor.submit(lambda: True).result(2))
            finally:
                release.set()
            for job in jobs:
                job.result(2)

    def test_current_and_following_batches_stitch_before_decode_run_finishes(self):
        if not self.vm._decoder_bank.available:
            self.skipTest('PyAV required for incremental readiness')
        from video_decoder import DecoderSession
        token = ('streaming-test', 0)
        self.vm._window_token = token
        self.vm._stitch_window = (0, 10)
        self.vm._raw_windows = {0: (0, 11)}
        self.cfg.batch_idx = 0
        self.cfg.cache_img = [None]*11
        entered, release, stitched = threading.Event(), threading.Event(), threading.Event()
        completed=set()
        original = DecoderSession.frames
        compose = self.vm._run_window_stitch
        def delayed(session, *args, **kwargs):
            for index, image in original(session, *args, **kwargs):
                yield index, image
                if index == 1:
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError('Ready batches were held behind their whole decode run')
        def record(*args, **kwargs):
            result = compose(*args, **kwargs)
            completed.add(args[0])
            if completed=={0,1}:stitched.set()
            return result
        try:
            with patch.object(DecoderSession, 'frames', delayed), patch.object(self.vm, '_run_window_stitch', record):
                run = self.vm._queue_extract_run(0, 0, 5, token)[0]
                self.vm._queue_window_stitch(0, [(0,0)], token)
                self.vm._queue_window_stitch(1, [(0,1)], token)
                self.assertTrue(entered.wait(2))
                self.assertTrue(stitched.wait(2))
                self.assertFalse(run.done())
                release.set()
                run.result(timeout=3)
        finally:
            release.set()

    def test_playing_seek_submits_current_page_before_prefetch_ranges(self):
        self.cfg.is_playing=True
        calls=[]
        with patch.object(self.vm,'_queue_extract_run',side_effect=lambda *args:calls.append(args[:3])), \
                patch.object(self.vm,'_queue_window_stitch'):
            self.vm.update_cache();self.settle()
        self.assertEqual(calls[:2],[(0,20,20),(1,20,20)])
        self.assertTrue(any(last>first for _,first,last in calls[2:]),'Prefetch must retain batched extraction')

    def test_raw_cache_encoding_avoids_pillow_path_canonicalization(self):
        image=Image.new('RGB',(80,48),(20,40,60))
        for fmt in (0,1):
            self.cfg.cache_save_format=fmt
            with patch.object(os.path,'realpath',side_effect=AssertionError('Per-frame canonicalization')):
                self.vm._store_decoded_frame(20,image,0,self.cfg,None,20,20)
            path=Path(self.cfg.video_path[0])/self.vm._filename_converter(20,0)
            with Image.open(path) as cached:
                self.assertEqual(cached.format,'JPEG' if fmt==0 else 'PNG')
                self.assertEqual(cached.size,image.size)

    def test_codec_idle_allowance_excludes_active_work_and_pixel_reservation(self):
        mib=1024**2
        self.cfg.memory_budget=512*mib
        path=self.cfg.real_video_path[0]
        group=SimpleNamespace(memory_snapshot=lambda:(224*mib,frozenset({path})))
        with patch.object(self.vm,'_pipeline_workers',group):
            limit,covered=self.vm._decoder_idle_allowance()
            self.assertEqual(limit,max(0,512*mib-self.vm._pixel_cache.limit-64*mib-224*mib))
            self.assertEqual(covered,{path})
            self.cfg.memory_budget=64*mib
            self.assertEqual(self.vm._decoder_idle_allowance()[0],0)

    def test_warm_memory_planning_counts_existing_work_and_reclaimable_codecs(self):
        mib=1024**2
        self.cfg.memory_budget=512*mib
        self.vm._decoder_bank.configure(64*mib)
        self.vm._decoder_bank.idle_bytes=128*mib
        group=SimpleNamespace(memory_snapshot=lambda:(64*mib,frozenset()))
        with patch.object(self.vm,'_pipeline_workers',group), \
                patch('test_video_cache.available_memory_bytes',return_value=64*mib):
            self.assertEqual(self.vm._planning_memory_budget(),int(256*mib*.9))

    def test_reclaimable_idle_codecs_do_not_also_reserve_fixed_decode_memory(self):
        mib = 1024**2
        self.cfg.memory_budget = 1024*mib
        self.vm._pixel_cache.configure(64*mib)
        self.vm._decoder_bank.configure(200*mib)
        self.vm._decoder_bank.idle_policy = self.vm._decoder_idle_allowance
        with patch('test_video_cache.available_memory_bytes', return_value=2048*mib):
            self.assertEqual(self.vm._planning_memory_budget(), 832*mib)

    def test_native_scale_preview_charges_one_frame_in_pixel_cache(self):
        image = Image.new('RGB', (80, 48))
        size = 80*48*4
        self.vm._pixel_cache.configure(size)
        with patch.object(self.vm, '_preview_resize_target', return_value=image.size):
            self.vm._store_decoded_frame(20, image, 0, self.cfg, None, 20, 20)
        path = os.path.join(self.cfg.video_path[0], self.vm._filename_converter(20, 0))
        self.assertIs(self.vm._pixel_cache.get(path), image)
        self.assertEqual(self.vm._pixel_cache.bytes, size)

    def test_async_shutdown_retires_all_pixel_cache_references(self):
        cache = self.vm._pixel_cache
        cache.configure(1024)
        image = Image.new('RGB', (8, 8))
        self.assertTrue(cache.put('first', image))
        processing = SimpleNamespace(pixel_cache=cache)
        self.owner.image_pipeline = SimpleNamespace(processing=processing)
        self.vm.shutdown(wait=False)
        self.vm._maintenance_executor.shutdown(wait=True)
        self.assertIsNone(processing.pixel_cache)
        self.assertFalse(cache.entries)
        self.assertEqual(cache.bytes, 0)
        cache.configure(1024)
        self.assertFalse(cache.put('late', image))

    def test_large_preview_reduction_preserves_full_resolution_lossless_cache(self):
        self.cfg.cache_save_format=1
        self.vm._pixel_cache.configure(8*1024**2)
        image = Image.new('RGB', (1920, 1080), (20, 40, 60))
        image.paste((215, 76, 5), (256, 129, 351, 137))
        resize=Image.Image.resize
        reductions=[]
        def record(value,*args,**kwargs):
            reductions.append(kwargs.get('reducing_gap'))
            return resize(value,*args,**kwargs)
        with patch.object(self.vm,'_preview_resize_target',return_value=(192,108)), \
                patch.object(Image.Image,'resize',record):
            self.vm._store_decoded_frame(20,image,0,self.cfg,None,20,20)
        self.assertIn(3.0,reductions)
        path=Path(self.cfg.video_path[0])/self.vm._filename_converter(20,0)
        from canvas import LazyVideoImage
        descriptor = LazyVideoImage(path, self.vm._pixel_cache.get, video_preview=True)
        tile = descriptor.render_tile((192, 108), Image.BICUBIC)
        key = ('preview', str(path), (192, 108), int(Image.BICUBIC))
        self.assertIs(tile, self.vm._pixel_cache.get(key))
        self.assertEqual(tile.getpixel((0, 0)), (20, 40, 60))
        resized = descriptor.resize((192, 108), Image.BICUBIC)
        self.assertEqual(resized.mode, 'RGB')
        expected = image.resize((192, 108), Image.BICUBIC, reducing_gap=3.0)
        self.assertEqual(resized.tobytes(), expected.tobytes())
        box = (250, 120, 380, 160)
        actual = descriptor.resize((192, 108), Image.BICUBIC, box=box)
        self.assertEqual(actual.tobytes(), image.resize((192, 108), Image.BICUBIC, box=box).tobytes())
        self.vm._pixel_cache.clear()
        self.assertEqual(descriptor.render_tile((192, 108), Image.BICUBIC).tobytes(), expected.tobytes())
        ordinary = LazyVideoImage(path).resize((192, 108), Image.BICUBIC)
        self.assertEqual(ordinary.tobytes(), image.resize((192, 108), Image.BICUBIC).tobytes())
        self.assertNotEqual(ordinary.tobytes(), expected.tobytes())
        resized.putpixel((0, 0), (0, 0, 0))
        self.assertEqual(tile.getpixel((0, 0)), (20, 40, 60))
        with Image.open(path) as cached:
            self.assertEqual(cached.size,image.size)
            self.assertEqual(cached.tobytes(),image.tobytes())

    def test_probe_retries_incomplete_json_only_once(self):
        from subprocess import CompletedProcess

        incomplete = CompletedProcess([], 0, stdout='{"streams": [', stderr='')
        valid = CompletedProcess([], 0, stdout='{"streams": []}', stderr='')
        for outputs, succeeds in (((incomplete, valid), True), ((incomplete, incomplete), False)):
            run = Mock(side_effect=outputs)
            with self.subTest(succeeds=succeeds), patch.dict(
                self.vm._probe_json.__func__.__globals__, run_video_process=run,
            ):
                if succeeds:
                    self.assertEqual(self.vm._probe_json(['clip.mp4']), {'streams': []})
                else:
                    with self.assertRaisesRegex(RuntimeError, 'ffprobe json parse failed'):
                        self.vm._probe_json(['clip.mp4'])
                self.assertEqual(run.call_count, 2)

    def test_parallel_header_probe_commits_in_order_and_preserves_failed_slots(self):
        self.cfg.video_num_list = []
        self.cfg.video_fps_list = []
        self.cfg.skip_frames = 2
        def probe(path):
            if path == 'broken':
                raise ValueError('bad header')
            return (30., 10) if path == 'a' else (24., 5)
        with patch.object(self.vm, '_get_meta', side_effect=probe) as get_meta, \
                patch.object(self.vm, '_set_video_status') as status:
            self.vm._load_selection_metadata(['a', 'broken', 'b', 'a'])
        self.assertEqual(get_meta.call_count, 3)
        self.assertEqual(self.cfg.video_fps_list, [30., 0., 24., 30.])
        self.assertEqual(self.cfg.video_num_list, [4, 0, 2, 4])
        status.assert_called_once()

    def test_writer_and_decoder_overlap_across_single_frame_pages(self):
        if not self.vm._decoder_bank.available:
            self.skipTest('PyAV required')
        from video_decoder import DecoderSession
        path = self.cfg.real_video_path[0]
        self.cfg.count_per_action = 1
        self.vm._video_dimensions[path] = (1280, 720)
        self.vm._worker_context.native_threads = 5
        advanced = threading.Event()
        frames = DecoderSession.frames
        store = self.vm._store_decoded_frame
        def observe(session, *args, **kwargs):
            for index, image in frames(session, *args, **kwargs):
                if index == 1:
                    advanced.set()
                yield index, image
        def write(index, *args):
            if index == 0 and not advanced.wait(3):
                raise RuntimeError('Decoding stalled behind the first disk write')
            return store(index, *args)
        try:
            with patch.object(DecoderSession, 'frames', observe), \
                    patch.object(self.vm, '_store_decoded_frame', write):
                self.assertTrue(self.vm._decode_incremental(path, 0, 4, 0, self.cfg))
        finally:
            del self.vm._worker_context.native_threads

    def test_failed_native_decode_drops_the_resident_codec_before_fallback(self):
        bank = self.vm._decoder_bank
        if not bank.available:
            self.skipTest('PyAV required')
        path = self.cfg.real_video_path[0]
        bank.idle_policy = lambda: (0, {path})
        with patch.object(self.vm, '_store_decoded_frame', side_effect=OSError('write failed')):
            self.assertFalse(self.vm._decode_incremental(path, 0, 0, 0, self.cfg))
        self.assertIn(path, bank.disabled)
        self.assertGreater(bank.sessions[path].opens, 0)
        self.assertIsNone(bank.sessions[path].container)
        self.assertEqual(bank.idle_bytes, 0)
        self.assertFalse(self.vm._decode_incremental(path, 1, 1, 0, self.cfg))

    def test_disabling_a_leased_decoder_waits_for_the_last_user(self):
        bank = DecoderBank(128 * 1024**2)
        self.addCleanup(bank.close)
        path = self.cfg.real_video_path[0]
        container = Mock()
        with bank.lease(path, 10., False, 80 * 48) as session:
            session.container = container
            bank.disable(path)
            container.close.assert_not_called()
        container.close.assert_called_once_with()
        self.assertIsNone(session.container)
        self.assertEqual(bank.idle_bytes, 0)
        with self.assertRaises(RuntimeError), bank.lease(path, 10., False, 80 * 48):
            self.fail('A disabled decoder was leased again')

    def test_foreground_frame_then_prefetch_keeps_same_native_decoder(self):
        if not self.vm._decoder_bank.available:self.skipTest('PyAV required')
        self.cfg.memory_budget=512*1024**2
        self.vm._configure_video_memory()
        path=self.cfg.real_video_path[0]
        self.vm._video_dimensions[path]=(1280,720)
        self.vm._worker_context.native_threads=5
        try:
            self.assertTrue(self.vm._decode_incremental(path,0,0,0,self.cfg))
            session=self.vm._decoder_bank.sessions[path]
            self.assertEqual(session.threads,2)
            self.assertTrue(self.vm._decode_incremental(path,1,5,0,self.cfg))
            self.assertEqual(session.opens,1)
            self.assertEqual(session.seeks,0)
        finally:del self.vm._worker_context.native_threads

    def test_decoder_uses_growing_allowance_without_reopening_but_respects_lower_limit(self):
        if not self.vm._decoder_bank.available:
            self.skipTest('PyAV required')
        self.cfg.memory_budget = 512 * 1024**2
        self.vm._configure_video_memory()
        path = self.cfg.real_video_path[0]
        self.vm._video_dimensions[path] = (1280, 720)
        try:
            for index, slots in enumerate((5, 8, 12)):
                self.vm._worker_context.native_threads = slots
                self.assertTrue(self.vm._decode_incremental(path, index, index, 0, self.cfg))
            session = self.vm._decoder_bank.sessions[path]
            self.assertEqual((session.opens, session.seeks, session.decoded), (1, 0, 3))
            self.assertEqual(session.threads, 2)
            self.vm._worker_context.native_threads = 1
            self.assertTrue(self.vm._decode_incremental(path, 3, 3, 0, self.cfg))
            self.assertEqual((session.threads, session.opens), (1, 2))
            low_memory = session.bytes_hint
            self.vm._worker_context.native_threads = 8
            self.assertTrue(self.vm._decode_incremental(path, 4, 4, 0, self.cfg))
            self.assertEqual((session.threads, session.opens), (1, 2))
            # Rewind after the quota recovers. Force a cache miss.
            with self.vm._decoder_bank.lease(path, 10., False, 1280 * 720, 4) as decoder:
                frames = list(decoder.frames(0, 0, 1, lambda: False))
                self.assertEqual([index for index, _ in frames], [0])
                self.assertEqual((decoder.threads, decoder.opens), (4, 3))
                self.assertGreater(decoder.bytes_hint, low_memory)
                for _, image in frames:
                    image.close()
        finally:
            del self.vm._worker_context.native_threads

    def test_parallel_refills_keep_decoder_position_as_per_source_budget_changes(self):
        if not self.vm._decoder_bank.available:self.skipTest('PyAV required')
        self.cfg.memory_budget = 512 * 1024**2
        self.vm._configure_video_memory()
        path = self.cfg.real_video_path[0]
        self.vm._video_dimensions[path] = (1280, 720)
        for index, slots in enumerate((2, 3, 1, 2)):
            self.vm._worker_context.native_threads = slots
            self.assertTrue(self.vm._decode_incremental(path, 2*index, 2*index+1, 0, self.cfg))
        session = self.vm._decoder_bank.sessions[path]
        self.assertEqual((session.opens, session.seeks, session.decoded), (1, 0, 8))

    def test_ready_batch_bypasses_batch_waiting_for_extraction(self):
        token = ('dependency-test', 0)
        self.vm._window_token = token
        self.vm._stitch_window = (0, 30)
        dependency = Future()
        self.vm._pending_extract[(0, 21)] = dependency
        ready = threading.Event()
        handled = []
        def compose(batch, *args):
            handled.append(batch)
            if batch == 22:
                ready.set()
        try:
            with patch.object(self.vm, '_run_window_stitch', compose):
                self.vm._queue_window_stitch(21, [(0, 21)], token)
                self.vm._queue_window_stitch(22, [(0, 22)], token)
                self.assertTrue(ready.wait(2))
                self.assertEqual(handled, [22])
                dependency.set_result(None)
                self.vm._pending_extract.pop((0, 21), None)
                self.settle()
                self.assertEqual(handled, [22, 21])
        finally:
            if not dependency.done():
                dependency.set_result(None)
            self.vm._pending_extract.pop((0, 21), None)

    def test_moving_cleanup_rechecks_each_page_and_reaches_the_last_source(self):
        vm = self.vm
        first, last = map(Path, self.cfg.video_path)
        vm._stitch_window = (8, 10)
        vm._raw_windows = {0: (8, 11), 1: (8, 11)}
        self.cfg.cache_img = VideoPageCache({})
        current = Path(vm._get_disk_cache_path(6))
        old = Path(vm._get_disk_cache_path(0))
        old.parent.mkdir(parents=True, exist_ok=True)
        old.touch()
        current.touch()
        returned = last / vm._filename_converter(4, 1)
        expired = last / vm._filename_converter(0, 1)
        reading = first / vm._filename_converter(1, 0)
        for path in (expired, returned, reading):
            path.touch()
        vm._raw_readers = {str(reading): 1}
        glob, iterdir = Path.glob, Path.iterdir

        def slide_during_pages(directory, pattern):
            if directory == vm.disk_cache_dir and pattern == "page_*.*":
                vm._stitch_window = (4, 7)
                self.cfg.cache_img[6] = str(current)
                return iter((current, old))
            return glob(directory, pattern)

        def slide_during_sources(directory):
            if directory == last:
                vm._raw_windows = {0: (9, 12), 1: (4, 7)}
                return iter((returned, expired))
            return iterdir(directory)

        with patch.object(Path, 'glob', slide_during_pages), patch.object(Path, 'iterdir', slide_during_sources):
            vm._trim_video_window()
        self.assertTrue(current.is_file())
        self.assertTrue(returned.is_file())
        self.assertTrue(reading.is_file())
        self.assertFalse(old.exists())
        self.assertFalse(expired.exists())
        vm._raw_readers.clear()
        vm._trim_video_window()
        self.assertFalse(reading.exists())

    def test_cleanup_does_not_restart_a_sweep_after_shutdown(self):
        vm = self.vm
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            if not release.wait(5):
                raise TimeoutError('Test did not release cleanup')

        with patch.object(vm, '_trim_video_window', side_effect=pause) as sweep:
            try:
                vm._schedule_video_cleanup()
                task = vm._cleanup_future
                self.assertTrue(entered.wait(2))
                vm._schedule_video_cleanup()
                vm.shutdown(wait=False)
            finally:
                release.set()
            task.result(timeout=5)
            sweep.assert_called_once()

    def test_cleanup_with_none_token_cannot_delete_new_selection(self):
        entered, release = threading.Event(), threading.Event()
        new_directory = Path('cache_frames/new_selection')
        new_directory.mkdir()
        original = Path.iterdir
        def delayed(directory):
            if directory == self.vm.cache_dir:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('Test did not release cleanup')
            return original(directory)
        try:
            with patch.object(Path, 'iterdir', delayed):
                future = self.vm._maintenance_executor.submit(self.vm._trim_video_window)
                self.assertTrue(entered.wait(2))
                self.cfg.video_path = [str(new_directory)]
                self.vm._window_generation = getattr(self.vm, '_window_generation', 0) + 1
                self.assertIsNone(self.vm._window_token)
                release.set()
                future.result(timeout=5)
            self.assertTrue(new_directory.is_dir())
        finally:
            release.set()


if __name__ == '__main__':
    unittest.main()
