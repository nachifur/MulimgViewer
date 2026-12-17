"""Measure real image source selection and page publication with a private session cache."""
import argparse
import cProfile
from contextlib import nullcontext
import hashlib
import json
import math
import pstats
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from artifact_path import external_output
from unittest.mock import patch

import psutil
from PIL import Image

def percentile(samples, fraction):
    return sorted(samples)[math.ceil(len(samples) * fraction) - 1]


def run(source, parallel, profile, grid=None, import_only=False):
    from mulimgviewer.src.image_pipeline import MosaicPlan
    from mulimgviewer.src.viewer_session import ViewerSession

    process = psutil.Process()
    stop = threading.Event()
    rss = []

    def sample():
        while not stop.is_set():
            rss.append(process.memory_info().rss)
            stop.wait(.02)

    sampler = threading.Thread(target=sample)
    sampler.start()
    session = ViewerSession(asynchronous=True)
    options = dict(choice_input_mode=int(parallel), video_mode=False,
                   row_col=grid or ("3,4" if parallel else "1,1"))
    data = dict(source=str(source), options=options, rss_start=process.memory_info().rss)

    def finish(page):
        deadline = time.monotonic() + 60
        while session.presented_batch != page - 1 or session.waiting_for_page:
            session.image_notice.clear()
            session.collect_frame()
            if session.presented_batch == page - 1 and not session.waiting_for_page:
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"Page {page} did not publish")
            session.image_notice.wait(.1)

    try:
        mosaic_profiles = []
        build = MosaicPlan._build

        def measure_build(*args, **kwargs):
            with cProfile.Profile() as worker:
                try:
                    return build(*args, **kwargs)
                finally:
                    mosaic_profiles.append(worker)

        with (patch.object(MosaicPlan, "_build", measure_build) if profile else nullcontext(),
              cProfile.Profile() if profile else nullcontext() as profiler):
            start = time.perf_counter()
            session.load([str(source)], options)
            data["load_submit_ms"] = (time.perf_counter() - start) * 1000
            finish(1)
            data["first_page_ms"] = (time.perf_counter() - start) * 1000
        if profile:
            pstats.Stats(profiler).sort_stats("cumulative").print_stats(30)
            if mosaic_profiles:
                print("First page mosaic render worker")
                pstats.Stats(mosaic_profiles[0]).sort_stats("cumulative").print_stats(40)
        manager = session.manager
        pages = int(manager.max_action_num)
        data.update(pages=pages, sources=len(manager.path_list), images_per_source=int(manager.img_num),
                    rss_after_load=process.memory_info().rss)
        with Image.open(session.frame) as image:
            data["first_dimensions"] = image.size
            data["first_pixel_sha256"] = hashlib.sha256(image.convert("RGBA").tobytes()).hexdigest()
        workloads = () if import_only else (
                ("next", list(range(2, min(32, pages) + 1))),
                ("jumps", [max(1, min(pages, 1 + int((pages - 1) * k / 31))) for k in
                           (31, 5, 17, 1, 26, 12, 23, 3, 21, 8, 30, 15, 4, 28, 11, 19)]),
                ("warm", [2, 1] * 10 if pages > 1 else [1]))
        for name, targets in workloads:
            elapsed = []
            ready = []
            for page in targets:
                ready.append(session.ready_frame(page - 1) is not None)
                start = time.perf_counter()
                session.seek(page)
                finish(page)
                elapsed.append((time.perf_counter() - start) * 1000)
            data[name] = dict(pages=targets, ms=elapsed, cache_ready=ready,
                              p95_ms=percentile(elapsed, .95) if elapsed else None)
        if not import_only:
            submissions = []
            for page in range(1, min(pages, 64) + 1):
                start = time.perf_counter()
                session.seek(page)
                submissions.append((time.perf_counter() - start) * 1000)
            finish(page)
            data["burst"] = dict(ms=submissions, submit_p95_ms=percentile(submissions, .95),
                                 final_page=page, last_visible_ms=(time.perf_counter() - start) * 1000)
        data["rss_end"] = process.memory_info().rss
    finally:
        session.close()
        stop.set()
        sampler.join()
    data["sampled_peak_rss"] = max(rss)
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=external_output)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--parallel", action="store_true")
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--grid", help="Page rows,columns (default 1,1 sequential or 3,4 parallel)")
    parser.add_argument("--import-only", action="store_true")
    parser.add_argument("--runs", type=int, default=2)
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / "src"))
    result = dict(started=datetime.now(timezone.utc).isoformat(), root=str(args.root.resolve()),
                  cache_protocol="First process pass and repeat sessions with fresh product caches; OS cache uncontrolled.",
                  runs=[])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(args.runs):
        result["runs"].append(run(args.source.resolve(), args.parallel, args.profile, args.grid, args.import_only))
        args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
        print(args.output, result["runs"][-1]["first_page_ms"], flush=True)
