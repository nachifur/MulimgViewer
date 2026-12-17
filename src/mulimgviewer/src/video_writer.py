"""Bounded handoff from video producers to independent cache writers."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from threading import Condition, RLock


class FileLocks:
    """Serialize each file's commit and removal, without blocking unrelated frames.

    Directory operations take every stripe in order. Never upgrade a single
    entry lock to a directory lock, or wait for I/O under the cache state lock.
    """

    def __init__(self):
        self._stripes = tuple(RLock() for _ in range(8))

    def entry(self, ordinal):
        return self._stripes[ordinal % len(self._stripes)]

    def acquire(self, blocking=True):
        acquired = 0
        try:
            for lock in self._stripes:
                if not lock.acquire(blocking=blocking):
                    return False
                acquired += 1
            return True
        finally:
            if acquired < len(self._stripes):
                for lock in reversed(self._stripes[:acquired]):
                    lock.release()

    def release(self):
        for lock in reversed(self._stripes):
            lock.release()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


class CacheWriter:
    """Charge queued and running work until its last write has finished.

    Admission is non-blocking. On saturation the producer retains its normal
    CPU and memory reservation and writes inline, applying backpressure
    without waiting on a second pool or dropping a required cache file.
    """

    def __init__(self, name, workers, capacity):
        self.name = name
        self.default_workers = self.workers = workers
        self.pool = ThreadPoolExecutor(workers, thread_name_prefix=name)
        self.capacity = capacity
        self.condition = Condition()
        self.limit = self.bytes = self.pending = 0
        self.peak_bytes = self.peak_pending = 0
        self.completed = self.cancelled = self.failed = self.inline = 0
        self.closed = False

    def configure(self, limit):
        with self.condition:
            self.limit = max(0, int(limit))

    def resize_if_idle(self, workers):
        """Never move queued writes or wait for a running encoder on the UI thread."""
        with self.condition:
            if not self.closed and not self.pending and workers != self.workers:
                previous = self.pool
                self.pool = ThreadPoolExecutor(workers, thread_name_prefix=self.name)
                self.workers = workers
                previous.shutdown(wait=False)
            return self.workers

    def submit(self, weight, write):
        with self.condition:
            if self.closed:
                raise CancelledError()
            if self.pending >= self.capacity or self.bytes + weight > self.limit:
                self.inline += 1
                return None
            future = self.pool.submit(write)
            self.pending += 1
            self.bytes += weight
            self.peak_bytes = max(self.peak_bytes, self.bytes)
            self.peak_pending = max(self.peak_pending, self.pending)

        def finish(done):
            with self.condition:
                self.pending -= 1
                self.bytes -= weight
                if done.cancelled() or isinstance(done.exception(), CancelledError):
                    self.cancelled += 1
                elif done.exception() is not None:
                    self.failed += 1
                else:
                    self.completed += 1
                self.condition.notify_all()

        future.add_done_callback(finish)
        return future

    def drain(self, timeout=None):
        with self.condition:
            return self.condition.wait_for(lambda: not self.pending, timeout)

    def shutdown(self, wait=True, cancel_futures=False):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.pool.shutdown(wait=wait, cancel_futures=cancel_futures)

    def retry(self, write, current):
        """Retry transient sharing/directory errors, never a retired version."""
        for delay in (0, .04, .16):
            if delay:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed, delay)
            if self.closed or not current():
                raise CancelledError()
            try:
                return write()
            except OSError:
                if delay == .16:
                    raise
