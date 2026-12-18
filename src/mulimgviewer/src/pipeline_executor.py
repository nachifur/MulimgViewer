"""Compute workers, stage admission, and nonblocking dependency scheduling."""
import os
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager


# Video stage workers
class PipelineWorkers:
    def __init__(self, extract, stitch):
        self.lock = threading.RLock()
        # Coordinators wait for child futures without consuming CPU permits.
        # Keep a lane beyond the admitted budget, including on 2-core runners.
        self._pool_workers = max(2, (os.cpu_count() or 2) + 1, extract + stitch + 1)
        self.pool = ThreadPoolExecutor(max_workers=self._pool_workers, thread_name_prefix='video-work')
        self._prepare_pool = self._new_prepare_pool()
        self.limits = [extract, stitch]
        self.total_budget = extract + stitch
        self.active = [0, 0]
        self.stage_bytes = [0, 0]
        self.downstream_active = self.downstream_bytes = 0
        self.coordinators=0
        self._downstream_waiters={}
        self._decode_clock = self._decode_started = time.perf_counter()
        self._decode_samples = deque(maxlen=2048)
        self._decode_completed = deque(maxlen=2048)
        self._decode_peaks = deque(maxlen=2048)
        self.keys = set()
        self.memory_budget, self.active_bytes = None, 0
        self.costs = [1, 1]
        self.queues = [deque(), deque()]
        self.playback_focus = None
        self.closed = [False, False]
        self.handles = [set(), set()]
        self.stages = (StageExecutor(self, 0), StageExecutor(self, 1))

    def _new_prepare_pool(self):
        # The parent already holds CPU and memory permits for these children.
        # A separate executor lets it drain them even if every decoder is busy.
        return ThreadPoolExecutor(max_workers=self._pool_workers - 1, thread_name_prefix='frame-prepare')

    @contextmanager
    def frame_preparation(self, slots):
        """Reuse workers across refills, bounding outstanding frames per lease."""
        if slots < 1:
            raise ValueError('Frame preparation needs at least one reserved slot')
        pending = set()
        pool = self._prepare_pool

        def submit(function, *args):
            if len(pending) >= slots:
                # A slow earlier frame must not block an available slot.
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                pending.difference_update(done)
                for future in done:
                    future.result()
            pending.add(pool.submit(function, *args))

        try:
            yield submit
        finally:
            # Do not release permits or start a fallback decode while a child
            # still owns frame data, even if the decoder itself failed.
            wait(pending)
        for future in pending:
            future.result()

    def discard_outside_window(self, lo, hi):
        """Detach stale queued work without interrupting active decoder leases."""
        retired = []
        with self.lock:
            for stage, queue in enumerate(self.queues):
                for _ in range(len(queue)):
                    job = queue.popleft()
                    future, span = job[0], job[7]
                    # Export and original-frame materialization use the same
                    # page priorities but have their own cancellation policy.
                    if future.cancelled() or (future.pipeline_window_bound and span is not None
                                              and (span[1] < lo or span[0] > hi)):
                        retired.append(future)
                        self.handles[stage].discard(future)
                    else:
                        queue.append(job)
        # Callbacks can schedule dependencies. Never run them under our lock.
        for future in retired:
            future.cancel()
            future.set_running_or_notify_cancel()

    def configure(self, extract, stitch, memory_budget=None, costs=(1, 1), total_budget=None):
        limits = [max(1, int(extract)), max(1, int(stitch))]
        budget = sum(limits) if total_budget is None else max(2, int(total_budget))
        costs = [max(1, int(cost)) for cost in costs]
        with self.lock:
            if (self.limits, self.total_budget, self.memory_budget, self.costs) == (limits, budget, memory_budget, costs):
                return
            self.limits = limits
            self.total_budget = budget
            self.memory_budget = memory_budget
            self.costs = costs
            self._dispatch()

    def reset_activity(self):
        with self.lock:
            self._decode_clock=self._decode_started=time.perf_counter()
            self._decode_samples.clear();self._decode_completed.clear();self._decode_peaks.clear()

    def _record_decode_activity(self, now=None):
        # Caller holds the executor lock. Integrate every state transition so
        # short bursts are retained even between GUI/monitor refreshes.
        now=time.perf_counter() if now is None else now
        if now>self._decode_clock:
            self._decode_samples.append((self._decode_clock,now,self.active[0]))
        self._decode_clock=now
        while self._decode_samples and self._decode_samples[0][1]<=now-10.:
            self._decode_samples.popleft()
        while self._decode_peaks and self._decode_peaks[0][0]<=now-10.:
            self._decode_peaks.popleft()
        while self._decode_completed and self._decode_completed[0]<=now-10.:
            self._decode_completed.popleft()

    def activity_snapshot(self, now=None):
        with self.lock:
            now=time.perf_counter() if now is None else now
            self._record_decode_activity(now)
            cutoff=max(self._decode_started,now-10.)
            samples=self._decode_samples
            elapsed=now-max(cutoff,samples[0][0] if samples else cutoff)
            work=sum((end-max(start,cutoff))*slots for start,end,slots in samples)
            return dict(decode_now=self.active[0],
                decode_average=work/elapsed if elapsed>0 else 0.,
                decode_peak=max([self.active[0]]+[slots for _,_,slots in samples]+[slots for _,slots in self._decode_peaks]),
                decode_completed=len(self._decode_completed),
                decode_queued=sum(not job[0].cancelled() for job in self.queues[0]),
                admitted=self.total_budget)

    def _cpu_used(self):
        return sum(self.active) + self.downstream_active

    def _memory_used(self):
        return sum(self.stage_bytes) + self.downstream_bytes

    def memory_snapshot(self):
        """Atomically expose charged RAM and decoder paths covered by it."""
        with self.lock:
            return self._memory_used(), frozenset(key for stage,key in self.keys if stage==0)

    def downstream_capacity(self):
        """All idle decode lanes can serve bounded downstream computation."""
        with self.lock:
            lanes=max(0,self.total_budget-sum(self.active))
            memory=None if self.memory_budget is None else max(0,self.memory_budget-sum(self.stage_bytes))
            return lanes,memory

    def adjust_downstream_waiting(self,key,size=0,wake=None):
        with self.lock:
            if wake is None:
                self._downstream_waiters.pop(key,None)
                self._dispatch()
            else:self._downstream_waiters[key]=(size,wake)

    def reserve_downstream(self, count, size):
        """Atomically arbitrate child permits against newly admitted decoders.

        Metadata coordinators have a separate bounded count and no CPU/pixel
        charge. Sum real ordinary-task and child usage exactly once.
        """
        with self.lock:
            active=self.downstream_active+count
            memory=self.downstream_bytes+size
            if count>0 and (sum(self.active)+active>self.total_budget or
                    (self.memory_budget is not None and
                     sum(self.stage_bytes)+memory>self.memory_budget)):
                return False
            self.downstream_active=active;self.downstream_bytes=memory
            if count<0:self._dispatch()
            return True

    def set_playback_focus(self, page, direction, inner, raw_horizon=None):
        focus = (page, direction, inner, inner if raw_horizon is None else raw_horizon)
        with self.lock:
            if self.playback_focus != focus:
                self.playback_focus = focus
                for stage, queue in enumerate(self.queues):
                    if len(queue) > 1:
                        ordered = sorted(queue, key=lambda job: self._job_rank(stage, job))
                        queue.clear()
                        queue.extend(ordered)

    def _job_rank(self, stage, job):
        span = job[7]
        if span is None or self.playback_focus is None:
            return (0, 0)
        page, direction, stitch_horizon, raw_horizon = self.playback_focus
        inner = raw_horizon if stage == 0 else stitch_horizon
        first, last = span
        offset = first - page if first > page else min(0, last - page)
        if not offset:
            return (0, 0)
        if direction * offset < 0:
            return (3, abs(offset))
        return (1 if abs(offset) <= inner else 2, abs(offset))

    def submit(self, stage, fn, args, kwargs, resource_key=None, cpu_cost=1, coordinator=False, page_span=None,
               window_bound=False):
        future = Future()
        future.pipeline_window_bound = window_bound
        with self.lock:
            if self.closed[stage]:
                raise RuntimeError('Cannot schedule work after shutdown')
            self.handles[stage].add(future)
            job = (future, fn, args, kwargs, resource_key, max(1,int(cpu_cost)), coordinator, page_span)
            queue = self.queues[stage]
            rank = self._job_rank(stage, job)
            # Most prefetch arrives in order. Only newly urgent work needs
            # insertion ahead of existing jobs. Preserve ties within a stage.
            if not queue or self._job_rank(stage, queue[-1]) <= rank:
                queue.append(job)
            else:
                position = next(i for i, queued in enumerate(queue) if self._job_rank(stage, queued) > rank)
                queue.insert(position, job)
            self._dispatch()
        return future

    def reserve_exclusive_downstream(self, size):
        """Let one physically-safe task exceed the soft working RAM target."""
        with self.lock:
            if self._memory_used() or self._cpu_used()>=self.total_budget:return False
            self.downstream_active+=1
            self.downstream_bytes+=size
            return True

    def _dispatch(self):
        # All calls hold the lock. Never invoke user Future callbacks here.
        while (cpu_left := self.total_budget - self._cpu_used()) > 0:
            budget = self.memory_budget
            memory_left = None if budget is None else budget - self._memory_used()
            downstream_memory = min((size for size, _ in self._downstream_waiters.values()), default=0)
            chosen = None
            best_rank = None
            # Prefer reserved lanes on equal deadlines. A page needed sooner
            # may borrow idle permits from the other stage, within the same
            # CPU and memory limits.
            for borrow in (False, True):
                for stage in (1, 0):
                    if not borrow and self.active[stage] >= self.limits[stage]:
                        continue
                    queue = self.queues[stage]
                    for index, job in enumerate(queue):
                        cpu = min(job[5], self.limits[stage], max(1, self.total_budget-1) if stage == 0 else self.total_budget)
                        if stage==0 and self._downstream_waiters:
                            # A live budget reduction can leave the decode limit
                            # above the total. Hand the next free permit to a
                            # waiting compositor before refilling the decode queue.
                            if cpu >= cpu_left:
                                continue
                            # Lend only genuinely idle downstream capacity.
                            if borrow and self.active[0]>=self.limits[0]:continue
                            if memory_left is not None and self.costs[0] * cpu + downstream_memory > memory_left:
                                continue
                        coordinator=len(job)>6 and job[6]
                        if coordinator:
                            cap=self.total_budget if coordinator=='ready' else self.limits[1]
                            if self.coordinators>=max(1,min(cap,self._pool_workers-1)):continue
                            cpu=0
                        charge = self.costs[stage]*cpu
                        charge = min(charge, budget) if budget is not None else charge
                        if cpu > cpu_left:
                            continue
                        if not borrow and self.active[stage]+cpu > self.limits[stage]:
                            continue
                        if memory_left is not None and charge > memory_left:
                            continue
                        key = (stage, job[4]) if job[4] is not None else None
                        if job[0].cancelled() or key is None or key not in self.keys:
                            rank = self._job_rank(stage, job)
                            if chosen is None or rank < best_rank:
                                chosen = stage, index, key
                                best_rank = rank
                            break
                    if chosen is not None and best_rank == (0, 0):
                        break
                if chosen is not None and best_rank == (0, 0):
                    break
            if chosen is None:
                return
            stage, index, key = chosen
            queue = self.queues[stage]
            job = queue[index]
            del queue[index]
            if job[0].cancelled():
                job[0].set_running_or_notify_cancel()
                self.handles[stage].discard(job[0])
                continue
            cpu = min(job[5], self.limits[stage], max(1, self.total_budget-1) if stage == 0 else self.total_budget)
            coordinator=len(job)>6 and job[6]
            if coordinator:
                cpu=0;self.coordinators+=1
            job[0].pipeline_cpu_cost = cpu
            charge = self.costs[stage]*cpu
            charge = min(charge,self.memory_budget) if self.memory_budget is not None else charge
            self.active_bytes += charge
            self.stage_bytes[stage] += charge
            if stage==0:self._record_decode_activity()
            self.active[stage] += cpu
            if stage==0:self._decode_peaks.append((self._decode_clock,self.active[0]))
            if key is not None:
                self.keys.add(key)
            self.pool.submit(self._run, stage, key, job, charge, cpu)

    def _run(self, stage, key, job, charge, cpu):
        future, fn, args, kwargs, _, _ = job[:6]
        value, error, ran = None, None, False
        try:
            ran = future.set_running_or_notify_cancel()
            if ran:
                value = fn(*args, **kwargs)
        except BaseException as ex:
            error = ex
        finally:
            with self.lock:
                if len(job)>6 and job[6]:self.coordinators-=1
                self.active_bytes -= charge
                self.stage_bytes[stage] -= charge
                if stage==0:
                    self._record_decode_activity()
                    if ran:self._decode_completed.append(self._decode_clock)
                self.active[stage] -= cpu
                if key is not None:
                    self.keys.discard(key)
                self._dispatch()
                wake=tuple(set(callback for _,callback in self._downstream_waiters.values()))
            for callback in wake:callback()
            # Callbacks may acquire application/cache locks. No executor lock
            # can span them, including callbacks that submit dependent work.
            if ran:
                if error is None:
                    future.set_result(value)
                else:
                    future.set_exception(error)
            with self.lock:
                self.handles[stage].discard(future)
                complete = all(self.closed) and not any(self.handles)
            if complete:
                self.pool.shutdown(wait=False)
                self._prepare_pool.shutdown(wait=False)

    def trim_idle(self):
        # Called only by the background reclaimer. Never drain a productive
        # pipeline merely to reduce idle thread stacks after a downgrade.
        with self.lock:
            if any(self.active) or self.coordinators or self.downstream_active or any(self.queues) or any(self.closed):
                return False
            old, old_prepare = self.pool, self._prepare_pool
            self.pool = ThreadPoolExecutor(max_workers=self._pool_workers, thread_name_prefix='video-work')
            self._prepare_pool = self._new_prepare_pool()
        old.shutdown(wait=True)
        old_prepare.shutdown(wait=True)
        return True

    def shutdown(self, stage, block=True, cancel=False):
        with self.lock:
            self.closed[stage] = True
            pending = list(self.handles[stage])
            cancel_jobs = [job[0] for job in self.queues[stage]] if cancel else []
        for future in cancel_jobs:
            future.cancel()
        with self.lock:
            self._dispatch()
        if block:
            wait(pending)
        with self.lock:
            complete = all(self.closed) and not any(self.handles)
        if complete:
            self.pool.shutdown(wait=block)
            self._prepare_pool.shutdown(wait=block)


