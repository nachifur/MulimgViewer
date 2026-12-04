"""Measure fixed-size thumbnail cells delivered by the shared image mosaic pipeline."""
import argparse
import json
from pathlib import Path
import sys
import time

import psutil
from PIL import Image
from artifact_path import external_output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, required=True)
    p.add_argument('--source', type=Path, required=True)
    p.add_argument('--output', type=external_output, required=True)
    p.add_argument('--pages', type=int, default=24)
    args = p.parse_args()
    sys.path.insert(0, str(args.root.resolve()/'src'))
    from mulimgviewer.src.viewer_session import ViewerSession
    session = ViewerSession()
    process = psutil.Process()
    samples = []
    try:
        start = time.perf_counter()
        session.load([str(args.source.resolve())], dict(video_mode=False, choice_input_mode=0,
                     row_col='10,10', row_col_img_unit='1,1', img_resolution='64,64',
                     gap='0,0,0,0,0,0,0,0,0,0', title_show=False, show_magnifer=False))
        for page in range(args.pages):
            miss = session.ready_frame(page) is None
            before = time.perf_counter()
            if page:
                session.seek(page+1)
            if session.presented_batch != page or not session.frame:
                raise RuntimeError(f'Expected published page {page+1}')
            count = len(set(session.manager.flist))
            if count != 100:
                raise AssertionError(f'Expected 100 distinct inputs, found {count}')
            with Image.open(session.frame) as image:
                image.load()
                size = image.size
            samples.append(dict(page=page+1, cells=count, size=size, seconds=time.perf_counter()-before,
                                since_open=time.perf_counter()-start, cache_miss_at_request=miss,
                                rss_mib=process.memory_info().rss/2**20))
        elapsed = samples[-1]['since_open']
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(dict(samples=samples, seconds=elapsed,
                               cells_per_second=sum(r['cells'] for r in samples)/elapsed),indent=2))
    finally:
        session.close()


if __name__ == '__main__':
    main()
