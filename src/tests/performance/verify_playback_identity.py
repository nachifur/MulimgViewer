"""Generate independent moving signals and check every sampled tile against its decoded source."""
import argparse
import json
from pathlib import Path

import av
import numpy as np
from artifact_path import external_output


def generate(folder, seconds, streams=4):
    if not 1 <= streams <= 32 or seconds < 1:
        raise ValueError('Use 1 to 32 independent colour channels and positive seconds')
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValueError('Generate test videos in an empty folder')
    for lane in range(streams):
        # Well separated channels and frame-to-frame differences expose a
        # swapped, duplicated or frozen feed even on a static background.
        height, width = 180 * (1 + lane % 2), 320 * (1 + lane % 2)
        pixels = np.empty((height,width,3), dtype=np.uint8)
        with av.open(str(folder / f'lane-{lane}.mkv'), 'w') as container:
            stream = container.add_stream('libx264', rate=24)
            stream.width, stream.height = width, height
            stream.pix_fmt = 'yuv420p'
            for index in range(seconds * 24):
                pixels[:] = [(29*index+31*lane)%226+15, 12+lane*7, (67*index+19*lane)%206+25]
                frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)


def playback_samples(data):
    if 'tiles' in data:
        tiles = data['tiles']
        if (len(data['actions']) < 2 or len(tiles) != len(data['frames']) or
                not tiles or not all(t.get('visible') for t in tiles)):
            raise ValueError('Incomplete browser run or tile outside viewport')
        samples = [(t['page'], t['rgb']) for t in tiles]
        start, end = data['actions'][:2]
        first = 0
    else:
        samples = data['sampled_rgb']
        if (not data['end'] or data['seek_ms'] is None or data.get('errors')
                or not data.get('all_visible') or len(samples) < 6 or len(samples) != len(data['frames'])
                or any(page != row[0] for (page, _), row in zip(samples, data['frames']))):
            raise ValueError('Incomplete desktop run or tile outside viewport')
        first = 4
        start, end = data['frames'][first][1], data['end']
    paths = data['paths']
    if not paths or len(set(paths)) != len(paths):
        raise ValueError('Expected independent streams')
    if not any(page > samples[first][0] and start < frame[1] <= end
               for (page, _), frame in zip(samples[first+1:], data['frames'][first+1:])):
        raise ValueError('No forward progress during playback')
    if any(len(row) != len(paths) or any(len(rgb) != 3 for rgb in row) for _, row in samples):
        raise ValueError('Missing tile samples')
    return samples


def verify(result):
    data = json.loads(result.read_text(encoding='utf-8'))
    samples = playback_samples(data)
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
            if page not in expected:
                raise ValueError(f'No reference frame {page} in stream {lane}')
            target = expected[page]
            errors.append(max(abs(a-b) for a,b in zip(tiled[lane], target)))
    print(json.dumps(dict(pages=len(samples), lanes=len(data['paths']), samples=len(errors),
                          max_channel_error=max(errors), over_tolerance=sum(e>3 for e in errors))))
    return int(max(errors)>3)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate', type=external_output)
    parser.add_argument('--seconds', type=int, default=90)
    parser.add_argument('--streams', type=int, default=4, help='Number of signals to generate (1-32)')
    parser.add_argument('--verify', type=Path)
    args = parser.parse_args()
    if args.generate:
        generate(args.generate, args.seconds, args.streams)
    if args.verify:
        raise SystemExit(verify(args.verify))