class StageExecutor:
    def __init__(self, group, stage):
        self.group, self.stage = group, stage

    @property
    def _max_workers(self):
        return self.group.limits[self.stage]

    @property
    def _threads(self):
        return self.group.pool._threads

    def submit(self, fn, *args, **kwargs):
        resource_key = kwargs.pop('resource_key', None)
        cpu_cost = kwargs.pop('cpu_cost', 1)
        coordinator=kwargs.pop('coordinator',False)
        page_span = kwargs.pop('page_span', None)
        window_bound = kwargs.pop('window_bound', False)
        return self.group.submit(self.stage, fn, args, kwargs, resource_key, cpu_cost, coordinator, page_span,
                                 window_bound)

    def shutdown(self, wait=True, cancel_futures=False):
        self.group.shutdown(self.stage, wait, cancel_futures)


# Image and algorithm workers
class ImageWorkers:
    def __init__(self, workers, thread_name_prefix='custom-image'):
        self.limit=max(1,int(workers))
        self.pool=ThreadPoolExecutor(self.limit,thread_name_prefix=thread_name_prefix)
        self.lock=threading.RLock()
        self.queue=[]
        self.active=0
        self.closed=False
        self.serial=0
        self.busy_keys={}

    def submit(self,fn,*args,priority=lambda:0,resource_key=None,max_concurrency=1):
        future=Future()
        with self.lock:
            if self.closed:raise RuntimeError('Cannot schedule image kernels after shutdown')
            self.serial+=1
            self.queue.append((priority,self.serial,future,fn,args,resource_key,max(1,int(max_concurrency))))
            self._dispatch()
        return future

    def _dispatch(self):
        while not self.closed and self.active<self.limit and self.queue:
            # Evaluate the latest playback position, including reversals/jumps.
            eligible=[i for i,job in enumerate(self.queue) if job[2].cancelled() or
                job[5] is None or self.busy_keys.get(job[5],0)<job[6]]
            if not eligible:return
            index=min(eligible,key=lambda i:(self.queue[i][0](),self.queue[i][1]))
            job=self.queue.pop(index)
            if job[2].cancelled():continue
            self.active+=1
            if job[5] is not None:self.busy_keys[job[5]]=self.busy_keys.get(job[5],0)+1
            self.pool.submit(self._run,job)

    def _run(self,job):
        _,_,future,fn,args=job[:5]
        try:
            if future.set_running_or_notify_cancel():
                try:result=fn(*args)
                except BaseException as error:future.set_exception(error)
                else:future.set_result(result)
        finally:
            with self.lock:
                self.active-=1
                if job[5] is not None:
                    count=self.busy_keys[job[5]]-1
                    if count:self.busy_keys[job[5]]=count
                    else:self.busy_keys.pop(job[5],None)
                self._dispatch()

    def shutdown(self,wait=True,cancel_futures=False):
        with self.lock:
            self.closed=True
            queued=self.queue;self.queue=[]
        # Never invoke Future callbacks while holding the scheduler lock.
        for job in queued:job[2].cancel()
        # Dispatched wrappers must run to settle their public Futures. Only
        # our metadata queue is cancellable; cancelling wrappers strands callers.
        self.pool.shutdown(wait=wait,cancel_futures=False)


