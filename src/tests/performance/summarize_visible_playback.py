"""Summarize forward page advances and sampled tile changes, excluding repaints."""
import argparse
import json
from pathlib import Path


def percentile(values, fraction):
    values = sorted(values)
    pos = (len(values) - 1) * fraction
    i = int(pos)
    return values[i] + (values[min(i + 1, len(values) - 1)] - values[i]) * (pos - i)


def independent_decode_verified(paths, pipeline):
    """None means the report predates per-input evidence or used a fallback codec."""
    expected = [Path(p) for p in paths]
    if len(set(expected)) != len(expected):
        return False
    if not pipeline or 'source_paths' not in pipeline:
        return None
    directories = pipeline.get('frame_directories', [])
    if ([Path(p) for p in pipeline['source_paths']] != expected or len(directories) != len(expected)
            or not all(directories) or len(set(map(Path, directories))) != len(expected)):
        return False
    if pipeline.get('fallback_paths'):
        return None
    decoders = pipeline.get('decoders', [])
    return (len(decoders) == len(expected) and
            {Path(d['path']) for d in decoders if d.get('opens', 0) > 0 and d.get('decoded', 0) > 0}
            == set(expected))


def summarize(data):
    errors = list(data.get('errors', []))
    independent = independent_decode_verified(data['paths'], data.get('pipeline'))
    if independent is False:
        errors.append('Missing independent source, decoder or frame cache for a requested stream')
    invalid = dict(completed=False, passes=False, errors=errors, independent_decode_verified=independent)
    web = 'actions' in data
    trace = data['frames']
    if web:
        tiles = data.get('tiles', [])
        if len(data['actions']) < 2 or len(tiles) != len(trace) or not trace:
            errors.append('Expected a browser video measurement with --tiles')
            return invalid
        start, end = (x / 1000 for x in data['actions'][:2])
        if any('page' not in t or 'hashes' not in t for t in tiles):
            errors.append('Missing browser page or tile signature')
            return invalid
        visible = all(t.get('visible') for t in tiles)
        frames = [(t['page'], row[1] / 1000, t['hashes']) for row, t in zip(trace, tiles)]
        first = (frames[0][0], start, frames[0][2])
        frames = [f for f in frames[1:] if start < f[1] <= end]
        first_s = trace[0][1] / 1000
    else:
        end = data['end']
        if not end or len(trace) < 5:
            errors.append('Did not reach the end of the measurement')
            return invalid
        first = trace[4]
        first_s = trace[0][1]
        frames = [f for f in trace[5:] if f[1] <= end]
        visible = data.get('all_visible', False)
        if data.get('seek_ms') is None:
            errors.append('Missing seek completion')
    elapsed = end - first[1]
    counts = [0] * len(data['paths'])
    rates = data.get('fps', [])
    if (elapsed <= 0 or not rates or len(rates) != len(counts) or min(rates) <= 0
            or any(len(row[2]) != len(counts) for row in [first, *frames])):
        errors.append('Invalid time window, source rates or tile count')
        return invalid
    target = max(rates)
    if not visible:
        errors.append('Not all tiles were visible')
    gaps, skipped, previous = [], 0, first
    repaints = 0
    for item in frames:
        if item[0] <= previous[0]:
            if item[0] < previous[0]:
                errors.append('Out-of-order page in forward playback')
            repaints += 1
            continue
        gaps.append((item[1] - previous[1]) * 1000)
        skipped += item[0] - previous[0] - 1
        for i, (old, new) in enumerate(zip(previous[2], item[2])):
            counts[i] += new != old
        previous = item
    resources = [r for r in data.get('resources', []) if first[1] <= r[0] <= end]
    changes = [count / elapsed for count in counts]
    fraction = min(actual / source for actual, source in zip(changes, rates))
    tail_ms = (end - previous[1]) * 1000
    stalls = {str(ms): sum(g > ms for g in gaps) + int(tail_ms > ms)
              for ms in (100, 250, 500, 1000)}
    p95 = percentile(gaps, .95) if gaps else None
    p99 = percentile(gaps, .99) if gaps else None
    page_rate = len(gaps) / elapsed
    completed = not errors
    cpu = None
    if len(resources) > 1 and resources[-1][0] > resources[0][0]:
        cpu = (resources[-1][2] - resources[0][2]) / (resources[-1][0] - resources[0][0])
        cpu *= 100 / data['logical_cpus']
    diagnostic = bool(data.get('diagnostic_clock'))
    return dict(completed=completed, diagnostic_clock=diagnostic, errors=errors, presented_fps=page_rate, repaints=repaints,
                independent_decode_verified=independent,
                per_tile_change_fps=changes, tile_changes_per_s=sum(changes),
                worst_change_fraction=fraction, unchanged_crops=[len(gaps)-c for c in counts],
                ordinal_discontinuity=skipped, p95_ms=p95, p99_ms=p99,
                p50_ms=percentile(gaps, .5) if gaps else None, max_ms=max(gaps, default=None),
                observed_tail_ms=tail_ms, stalls_over_ms=stalls, stalls_250ms=stalls['250'], first_s=first_s,
                seek_ms=data.get('seek_ms'), rss_peak_mib=max(r[1] for r in resources)/2**20 if resources else None,
                cpu_pct=cpu, passes=bool(completed and (len(counts) == 1 or independent is True)
                                         and not diagnostic and gaps and page_rate >= .95 * target
                                         and fraction >= .95 and not skipped and p95 <= 1500/target
                                         and max(p99, tail_ms) <= 2500/target and not stalls['250']))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', type=Path, nargs='+', help='Desktop or browser --tiles video JSON')
    args = parser.parse_args()
    results = {str(path): summarize(json.loads(path.read_text(encoding='utf-8'))) for path in args.reports}
    print(json.dumps(results, indent=2))
