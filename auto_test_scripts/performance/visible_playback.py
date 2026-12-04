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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--folder', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, nargs='+', help='Explicit ordered mixed-input matrix')
    parser.add_argument('--streams', type=int, required=True)
    parser.add_argument('--seconds', type=float, default=15)
    parser.add_argument('--fit-desktop', action='store_true', help='Maximize and require all tiles to fit the viewport')
    parser.add_argument('--isolated-index', action='store_true', help='Start with a private empty persistent seek index')
    parser.add_argument('--diagnose-clock', action='store_true',
                        help='Diagnostic only: request at the source period, retaining the page presentation barrier')
    parser.add_argument('--sample-pixels', action='store_true', help='Record central RGB for independent frame verification')
    parser.add_argument('--output', type=external_output, required=True)
    parser.add_argument('--defer-originals', action='store_true', help='Enable the optional deferred video frame cache')
    parser.add_argument('--hash-pages', action='store_true', help='Hash full painted pages in a separate fidelity run')
    parser.add_argument('--verify-restore', action='store_true',
                        help='Verify that minimizing pauses progression and restoring resumes it')
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / 'src'))
    import av
    import psutil
    import wx
    from mulimgviewer.desktop.ui.main import MulimgViewer
    from mulimgviewer.src.config_values import SessionProfile
    from mulimgviewer.src.video_source import VIDEO_EXTENSIONS

    paths = args.inputs or sorted(p for p in args.folder.rglob('*')
                                  if p.suffix.lower() in VIDEO_EXTENSIONS)[:args.streams]
    if len(paths) != args.streams:
        raise ValueError('Insufficient independent inputs')
    rates = []
    for path in paths:
        with av.open(str(path), metadata_errors='replace') as source:
            rates.append(float(source.streams.video[0].average_rate))
    columns = math.ceil(math.sqrt(len(paths) * 1.5)) if len(paths) > 4 else math.ceil(math.sqrt(len(paths)))
    rows = math.ceil(len(paths) / columns)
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
            pixels = []
            for i in range(len(paths)):
                x = int((i % columns + .5) * drawable.width / columns)
                y = int((i // columns + .5) * drawable.height / rows)
                crop = drawable.crop((x-24, y-24, x+24, y+24))
                signatures.append(hashlib.blake2s(crop.tobytes(), digest_size=8).hexdigest())
                if args.sample_pixels:
                    pixels.append(drawable.getpixel((x,y))[:3])
            if pixels:
                pixel_samples.append([batch, pixels])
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
        os.environ['MULIMGVIEWER_PROFILE_DIR'] = temporary
        if args.isolated_index:
            os.environ['MULIMGVIEWER_INDEX_CACHE'] = str(directory/'indexes')
        started = now()
        app = wx.App(False)
        window = Window(None, session_profile=SessionProfile(directory/'session.json'),
                        cache_root=directory/'cache_frames')
        if args.diagnose_clock:
            window.session.play_interval = lambda: 1 / max(rates)
        window.SetSize((1200, 850))
        window.Show()
        if args.fit_desktop:
            window.Maximize()
        for name, value in dict(row_col=f'{rows},{columns}', row_col_one_img='1,1',
                                row_col_img_unit='1,1', img_resolution='320,180',
                                gap='0,0,0,0,0,0,0,0,0,0', cache_frames='2',
                                cache_multiplier='3', row_col13='0',
                                interval=str(1 / max(rates))).items():
            getattr(window, name).ChangeValue(value)
        for name in ('parallel_sequential', 'parallel_to_sequential', 'show_magnifer',
                     'title_show', 'auto_layout_check'):
            getattr(window, name).SetValue(False)
        window.show_original.SetValue(True)
        if args.defer_originals:
            window.video_defer_original_frames.SetValue(True)
        window.power_mode.SetSelection(2)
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
                bank = vm._decoder_bank
                with bank.lock:
                    decoders = [dict(path=str(d.path), opens=d.opens, seeks=d.seeks,
                                     decoded=d.decoded, threads=d.threads,
                                     resident=d.container is not None)
                                for d in bank.sessions.values()]
                with vm._cache_guard:
                    times['pipeline'] = dict(
                        decoders=decoders, fallback_paths=sorted(bank.disabled),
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
                times['seek_page'] = max(1, window.session.navigation_state()[1] // 2)
                times['seek'] = now()
                window._seek_display_page(times['seek_page'])
            wx.CallLater(200, monitor)

        wx.CallAfter(open_media)
        wx.CallLater(250, monitor)
        app.MainLoop()
        result = dict(paths=[str(p.resolve()) for p in paths], fps=rates, layout=[rows, columns],
                      open_after_window_s=times['open']-started, seconds=args.seconds,
                      end=times.get('end'), seek_ms=times.get('seek_ms'), frames=frames,
                      resources=resources, errors=errors, logical_cpus=psutil.cpu_count(),
                      pipeline=times.get('pipeline'), sampled_rgb=pixel_samples,
                      process_start_to_open_s=times['process_open_s'], playing_at_end=times.get('playing_at_end'))
        viewport = window.scrolledWindow_img.GetClientSize()
        virtual = window.scrolledWindow_img.GetVirtualSize()
        result.update(viewport=list(viewport), virtual_canvas=list(virtual),
                      all_visible=virtual.width<=viewport.width and virtual.height<=viewport.height,
                      isolated_index=args.isolated_index, diagnostic_clock=args.diagnose_clock,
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
            if args.fit_desktop and any(not state[2] for state in playback_states):
                errors.append('The canvas exceeded the viewport during the measurement')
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