# Dependency continuations
class _Dispatcher:
    """One metadata thread; drain even while Python closes compute executors.

    A ThreadPoolExecutor wrapper that dispatches its next queued item on
    completion can lose that continuation during interpreter shutdown.
    This thread consumes the metadata queue directly, without new pool submits.
    """
    def __init__(self):
        self.condition=threading.Condition()
        self.queue=[];self.serial=0;self.closed=False
        self.thread=threading.Thread(target=self._run,name='pipeline-dispatch')
        self.thread.start()

    def submit(self,function,*args,priority=lambda:0):
        result=Future()
        with self.condition:
            if self.closed:raise RuntimeError('Metadata dispatcher is closing')
            self.serial+=1
            self.queue.append((priority,self.serial,result,function,args))
            self.condition.notify()
        return result

    def _run(self):
        while True:
            with self.condition:
                while not self.queue and not self.closed:self.condition.wait()
                if not self.queue:return
                index=min(range(len(self.queue)),key=lambda i:(self.queue[i][0](),self.queue[i][1]))
                _,_,result,function,args=self.queue.pop(index)
            if result.set_running_or_notify_cancel():
                try:result.set_result(function(*args))
                except BaseException as error:result.set_exception(error)

    def shutdown(self,wait=True):
        with self.condition:
            self.closed=True;self.condition.notify_all()
        if wait and threading.current_thread() is not self.thread:self.thread.join()


