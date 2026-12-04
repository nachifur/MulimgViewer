"""Summarize tile changes and cadence between warm-up and seek."""
import argparse
import json
from pathlib import Path


def percentile(values, fraction):
    values = sorted(values)
    pos = (len(values) - 1) * fraction
    i = int(pos)
    return values[i] + (values[min(i + 1, len(values) - 1)] - values[i]) * (pos - i)


def summarize(data):
    end = data['end']
    if not end or len(data['frames']) < 5:
        return {'completed': False, 'errors': data['errors']}
    first = data['frames'][4]
    frames = [f for f in data['frames'][5:] if f[1] <= end]
    elapsed = end - first[1]
    counts = [0] * len(data['paths'])
    gaps, skipped, previous = [], 0, first
    for item in frames:
        gaps.append((item[1] - previous[1]) * 1000)
        skipped += abs(item[0] - previous[0] - 1)
        if item[0] != previous[0]:
            for i, (old, new) in enumerate(zip(previous[2], item[2])):
                counts[i] += new != old
        previous = item
    resources = [r for r in data['resources'] if first[1] <= r[0] <= end]
    rates = [count / elapsed for count in counts]
    fraction = min(actual / source for actual, source in zip(rates, data['fps']))
    tail_ms = (end - previous[1]) * 1000
    stalls = sum(g > 250 for g in gaps) + int(tail_ms > 250)
    p95 = percentile(gaps,.95) if gaps else None
    completed = data.get('seek_ms') is not None and not data['errors']
    cpu = None
    if len(resources) > 1:
        cpu = (resources[-1][2] - resources[0][2]) / (resources[-1][0] - resources[0][0])
        cpu *= 100 / data['logical_cpus']
    return dict(completed=completed, presented_fps=len(frames)/elapsed, per_tile_fps=rates,
                tile_changes_per_s=sum(rates), worst_rate_fraction=fraction,
                duplicates_per_tile=[len(frames)-c for c in counts], ordinal_discontinuity=skipped,
                p95_ms=p95, p50_ms=percentile(gaps,.5) if gaps else None,
                observed_tail_ms=tail_ms, stalls_250ms=stalls, first_s=data['frames'][0][1],
                seek_ms=data['seek_ms'], rss_peak_mib=max((r[1] for r in resources),default=0)/2**20,
                cpu_pct=cpu, passes=bool(completed and gaps and fraction>=.95 and not skipped
                                         and p95<=2000/max(data['fps']) and stalls==0))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', type=Path, nargs='+', help='JSON outputs from visible_playback.py')
    args = parser.parse_args()
    results = {str(path): summarize(json.loads(path.read_text(encoding='utf-8'))) for path in args.reports}
    print(json.dumps(results, indent=2))
