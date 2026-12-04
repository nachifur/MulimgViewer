"""Generate independent moving signals and check every sampled tile against its decoded source."""
import argparse
import json
from pathlib import Path

import av
import numpy as np
from artifact_path import external_output


def generate(folder, seconds):
    folder.mkdir(parents=True, exist_ok=True)
    for lane in range(4):
        # Well separated channels and frame-to-frame differences expose a
        # swapped, duplicated or frozen feed even on a static background.
        height, width = 180 * (1 + lane % 2), 320 * (1 + lane % 2)
        pixels = np.empty((height,width,3), dtype=np.uint8)
        with av.open(str(folder / f'lane-{lane}.mkv'), 'w') as container:
            stream = container.add_stream('libx264', rate=24)
            stream.width, stream.height = width, height
            stream.pix_fmt = 'yuv420p'
            for index in range(seconds * 24):
                pixels[:] = [(29*index+31*lane)%226+15, 40+lane*50, (67*index+19*lane)%206+25]
                frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)


def verify(result):
    data = json.loads(result.read_text())
    samples = data['sampled_rgb']
    if not samples or len(samples) != len(data['frames']) or not data['end'] or data['seek_ms'] is None:
        raise ValueError('Incomplete run')
    requested = {page for page, _ in samples}
    errors = []
    for lane, path in enumerate(data['paths']):
        expected = {}
        with av.open(path) as container:
            for page, frame in enumerate(container.decode(video=0)):
                if page in requested:
                    expected[page] = frame.to_image().getpixel((frame.width//2, frame.height//2))
                if len(expected) == len(requested):
                    break
        for page, tiled in samples:
            target = expected[page]
            errors.append(max(abs(a-b) for a,b in zip(tiled[lane], target)))
    print(json.dumps(dict(pages=len(samples), lanes=len(data['paths']), samples=len(errors),
                          max_channel_error=max(errors), over_tolerance=sum(e>3 for e in errors))))
    return int(max(errors)>3)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate', type=external_output)
    parser.add_argument('--seconds', type=int, default=90)
    parser.add_argument('--verify', type=Path)
    args = parser.parse_args()
    if args.generate:
        generate(args.generate, args.seconds)
    if args.verify:
        raise SystemExit(verify(args.verify))
