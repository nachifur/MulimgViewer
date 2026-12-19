"""Bounded per-source preparation and video queue cancellation."""
import sys
import threading
import unittest
from concurrent.futures import wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))
from mulimgviewer.src.pipeline_executor import PipelineWorkers


class DecoderSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.workers = PipelineWorkers(3, 1)
        self.extract, self.stitch = self.workers.stages
        for stage in self.workers.stages:
            self.addCleanup(stage.shutdown)

    def test_free_preparation_slot_bypasses_slow_first_frame(self):
        started, release, advanced = threading.Event(), threading.Event(), threading.Event()

        def first():
            started.set()
            self.assertTrue(release.wait(5))

        def run():
            with self.workers.frame_preparation(2) as submit:
                submit(first)
                submit(lambda: None)
                submit(advanced.set)

        future = self.extract.submit(run, cpu_cost=3)
        try:
            self.assertTrue(started.wait(2))
            self.assertTrue(advanced.wait(2))
            self.assertFalse(future.done())
            self.assertEqual(self.workers.active[0], 3)
        finally:
            release.set()
        future.result(timeout=2)

    def test_preparation_error_drains_children_before_fallback(self):
        failed, release = threading.Event(), threading.Event()

        def fail():
            failed.set()
            raise OSError('injected write failure')

        def run():
            with self.workers.frame_preparation(2) as submit:
                submit(release.wait, 5)
                submit(fail)

        future = self.extract.submit(run, resource_key='camera', cpu_cost=3)
        try:
            self.assertTrue(failed.wait(2))
            self.assertFalse(future.done())
            self.assertIn('camera', self.workers.memory_snapshot()[1])
        finally:
            release.set()
        with self.assertRaisesRegex(OSError, 'injected'):
            future.result(timeout=2)

    def test_refills_reuse_preparation_threads_until_idle_trim(self):
        threads = []

        def remember():
            threads.append(threading.current_thread())

        for _ in range(3):
            with self.workers.frame_preparation(1) as submit:
                submit(remember)
        self.assertEqual(len(set(threads)), 1)
        self.assertTrue(self.workers.trim_idle())
        self.assertFalse(threads[0].is_alive())
        with self.workers.frame_preparation(1) as submit:
            submit(remember)
        self.assertIsNot(threads[-1], threads[0])

    def test_seek_retires_stale_queue_even_when_all_permits_are_busy(self):
        workers = self.workers
        self.assertTrue(workers.reserve_downstream(4, 0))
        order = []
        try:
            workers.set_playback_focus(10, 1, 2)
            stale = [self.extract.submit(self.fail, page_span=(10, 12), window_bound=True),
                     self.stitch.submit(self.fail, page_span=(90, 90), window_bound=True)]
            jobs = [self.extract.submit(order.append, span, resource_key='camera', page_span=span,
                                        window_bound=True)
                    for span in ((39, 40), (46, 48), (42, 43))]
            export = self.extract.submit(lambda: 7, page_span=(12, 12))
            workers.discard_outside_window(40, 46)
            self.assertFalse(wait(stale, timeout=1).not_done)
            self.assertTrue(all(job.cancelled() for job in stale))
            self.assertEqual(workers.activity_snapshot()['decode_queued'], 4)
            self.assertEqual([len(queue) for queue in workers.queues], [4, 0])
            workers.set_playback_focus(42, -1, 2)
        finally:
            workers.reserve_downstream(-4, 0)
        for job in jobs:
            job.result(timeout=2)
        self.assertEqual(order, [(42, 43), (39, 40), (46, 48)])
        self.assertEqual(export.result(timeout=2), 7)

    def test_current_missing_source_precedes_leading_lanes(self):
        workers = self.workers
        self.assertTrue(workers.reserve_downstream(4, 0))
        order = []
        workers.set_playback_focus(30, 1, 2)
        try:
            ahead = [self.extract.submit(order.append, lane, resource_key=lane, page_span=(31, 32))
                     for lane in range(23)]
            last = self.extract.submit(order.append, 23, resource_key=23, page_span=(30, 30))
            workers.reserve_downstream(-1, 0)
            last.result(timeout=2)
            self.assertEqual(order[0], 23)
        finally:
            workers.reserve_downstream(-workers.downstream_active, 0)
        self.assertFalse(wait(ahead, timeout=2).not_done)
        self.assertCountEqual(order, range(24))