def gather(futures, return_exceptions=False):
    """Settle ALL dependencies, including failures, before releasing readers."""
    futures=tuple(futures)
    result=Future();result.set_running_or_notify_cancel()
    if not futures:
        result.set_result([]);return result
    lock=threading.Lock();remaining=[len(futures)]
    def settled(_):
        with lock:
            remaining[0]-=1
            last=remaining[0]==0
        if last:
            values=[];error=None
            for future in futures:
                try:values.append(future.result())  # All are already complete.
                except BaseException as exception:
                    values.append(exception)
                    if error is None:error=exception
            if error is not None and not return_exceptions:result.set_exception(error)
            else:result.set_result(values)
    for future in futures:future.add_done_callback(settled)
    return result


def run_inline(steps):
    """Compatibility for explicit synchronous export/headless callers."""
    value=None;error=None;first=True
    try:
        while True:
            try:
                pending=next(steps) if first else steps.throw(error) if error is not None else steps.send(value)
                first=False
            except StopIteration as done:return done.value
            if not isinstance(pending,Future):raise TypeError('Expected Future dependency')
            try:value=pending.result();error=None
            except BaseException as exception:value=None;error=exception
    finally:steps.close()


def prepared(steps, stack):
    """Enter a generator-backed cache lease without waiting on a worker."""
    stack.callback(steps.close)
    value=None;error=None;first=True
    while True:
        pending=next(steps) if first else steps.throw(error) if error is not None else steps.send(value)
        first=False
        if not isinstance(pending,Future):return pending
        try:value=yield pending;error=None
        except BaseException as exception:value=None;error=exception


