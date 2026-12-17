"""Time image navigation through wx source selection, canvas paint and forced window update."""
import argparse
from collections import deque
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import psutil
from artifact_path import external_output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=external_output)
    parser.add_argument("--parallel", action="store_true")
    parser.add_argument("--interactions", action="store_true", help="Also exercise slider bursts, zoom and viewport panning")
    parser.add_argument("--browse-count", type=int, default=0,
                        help="After warmup, browse this many pages in blocks of 16 separated by jumps")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / "src"))
    import wx
    from mulimgviewer.desktop.ui.main import MulimgViewer
    from mulimgviewer.src.config_values import SessionProfile

    now = time.perf_counter
    process = psutil.Process()
    samples, pages, timings, paints, errors, fingerprints = [], deque(), [], [], [], []
    pending = {}
    interaction = {}
    cache_ready = [None]  # The initial open has no prior page cache.

    class Window(MulimgViewer):
        def check_version(self):
            pass

        def _paint_current_page(self, batch, original, drawable, rgba):
            entered = now()
            super()._paint_current_page(batch, original, drawable, rgba)
            self.img_last.Update()
            if batch + 1 != pending.get("page"):
                return
            timings.append((now() - pending.pop("start")) * 1000)
            paints.append((now() - entered) * 1000)
            command = issued[-1][0]
            if command in ("burst", "zoom", "pan-setup"):
                interaction[command].update(painted_page=batch + 1, dimensions=list(drawable.size),
                                            ms=timings[-1], scale=self.show_scale.GetValue())
            pending.clear()
            fingerprints.append(hashlib.sha256(drawable.tobytes()).hexdigest())
            if len(timings) == 1:
                total = int(self.session.manager.max_action_num)
                jumps = [1 + (total - 1) * k // 31 for k in (31, 5, 17, 1, 26, 12, 23, 3, 21, 8, 30, 15, 4, 28, 11, 19)]
                pages.extend(("next", i) for i in range(2, min(20, total) + 1))
                pages.extend(("jump", page) for page in jumps)
                pages.extend(("warm", page) for page in [2, 1] * 10 if total >= 2)
                for i in range(args.browse_count):
                    block, offset = divmod(i, 16)
                    pages.append(("browse", 1 + ((block + 1)*7919 + offset) % total))
            wx.CallAfter(advance)

    with tempfile.TemporaryDirectory(prefix="image-paint-audit-") as directory:
        os.environ["MULIMGVIEWER_PROFILE_DIR"] = directory
        app = wx.App(False)
        root = Path(directory)
        window = Window(None, session_profile=SessionProfile(root / "session.json"),
                        cache_root=root / "cache_frames")
        window.SetSize((1200, 850))
        window.ShowWithoutActivating()
        window.row_col.ChangeValue("3,4" if args.parallel else "1,1")
        issued = [("open", 1)]

        def advance():
            while pages:
                mode, page = pages.popleft()
                if page == issued[-1][1]:
                    continue
                issued.append((mode, page))
                cache_ready.append(window.session.ready_frame(page - 1) is not None)
                pending.update(start=now(), page=page)
                window._seek_display_page(page)
                return
            if args.interactions:
                if "burst" not in interaction:
                    total = int(window.session.manager.max_action_num)
                    target = max(1, total // 2)
                    sequence = [1 + (i * 17) % total for i in range(48)]
                    sequence = [page for page in sequence if page != target] + [target]
                    record = interaction["burst"] = dict(requests=sequence, submission_ms=[])
                    issued.append(("burst", target))
                    cache_ready.append(None)
                    pending.update(start=now(), page=target)
                    for page in sequence:
                        tick = now()
                        window._seek_display_page(page)
                        record["submission_ms"].append((now()-tick)*1000)
                    return
                page = issued[-1][1]
                width, height = window.show_bmp_in_panel.size
                if "zoom" not in interaction:
                    interaction["zoom"] = dict(before=[width, height], from_scale=window.show_scale.GetValue())
                    issued.append(("zoom", page))
                    cache_ready.append(None)
                    pending.update(start=now(), page=page)
                    window.refresh(wx.CommandEvent(), zoom_direction=1)
                    return
                if list((width, height)) == interaction["zoom"]["before"]:
                    errors.append("Zoom did not change the painted dimensions")
                    app.ExitMainLoop()
                    return
                viewport = window.scrolledWindow_img
                virtual = viewport.GetVirtualSize()
                visible = viewport.GetClientSize()
                if "pan-setup" not in interaction and (virtual.width <= visible.width or virtual.height <= visible.height):
                    scale = float(window.show_scale.GetValue().split(",")[0])
                    scale *= max((visible.width + 128)/width, (visible.height + 128)/height, 1)
                    window.show_scale.ChangeValue(f"{scale},{scale}")
                    interaction["pan-setup"] = dict(requested_scale=scale)
                    issued.append(("pan-setup", page))
                    cache_ready.append(None)
                    pending.update(start=now(), page=page)
                    window.refresh(wx.CommandEvent())
                    return
                moves = []
                origin = tuple(viewport.GetViewStart())
                for _ in range(8):
                    for action in ("right_img", "down_img", "left_img", "up_img"):
                        tick = now()
                        getattr(window, action)(None)
                        viewport.Update()
                        window.img_last.Update()
                        moves.append(dict(action=action, offset=tuple(viewport.GetViewStart()),
                                          ms=(now()-tick)*1000))
                interaction["pan"] = dict(commands=moves, origin=origin, final=tuple(viewport.GetViewStart()),
                                          virtual=list(virtual), viewport=list(visible))
                if len({item["offset"] for item in moves}) < 3 or tuple(viewport.GetViewStart()) != origin:
                    errors.append("Viewport failed to move on both axes and return to its origin")
            app.ExitMainLoop()

        def open_source():
            pending.update(start=now(), page=1)
            ok = window._open_input([str(args.source.resolve())], int(args.parallel), video=False,
                                    asynchronous=True, completed=lambda success, *detail: errors.extend(map(str, detail)) if not success else None)
            if not ok:
                errors.append("Source selection failed")

        def sample():
            samples.append(process.memory_info().rss)
            if errors or (pending and now() - pending["start"] > 90):
                errors.append(f"Pending request: {pending}")
                app.ExitMainLoop()
            else:
                wx.CallLater(20, sample)

        wx.CallAfter(open_source)
        wx.CallLater(20, sample)
        app.MainLoop()
        unique = {}
        cache_files = 0
        logical = 0
        # The renderer can retire an entire working directory between two
        # descent steps. os.walk tolerates a vanished subtree on Windows.
        for folder, _, filenames in os.walk(window.session.root):
            for name in filenames:
                try:
                    stat = (Path(folder)/name).stat()
                    cache_files += 1
                    logical += stat.st_size
                    unique[stat.st_dev, stat.st_ino] = stat.st_size
                except FileNotFoundError:
                    continue
        result = dict(source=str(args.source), root=str(args.root.resolve()), parallel=args.parallel,
                      started_pages=issued, cache_ready=cache_ready, paint_ms=timings, pixel_sha256=fingerprints,
                      wx_paint_ms=paints, canvas=type(window.img_last).__name__,
                      dimensions=list(window.show_bmp_in_panel.size), rss_samples=samples, errors=errors,
                      interactions=interaction, final_page=window.session.presented_batch + 1,
                      cache_snapshot=dict(files=cache_files, logical_bytes=logical, unique_bytes=sum(unique.values())))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
        window.play_timer.Stop()
        window.session.close(wait=True, remove_cache=True)
        window.Destroy()
    return int(bool(errors) or len(timings) != len(issued))


if __name__ == "__main__":
    sys.exit(main())
