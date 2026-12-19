"""Ensure failed tests, subcases and missing prerequisites cannot produce green reports."""
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from urllib.request import urlopen
from unittest.mock import patch
import xml.etree.ElementTree as ET

HOME=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HOME))
from support.reporting import RecordedResult, write_reports
import run_tests


class ReportingTests(unittest.TestCase):
    def test_shared_playback_settings_cover_partial_grids_and_custom_tile_sizes(self):
        from argparse import Namespace
        with patch.object(sys, 'path', [str(HOME/'performance'), *sys.path]):
            settings = runpy.run_path(str(HOME/'performance/visible_playback.py'))['video_settings']
        args = Namespace(seconds=10, tile_size=(208, 117), defer_originals=True, cache_format='png')
        for count, grid in [(1, (1, 1)), (5, (2, 3)), (24, (4, 6)), (30, (5, 7))]:
            rows, columns, options = settings(args, [30] + [24] * (count-1))
            self.assertEqual((rows, columns), grid)
            self.assertEqual(options['row_col'], f'{rows},{columns}')
            self.assertEqual(options['img_resolution'], '208,117')
            self.assertEqual(options['show_scale'], '1,1')
            self.assertFalse(options['follow_system_scale'])
            self.assertEqual(options['skip_frames'], '0')
            self.assertEqual(options['cache_save_format'], 1)
            self.assertEqual(options['interval'], str(1/30))
            self.assertTrue(options['video_defer_original_frames'])
        args.tile_size = (64, 7)
        with self.assertRaises(ValueError):
            settings(args, [24])

    def test_repaints_cannot_hide_a_stalled_page_or_inflate_playback_rates(self):
        summarize = runpy.run_path(str(HOME/'performance/summarize_visible_playback.py'))['summarize']
        frames = [[i, i/10, [str(i)]] for i in range(6)]
        frames.extend([[5, .6, ['5']], [5, .9, ['5']], [6, 1., ['6']]])
        result = summarize(dict(frames=frames, paths=['a'], fps=[10], end=1.5, all_visible=True, seek_ms=20))
        self.assertAlmostEqual(result['presented_fps'], 2/1.1)
        self.assertEqual(result['repaints'], 2)
        self.assertEqual(result['ordinal_discontinuity'], 0)
        self.assertEqual(result['max_ms'], 500)
        self.assertEqual(result['stalls_250ms'], 2)
        self.assertFalse(result['passes'])

    def test_diagnostic_clock_cannot_qualify_as_normal_playback(self):
        summarize = runpy.run_path(str(HOME/'performance/summarize_visible_playback.py'))['summarize']
        data = dict(frames=[[i, i/10, [str(i)]] for i in range(15)], paths=['a'], fps=[10],
                    end=1.4, all_visible=True, seek_ms=12)
        self.assertTrue(summarize(data)['passes'])
        self.assertFalse(summarize(dict(data, diagnostic_clock=True))['passes'])

    def test_identical_tile_sequences_need_independent_decoders_and_caches_on_both_clients(self):
        summarize = runpy.run_path(str(HOME/'performance/summarize_visible_playback.py'))['summarize']
        paths = ['a.mp4', 'b.mp4']
        decoders = [dict(path=p, opens=1, decoded=15) for p in reversed(paths)]
        pipeline = dict(source_paths=paths, frame_directories=['cache/a', 'cache/b'], decoders=decoders)
        frames = [[i, i/10, [str(i)]*2] for i in range(15)]
        for trace in [dict(frames=frames, end=1.4, all_visible=True, seek_ms=12),
                      dict(frames=[[i, i*100] for i, _, _ in frames], actions=[0, 1400],
                           tiles=[dict(page=i, hashes=hashes, visible=True) for i, _, hashes in frames])]:
            data = dict(trace, paths=paths, fps=[10, 10])
            result = summarize(dict(data, pipeline=pipeline))
            self.assertTrue(result['independent_decode_verified'])
            self.assertTrue(result['passes'])
            for missing in [None, dict(pipeline, fallback_paths=['a.mp4'])]:
                result = summarize(dict(data, pipeline=missing))
                self.assertIsNone(result['independent_decode_verified'])
                self.assertFalse(result['passes'])
            for bad in [dict(source_paths=paths[::-1]), dict(frame_directories=['cache/a']*2),
                        dict(decoders=decoders[:1]), dict(decoders=[decoders[0]]*2),
                        dict(decoders=[decoders[0], dict(decoders[1], decoded=0)])]:
                result = summarize(dict(data, pipeline=dict(pipeline, **bad)))
                self.assertFalse(result['independent_decode_verified'])
                self.assertFalse(result['passes'])

    def test_bitmap_probe_reads_the_submitted_tile_and_rejects_missing_pixels(self):
        from types import SimpleNamespace
        with patch.object(sys, 'path', [str(HOME/'performance'), *sys.path]):
            sample = runpy.run_path(str(HOME/'performance/visible_playback.py'))['bitmap_samples']
        image = SimpleNamespace(IsOk=lambda: True, Width=16, Height=16,
                                GetRed=lambda x, y: x, GetGreen=lambda x, y: y, GetBlue=lambda x, y: 99)
        bitmap = SimpleNamespace(IsOk=lambda: True, ConvertToImage=lambda: image)
        canvas = SimpleNamespace(GetBitmap=lambda: None, tile_size=16, tiles={(16, 32): (bitmap, 1024)})
        self.assertEqual(sample(canvas, [(18, 35)]), [(2, 3, 99)])
        with self.assertRaises(ValueError):
            sample(canvas, [(18, 35), (2, 3)])
        canvas.GetBitmap = lambda: bitmap
        self.assertEqual(sample(canvas, [(4, 5)]), [(4, 5, 99)])
        with self.assertRaises(ValueError):
            sample(canvas, [(16, 1)])

    def test_browser_summary_distinguishes_static_crops_from_page_repeats(self):
        summarize = runpy.run_path(str(HOME/'performance/summarize_visible_playback.py'))['summarize']
        trace = dict(paths=['a', 'b'], fps=[10, 10], frames=[[i+1, i*100] for i in range(11)],
                     actions=[0, 1000], tiles=[dict(page=i, hashes=[i, 1], visible=True) for i in range(11)])
        result = summarize(trace)
        self.assertEqual(result['presented_fps'], 10)
        self.assertEqual(result['unchanged_crops'], [0, 10])
        self.assertEqual(result['repaints'], 0)
        self.assertFalse(result['passes'])
        trace['tiles'].pop()
        self.assertFalse(summarize(trace)['completed'])

    def test_identity_requires_every_visible_tile_and_independent_inputs(self):
        with patch.object(sys, 'path', [str(HOME/'performance'), *sys.path]):
            samples = runpy.run_path(str(HOME/'performance/verify_playback_identity.py'))['playback_samples']
        pixels = [[2, 3, 4], [5, 6, 7]]
        rows = [[i, pixels] for i in range(6)]
        common = dict(paths=['a', 'b'], frames=[[i, i/10] for i in range(6)])
        desktop = dict(common, sampled_rgb=rows, all_visible=True, end=.52, seek_ms=12)
        browser = dict(common, tiles=[dict(page=i, rgb=pixels, visible=True) for i in range(6)], actions=[0, 100])
        self.assertEqual(list(map(tuple, samples(desktop))), samples(browser))
        for bad in (dict(desktop, paths=['a', 'a']), dict(desktop, sampled_rgb=rows[:1]),
                    dict(desktop, end=.45), dict(browser, actions=[0, .05]),
                    dict(desktop, all_visible=False), dict(browser, actions=[0]),
                    dict(browser, tiles=[dict(t, rgb=pixels[:1]) for t in browser['tiles']]),
                    dict(browser, tiles=[dict(t, visible=False) for t in browser['tiles']])):
            with self.assertRaises(ValueError):
                samples(bad)

    def test_package_link_opens_native_archive_with_special_characters(self):
        report_archive = runpy.run_path(str(HOME.parents[1] / 'src/tools/package_desktop.py'))['report_archive']
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / '发布 #1%.tar.xz'
            archive.write_bytes(b'archive')
            output = io.StringIO()
            with patch('sys.stdout', output):
                report_archive(archive)
            _, path, link = output.getvalue().splitlines()
            self.assertEqual(path, 'Path: ' + str(archive.resolve()))
            self.assertTrue(link.startswith('Link: file://'))
            with urlopen(link[len('Link: '):]) as stream:
                self.assertEqual(stream.read(), b'archive')

    def test_console_summary_includes_case_id_and_exception_reason(self):
        module=dict(name='probe',status='failed',cases=[dict(id='probe.test_case',status='error',
            details='Traceback (most recent call last):\nValueError: short-path probe')])
        output=io.StringIO()
        with patch('sys.stdout',output):run_tests.print_module_result(module)
        self.assertIn('probe.test_case',output.getvalue())
        self.assertIn('ValueError: short-path probe',output.getvalue())

    def test_failed_subcase_is_visible_in_json_html_and_junit(self):
        class Probe(unittest.TestCase):
            def runTest(self):
                for mode in ('good','<bad>'):
                    with self.subTest(mode=mode):self.assertEqual(mode,'good')
        result=unittest.TextTestRunner(stream=io.StringIO(),resultclass=RecordedResult).run(Probe())
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(result.records[0]['status'],'failed')
        self.assertEqual([s['status'] for s in result.records[0]['subcases']],['passed','failed'])
        with tempfile.TemporaryDirectory() as directory:
            report=dict(status='FAILED',seconds=1.,revision={'commit':'probe'},modules=[dict(name='probe',status='failed',cases=result.records)])
            write_reports(directory,report)
            root=Path(directory)
            self.assertEqual(json.loads((root/'report.json').read_text(encoding='utf-8'))['status'],'FAILED')
            self.assertIn('&lt;bad&gt;',(root/'report.html').read_text(encoding='utf-8'))
            xml=ET.parse(root/'junit.xml');self.assertEqual(len(xml.findall('.//failure')),1)
            self.assertIn('<bad>',xml.find('.//failure').text)

    def test_setup_error_is_recorded_even_without_start_test(self):
        class Probe(unittest.TestCase):
            @classmethod
            def setUpClass(cls):raise RuntimeError('setup probe')
            def test_never_runs(self):pass
        result=unittest.TextTestRunner(stream=io.StringIO(),resultclass=RecordedResult).run(unittest.defaultTestLoader.loadTestsFromTestCase(Probe))
        self.assertFalse(result.wasSuccessful());self.assertEqual(result.records[0]['status'],'error')
        self.assertIn('setup probe',result.records[0]['details'])

    def test_missing_dependencies_produce_a_failed_report_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'cases').mkdir();(root/'cases/test_probe.py').write_text('',encoding='utf-8')
            with patch.dict(os.environ, {'MULIMGVIEWER_TEST_REPORTS': str(root/'reports')}),\
                 patch.object(run_tests,'HOME',root),patch.object(sys,'argv',['run_tests.py']),\
                 patch.object(run_tests,'preflight',side_effect=RuntimeError('missing codec')),\
                 patch.object(run_tests,'revision',return_value={'commit':'probe'}),patch('sys.stdout',io.StringIO()):
                self.assertEqual(run_tests.main(),1)
            report=json.loads(next((root/'reports').glob('*/report.json')).read_text(encoding='utf-8'))
            self.assertEqual(report['status'],'FAILED');self.assertIn('missing codec',report['modules'][0]['infrastructure_error'])
            xml=ET.parse(next((root/'reports').glob('*/junit.xml')))
            self.assertEqual(xml.getroot().get('errors'),'1')
            self.assertTrue((root/'reports/latest.json').is_file())

    def test_report_root_rejects_paths_in_the_checkout(self):
        with patch.dict(os.environ, {'MULIMGVIEWER_TEST_REPORTS': str(HOME/'reports')}):
            with self.assertRaisesRegex(ValueError, 'outside the repository'):
                run_tests.report_root()

    def test_benchmark_cli_rejects_another_worktree_as_output(self):
        script = HOME / 'performance' / 'verify_playback_identity.py'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / 'worktree'
            worktree.mkdir()
            (worktree / '.git').write_text('gitdir: ../metadata', encoding='utf-8')
            blocked = worktree / 'benchmark'
            invalid = subprocess.run([sys.executable, str(script), '--generate', str(blocked), '--seconds', '1'],
                                     capture_output=True, text=True)
            self.assertEqual(invalid.returncode, 2)
            self.assertIn('outside the repository', invalid.stderr)
            self.assertFalse(blocked.exists())

    def test_empty_selection_is_an_error_not_a_passing_run(self):
        with patch.object(sys,'argv',['run_tests.py','--module','does_not_exist']),patch('sys.stderr',io.StringIO()):
            with self.assertRaises(SystemExit) as raised:run_tests.main()
        self.assertNotEqual(raised.exception.code,0)

    def test_worker_catches_background_errors_and_rejects_empty_case_filters(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'report_probe.py').write_text(
                'import threading,unittest\n'
                'class Probe(unittest.TestCase):\n'
                ' def test_background(self):\n'
                '  def fail():raise RuntimeError("background failure probe")\n'
                '  thread=threading.Thread(target=fail);thread.start();thread.join()\n',encoding='utf-8')
            env=os.environ.copy();env['PYTHONPATH']=str(root)+os.pathsep+env.get('PYTHONPATH','')
            for empty in (False,True):
                result=root/f'result_{empty}.json'
                command=[sys.executable,str(HOME/'support/worker.py'),'report_probe',str(result)]
                if empty:command+=['--case','*no_such_case*']
                process=subprocess.run(command,cwd=root,env=env,capture_output=True,text=True,timeout=15)
                self.assertNotEqual(process.returncode,0)
                report=json.loads(result.read_text(encoding='utf-8'))
                self.assertEqual(report['status'],'failed')
                self.assertIn('No tests matched' if empty else 'background failure probe',report['infrastructure_error'])


if __name__=='__main__':unittest.main()