class DependencyScheduler:
    def __init__(self):
        self.lock=threading.RLock()
        self.dispatcher=_Dispatcher()
        self.tasks={}
        self.closing=False
        self.finished=0

    def start(self,function,*args,priority=lambda:0):
        result=Future()
        # Cancellation uses generation/window predicates. The promise remains
        # running until cleanup completes; cancel() must not release live leases.
        result.set_running_or_notify_cancel()
        task=dict(future=result,function=function,args=args,steps=None,priority=priority,state='ready')
        with self.lock:
            if self.closing:raise RuntimeError('Dependency scheduler is closing')
            self.tasks[result]=task
            try:self.dispatcher.submit(self._step,task,None,None,True,priority=priority)
            except BaseException:
                self.tasks.pop(result,None)
                raise
        return result

    def submit(self,executor,function,*args,dependencies=(),priority=lambda:0):
        def steps():
            if dependencies:yield gather(dependencies)
            value=yield executor.submit(function,*args)
            # A ready stage may itself construct another asynchronous graph.
            while isinstance(value,Future):value=yield value
            return value
        return self.start(steps,priority=priority)

    def _resume(self,task,pending):
        try:value=pending.result();error=None  # Callback: never blocks.
        except BaseException as exception:value=None;error=exception
        with self.lock:
            task['state']='ready'
            draining=self.closing
            if not draining:
                self.dispatcher.submit(self._step,task,value,error,False,priority=task['priority'])
        # Interpreter shutdown forbids new ThreadPoolExecutor submissions.
        # Closing continuations only unwind leases/cancellation and run on the
        # completion thread, so draining needs no newly submitted wrapper.
        if draining:self._step(task,value,error,False)

    def _step(self,task,value,error,first):
        try:
            task['state']='running'
            if first:task['steps']=task['function'](*task['args'])
            steps=task['steps']
            pending=next(steps) if first else steps.throw(error) if error is not None else steps.send(value)
            if not isinstance(pending,Future):raise TypeError('Coroutine must yield a Future')
            with self.lock:task['state']='waiting'
            pending.add_done_callback(lambda future:self._resume(task,future))
            return
        except StopIteration as done:
            task['future'].set_result(done.value)
        except BaseException as exception:
            task['future'].set_exception(exception)
        finally:
            if task['future'].done():
                with self.lock:
                    self.tasks.pop(task['future'],None);self.finished+=1
                    task['function']=None;task['args']=();task['steps']=None;task['priority']=lambda:0
                    stop=self.closing and not self.tasks
                if stop:self.dispatcher.shutdown(wait=False)

    def snapshot(self):
        with self.lock:
            return dict(pending=len(self.tasks),waiting=sum(t['state']=='waiting' for t in self.tasks.values()),finished=self.finished)

    def shutdown(self,wait_for_tasks=False):
        with self.lock:
            self.closing=True;tasks=list(self.tasks)
        if wait_for_tasks:
            wait(tasks)
            self.dispatcher.shutdown(wait=True)
        elif not tasks:self.dispatcher.shutdown(wait=False)
