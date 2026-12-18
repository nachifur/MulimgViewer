"""Measure real desktop page presentation with an isolated profile and cache."""
import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from artifact_path import external_output


def add_video_options(parser):
    parser.add_argument('--inputs', type=Path, nargs='+', help='Explicit ordered mixed-input matrix')
    parser.add_argument('--tile-size', nargs=2, type=int, default=(320, 180), metavar=('WIDTH', 'HEIGHT'),
                        help='Exact display size per video, in pixels (default 320 180)')
    parser.add_argument('--seconds', type=float, default=15)
    parser.add_argument('--cache-format', choices=('png', 'jpeg', 'auto'), default='png',
                        help='Use the same preview encoding on both clients (default png)')
    parser.add_argument('--defer-originals', action='store_true', help='Enable the optional deferred video frame cache')


def video_inputs(args, count):
    import av
    from mulimgviewer.src.video_source import VIDEO_EXTENSIONS

    files = args.inputs or sorted(p for p in args.folder.resolve().rglob('*')
                                  if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS)[:count]
    paths = [p.resolve(strict=True) for p in files]
    if count <= 0 or len(paths) != count or len(set(paths)) != count:
        raise ValueError('Expected one distinct input file per stream')
    rates = []
    for path in paths:
        with av.open(str(path), metadata_errors='replace') as source:
            rates.append(float(source.streams.video[0].average_rate))
    return paths, rates


def decoder_snapshot(video):
    """Record independent work by source path, even when every tile looks alike."""
    # Diagnostics deliberately observe the actual decoder bank and cache lock.
    bank = video._decoder_bank  # skipcq: PYL-W0212
    with bank.lock:
        decoders = [dict(path=str(d.path), opens=d.opens, seeks=d.seeks,
                         decoded=d.decoded, threads=d.threads, resident=d.container is not None)
                    for d in bank.sessions.values()]
        fallback = sorted(bank.disabled)
    # Never acquire the cache lock while a native decoder lock is held.
    with video._cache_guard:  # skipcq: PYL-W0212
        return dict(decoders=decoders, fallback_paths=fallback,
                    source_paths=list(map(str, video.shared_config.real_video_path)),
                    frame_directories=list(map(str, video.shared_config.video_path)))


def video_settings(args, rates):
    if min(args.tile_size) < 8:
        raise ValueError('Each tile must contain the 8x8 sample')
    if not rates or min(rates) <= 0 or not math.isfinite(args.seconds) or args.seconds <= 0:
        raise ValueError('Expected positive frame rates and duration')
    count = len(rates)
    columns = math.ceil(math.sqrt(count * (1.5 if count > 4 else 1)))
    rows = math.ceil(count / columns)
    settings = dict(row_col=f'{rows},{columns}', row_col_one_img='1,1', row_col_img_unit='1,1',
                    img_resolution=','.join(map(str, args.tile_size)), gap='0,0,0,0,0,0,0,0,0,0',
                    cache_frames='2', cache_multiplier='3', skip_frames='0', interval=str(1 / max(rates)),
                    cache_save_format=('jpeg', 'png', 'auto').index(args.cache_format),
                    parallel_sequential=False, parallel_to_sequential=False, show_magnifer=False,
                    title_show=False, auto_layout_check=False, show_original=True, power_mode=3,
                    show_scale='1,1', follow_system_scale=False,
                    video_defer_original_frames=args.defer_originals)
    return rows, columns, settings


