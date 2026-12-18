"""Combine completed modules after an interrupted run, only for identical inputs."""
import argparse
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools/auto_test_scripts'))
from run_tests import report_root, revision
from support.reporting import write_reports


def merge(paths):
    current = revision()
    expected = sorted(p.stem for p in (ROOT / 'tools/auto_test_scripts/cases').glob('test_*.py'))
    reports = []
    modules = {}
    origins = {}
    for path in paths:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['status'] not in ('PASSED', 'RUNNING'):
            raise ValueError(f'Cannot merge a failed or skipped run: {path}')
        for key in ('commit', 'source_sha256', 'test_assets_sha256'):
            if data['revision'][key] != current[key]:
                raise ValueError(f'{key} differs from the current checkout: {path}')
        selection = data['selection']
        if selection.get('cases') or selection.get('rerun_failed'):
            raise ValueError(f'Whole modules are required, not selected cases: {path}')
        if reports:
            for key in ('python', 'platform', 'environment', 'tools'):
                if data[key] != reports[0][key]:
                    raise ValueError(f'Test environments differ ({key}): {path}')
        for module in data['modules']:
            name = module['name']
            if name not in expected or name in modules:
                raise ValueError(f'Unknown or duplicate module: {name}')
            if (module['status'] != 'passed' or module.get('infrastructure_error')
                    or not module['cases'] or any(c['status'] != 'passed' for c in module['cases'])):
                raise ValueError(f'Module has incomplete or unsuccessful results: {name}')
            modules[name] = module
            origins[name] = path.parent
        reports.append(data)
    if sorted(modules) != expected:
        raise ValueError(f'Missing modules: {sorted(set(expected) - set(modules))}')
    case_ids = [case['id'] for module in modules.values() for case in module['cases']]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError('Duplicate test cases in the combined report')
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + '-resumed'
    output = report_root() / timestamp
    output.mkdir(parents=True)
    for name, origin in origins.items():
        for suffix in ('.json', '.log'):
            shutil.copy2(origin / (name + suffix), output / (name + suffix))
    result = copy.deepcopy(reports[0])
    result.update(status='PASSED', revision=current, modules=[modules[name] for name in expected],
                  selection=dict(modules=expected, cases=[], rerun_failed=False), not_run_modules=[],
                  seconds=round(sum(r['seconds'] for r in reports), 3),
                  resumed_from=[str(path.resolve()) for path in paths],
                  module_origins={name: str(path.resolve()) for name, path in origins.items()})
    features = json.loads((ROOT / 'tools/auto_test_scripts/coverage.json').read_text(encoding='utf-8'))
    for feature in features.values():
        if not set(feature['modules']).issubset(modules):
            raise ValueError('Feature coverage references an unexecuted module')
        feature['status'] = 'PASSED'
    result['features'] = features
    write_reports(output, result)
    with (output / 'summary.md').open('a', encoding='utf-8') as summary:
        summary.write('\nResumed after interruption. Completed whole-module results were combined only after '
                      'matching the current source/test hashes, Python, packages and video tools.\n\n')
        for path in paths:
            summary.write(f'- Original report: `{path.resolve()}`\n')
    (output.parent / 'latest.json').write_text(json.dumps(dict(directory=timestamp, status='PASSED'), indent=2), encoding='utf-8')
    print(f'PASSED: {len(modules)} modules, {len(case_ids)} cases — {output / "report.html"}')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', nargs='+', type=Path)
    args = parser.parse_args()
    try:
        merge(args.reports)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, str(error) + '\n')