def bitmap_samples(canvas, points):
    """Read submitted wx bitmaps, never reconstruct a missing tile from the input image."""
    full = canvas.GetBitmap()
    images = {}
    samples = []
    for x, y in points:
        bitmap = full
        left = top = 0
        if bitmap is None:
            step = canvas.tile_size
            left, top = x // step * step, y // step * step
            bitmap, _ = canvas.tiles.get((left, top), (None, None))
        if bitmap is None or not bitmap.IsOk():
            raise ValueError('Cannot verify a missing or evicted display bitmap')
        if (left, top) not in images:
            images[left, top] = bitmap.ConvertToImage()
        image = images[left, top]
        if not image.IsOk() or not (0 <= x-left < image.Width and 0 <= y-top < image.Height):
            raise ValueError('Tile center outside the submitted bitmap')
        samples.append(tuple(get(x-left, y-top) for get in (image.GetRed, image.GetGreen, image.GetBlue)))
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--folder', type=Path, required=True)
    add_video_options(parser)
    parser.add_argument('--streams', type=int, required=True)
    parser.add_argument('--window-size', type=int, nargs=2, default=(1200, 850), metavar=('WIDTH', 'HEIGHT'))
    parser.add_argument('--fit-desktop', action='store_true', help='Maximize and require all tiles to fit the viewport')
    parser.add_argument('--isolated-index', action='store_true', help=argparse.SUPPRESS)  # Now always isolated.
    parser.add_argument('--diagnose-clock', action='store_true',
                        help='Diagnostic only: request at the source period, retaining the page presentation barrier')
    parser.add_argument('--sample-pixels', action='store_true', help='Record central RGB for independent frame verification')
    parser.add_argument('--output', type=external_output, required=True)
    parser.add_argument('--hash-pages', action='store_true', help='Hash full painted pages in a separate fidelity run')
    parser.add_argument('--verify-restore', action='store_true',
                        help='Verify that minimizing pauses progression and restoring resumes it')
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / 'src'))
    import psutil
    import wx
    from mulimgviewer.desktop.ui.main import MulimgViewer
    from mulimgviewer.src.config_values import SessionProfile

    paths, rates = video_inputs(args, args.streams)
    rows, columns, settings = video_settings(args, rates)
    process = psutil.Process()
    now = time.perf_counter
    frames, resources, errors, pixel_samples, full_pixels = [], [], [], [], []
    supply_samples = []
    stalled = []
    visibility = []
    restore_check = {}
    times = {}

    class Window(MulimgViewer):
        def check_version(self):
            pass

        def on_playback_visibility_changed(self, event):
            if args.verify_restore and 'open' in times:
                restore_check.setdefault('events', []).append(
                    ['iconize', now() - times['open'], event.IsIconized(), self.IsIconized()])
            super().on_playback_visibility_changed(event)

        def _schedule_playback_tick(self):
            if args.verify_restore and 'restore_at' in restore_check:
                restore_check.setdefault('events', []).append(
                    ['schedule', now() - times['open'], self.IsIconized(), self.session.playback_delay()])
            super()._schedule_playback_tick()

        def on_play_timer(self, event):
            if args.verify_restore and 'restore_at' in restore_check:
                restore_check.setdefault('events', []).append(
                    ['tick', now() - times['open'], self.IsIconized(), self.session.playback_delay()])
            super().on_play_timer(event)

        def _paint_current_page(self, batch, original, drawable, rgba):
            super()._paint_current_page(batch, original, drawable, rgba)
            self.img_last.Update()
            stamp = now() - times['open']
            # Fingerprint each tile independently on a fixed central crop. Static
            # content can conservatively undercount distinct source timestamps.
            signatures = []
            centers = []
            for i in range(len(paths)):
                x = int((i % columns + .5) * drawable.width / columns)
                y = int((i // columns + .5) * drawable.height / rows)
                crop = drawable.crop((x-4, y-4, x+4, y+4))
                signatures.append(hashlib.blake2s(crop.tobytes(), digest_size=8).hexdigest())
                if args.sample_pixels:
                    centers.append((x, y))
            if centers:
                try:
                    pixel_samples.append([batch, bitmap_samples(self.img_last, centers)])
                except (RuntimeError, MemoryError, ValueError) as error:
                    errors.append(str(error))
                    wx.CallAfter(app.ExitMainLoop)
                    return
            if args.hash_pages:
                full_pixels.append([batch, hashlib.sha256(drawable.tobytes()).hexdigest()])
            frames.append([batch, stamp, signatures, list(drawable.size)])
            if len(frames) == 1:
                wx.CallAfter(self.toggle_play, None)
            elif 'seek' in times and batch == times['seek_page'] - 1:
                times['seek_ms'] = (now() - times['seek']) * 1000
                wx.CallAfter(app.ExitMainLoop)

    with tempfile.TemporaryDirectory(prefix='viewer-delivery-') as temporary:
        directory = Path(temporary)
        # An absent manual profile can fall back to a developer's saved file.
        (directory / 'userdef_config.json').write_text('{}', encoding='utf-8')
        os.environ['MULIMGVIEWER_PROFILE_DIR'] = temporary
        os.environ['MULIMGVIEWER_INDEX_CACHE'] = str(directory/'indexes')
        started = now()
        app = wx.App(False)
        window = Window(None, session_profile=SessionProfile(directory/'session.json'),
                        cache_root=directory/'cache_frames')
        if args.diagnose_clock:
            window.session.play_interval = lambda: 1 / max(rates)
        window.SetSize(tuple(args.window_size))
        window.ShowWithoutActivating()
        if args.fit_desktop:
            window.Maximize()
        for name, value in settings.items():
            control = getattr(window, 'row_col13' if name == 'skip_frames' else name)
            if name in ('power_mode', 'cache_save_format'):
                control.SetSelection(value - 1 if name == 'power_mode' else value)
            elif isinstance(value, bool):
                control.SetValue(value)
            else:
                control.ChangeValue(value)
        window._interval_user_edited = True

        def open_media():
            times['open'] = now()
            times['process_open_s'] = time.time() - process.create_time()
            ok = window._open_input(paths, 2, video=True, asynchronous=True,
                                    completed=lambda success, *detail: errors.extend(detail) if not success else None)
            if not ok:
                errors.append('Open failed')

        def record_visibility(elapsed):
            viewport = window.scrolledWindow_img.GetClientSize()
            canvas = window.scrolledWindow_img.GetVirtualSize()
            visible = not window.IsIconized()
            fits = canvas.width <= viewport.width and canvas.height <= viewport.height
            state = [visible, fits, list(viewport), list(canvas)]
            if not visibility or visibility[-1][1:] != state:
                visibility.append([elapsed, *state])

        def visibility_changed(event):
            event.Skip()
            if 'open' in times and 'seek' not in times:
                wx.CallAfter(lambda: record_visibility(now() - times['open']))

        window.Bind(wx.EVT_ICONIZE, visibility_changed)

        def verify_restore(elapsed):
            if 'minimize_at' not in restore_check and len(frames) >= 5:
                restore_check.update(minimize_at=elapsed)
                window.Iconize(True)
            elif 'hidden_at' not in restore_check and window.IsIconized():
                restore_check.update(hidden_at=elapsed, hidden_batch=window.session.requested_page())
            elif 'hidden_at' in restore_check and 'restore_at' not in restore_check and elapsed >= restore_check['hidden_at'] + 2:
                restore_check.update(restore_at=elapsed, hidden_stable=(
                    window.IsIconized() and window.session.playing
                    and window.session.requested_page() == restore_check['hidden_batch']))
                window.Iconize(False)
            elif 'restore_at' in restore_check and not window.IsIconized() and frames[-1][1] > restore_check['restore_at']:
                restore_check.update(resumed_at=frames[-1][1], resumed_batch=frames[-1][0])
                app.ExitMainLoop()
                return True
            if elapsed - restore_check.get('minimize_at', elapsed) > 12:
                restore_check.update(iconized_at_timeout=window.IsIconized(),
                                     timer_running_at_timeout=window.play_timer.IsRunning(),
                                     waiting_at_timeout=window.session.waiting_for_page,
                                     requested_at_timeout=window.session.requested_page())
                app.ExitMainLoop()
                return True
            return False

        def monitor():
            elapsed = now() - times['open']
            if 'seek' not in times:
                record_visibility(elapsed)
            cpu = process.cpu_times()
            record = [elapsed, process.memory_info().rss, cpu.user + cpu.system]
            if hasattr(process, 'io_counters'):
                io = process.io_counters()
                record.extend([io.read_bytes, io.write_bytes])
            resources.append(record)
            video = window.session.video_pipeline
            if video is not None:
                wall_rate = getattr(video._playback_pacer, 'observed_fps', None)
                supply_samples.append([elapsed, video.supply_period(), video._compute_buffer_depth(),
                                       window.session.play_interval(), wall_rate(now()) if wall_rate else None])
                if frames and 'seek' not in times and elapsed - frames[-1][1] > 1.:
                    timer = window.play_timer
                    requested = window.session.requested_page()
                    cached = video.shared_config.cache_img
                    stalled.append(dict(elapsed=elapsed, since_paint=elapsed-frames[-1][1],
                        requested=requested, presented=window.session.presented_batch,
                        playing=window.session.playing, waiting=window.session.waiting_for_page,
                        awaiting=window.session.awaiting_presentation(), ready_ahead=video._compute_buffer_depth(),
                        page_ready=0 <= requested < len(cached) and bool(cached[requested]),
                        iconized=window.IsIconized(), running=timer.IsRunning(),
                        timer_closed=getattr(timer, 'closed', None), timer_clock=now(),
                        timer_deadline=getattr(timer, 'deadline', None), delay=window.session.playback_delay()))
            if errors or elapsed > args.seconds + 75:
                app.ExitMainLoop()
                return
            if args.verify_restore:
                if verify_restore(elapsed):
                    return
            elif len(frames) >= 5 and elapsed >= frames[4][1] + args.seconds and 'seek' not in times:
                times['end'] = elapsed
                times['playing_at_end'] = window.session.playing
                # Snapshot at the end of playback. Pausing and the midpoint
                # seek change codec positions, cache inventory and pacing.
                vm = window.session.video_pipeline
                pipeline = decoder_snapshot(vm)
                with vm._cache_guard:
                    times['pipeline'] = dict(
                        **pipeline,
                        extract_threads=vm._extract_threads, stitch_threads=vm._stitch_threads,
                        pages_produced=vm._produced_pages, raw_batches_ready=len(vm._raw_ready_batches),
                        stitch_window=list(vm._stitch_window), pending_stitches=len(vm._window_stitches),
                        pending_extract_runs=len(set(vm._pending_extract.values())),
                        interval=vm.shared_config.interval, recommended=vm.shared_config.interval_recommend,
                        supply_period=vm.supply_period())
                    timer = window.play_timer
                    times['pipeline'].update(
                        requested=vm.shared_config.batch_idx,
                        presented=window.session.presented_batch,
                        waiting=window.session.waiting_for_page,
                        awaiting_presentation=window.session.awaiting_presentation(),
                        ready_ahead=vm._compute_buffer_depth(),
                        timer_running=timer.IsRunning(),
                        iconized=window.IsIconized(),
                        timer_clock=now(),
                        timer_native=getattr(timer, 'native', None) is not None,
                        timer_worker_alive=(timer.worker.is_alive() if getattr(timer, 'worker', None) else None),
                        timer_deadline=getattr(timer, 'deadline', None),
                        delay=window.session.playback_delay())
                    deferred = getattr(vm, '_deferred', None)
                    if deferred is not None:
                        with deferred.lock:
                            times['pipeline']['deferred_count'] = len(deferred.frames)
                            times['pipeline']['deferred_bytes'] = deferred.bytes
                            times['pipeline']['deferred_limit'] = deferred.limit
                if window.session.playing:
                    window.toggle_play(None)
                total = window.session.navigation_state()[1]
                # A no-op seek need not paint again. Always time a real page change.
                if total < 2:
                    errors.append('A seek requires at least two pages')
                    app.ExitMainLoop()
                    return
                target = max(1, total // 2)
                times['seek_page'] = target if target != frames[-1][0] + 1 else total
                times['seek'] = now()
                window._seek_display_page(times['seek_page'])
            wx.CallLater(200, monitor)

        wx.CallAfter(open_media)
        wx.CallLater(250, monitor)
        app.MainLoop()
        result = dict(paths=[str(p) for p in paths], fps=rates, layout=[rows, columns], settings=settings,
                      open_after_window_s=times['open']-started, seconds=args.seconds,
                      end=times.get('end'), seek_ms=times.get('seek_ms'), frames=frames,
                      resources=resources, errors=errors, logical_cpus=psutil.cpu_count(),
                      pipeline=times.get('pipeline'), sampled_rgb=pixel_samples,
                      process_start_to_open_s=times['process_open_s'], playing_at_end=times.get('playing_at_end'))
        viewport = window.scrolledWindow_img.GetClientSize()
        virtual = window.scrolledWindow_img.GetVirtualSize()
        result.update(viewport=list(viewport), virtual_canvas=list(virtual),
                      window_size=list(window.GetSize()), device_scale=window.GetDPIScaleFactor(),
                      all_visible=virtual.width<=viewport.width and virtual.height<=viewport.height,
                      isolated_index=True, diagnostic_clock=args.diagnose_clock,
                      deferred_originals=args.defer_originals, full_pixels=full_pixels,
                      supply_samples=supply_samples, stalled=stalled, visibility=visibility,
                      restore_check=restore_check)
        if args.verify_restore and not (restore_check.get('hidden_stable') and 'resumed_at' in restore_check):
            errors.append('Playback did not pause and resume across minimize/restore')
        if len(frames) >= 5 and times.get('end') is not None:
            warm, end = frames[4][1], times['end']
            before_warm = [state for state in visibility if state[0] <= warm]
            playback_states = before_warm[-1:] + [state for state in visibility if warm < state[0] <= end]
            if any(not state[1] for state in playback_states):
                errors.append('Window was minimized during the measurement')
            if any(not state[2] for state in playback_states):
                result['all_visible'] = False
        if args.fit_desktop and not result['all_visible']:
            errors.append('A tile extends outside the desktop viewport')
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result), encoding='utf-8')
        window.play_timer.Stop()
        window.session.close(wait=True, remove_cache=True)
        window.Destroy()
    completed = 'resumed_at' in restore_check if args.verify_restore else result['seek_ms'] is not None
    return 0 if completed and not errors else 1


if __name__ == '__main__':
    sys.exit(main())
