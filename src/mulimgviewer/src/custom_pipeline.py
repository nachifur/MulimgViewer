"""Bounded disk-backed algorithm stage, shared by image and video playback.

Only metadata is queued. User pixels exist while a task holds a resource permit;
completed results are disk-backed JPG/PNG paths. Waiters never hold a pixel/CPU permit.
"""
from .image_encoding import cache_png_level, cache_quality
import copy
import hashlib
import json
import os
import shutil
import threading
import time
import uuid
import weakref
from collections import deque
from concurrent.futures import ThreadPoolExecutor, CancelledError, wait
from contextlib import contextmanager, ExitStack
from pathlib import Path

from PIL import Image
from .custom_func.contract import specification, processing_indices, display_grid, display_indices
from .custom_func.runtime import state, execution_lock
from .cache_layout import MediaLayout, create_task, remove_empty_work, VisibleCache, processed_names, component, source_record, cache_image_extension, save_cache_image
from .pipeline_executor import ImageWorkers
from .playback_policy import allocate_stages, available_memory_bytes
from .pipeline_executor import DependencyScheduler, gather, prepared, run_inline
from .canvas import mosaic_working_bytes


def current_only(manager):
    registry=getattr(manager,'_custom_algorithm_registry',None)
    params=manager.layout_params
    if not registry or len(params)<=38 or not (params[32] or params[38]):return False
    indices=processing_indices(registry,params)
    return any(specification(registry,index)['ordered'] for index in indices)


class WorkBudget:
    def __init__(self):
        self.condition = threading.Condition()
        self.limit, self.memory = 1, None
        self.capacity=None
        self.reservation=None
        self.active = self.bytes = 0
        self.active_threads=set()
        self.waiting=[];self.serial=0;self.active_by_stage={0:0,1:0,2:0};self.service={}
        self.page_work={};self.stage_memory={};self.stage_caps=None;self.targets=(1,1,1)
        self._model_profile=None;self._last_model_update=0.;self.planned_capacity=None

    def configure(self, workers, memory, capacity=None, reservation=None):
        with self.condition:
            self.limit, self.memory = max(1,int(workers)), memory
            self.capacity=capacity
            self.reservation=reservation
            if capacity is None:self.planned_capacity=None
            self._update_targets(force=True)
            self.condition.notify_all()

    def set_target_capacity(self,capacity):
        with self.condition:
            self.planned_capacity=max(1,int(capacity))
            self._update_targets(force=True)
            self.condition.notify_all()

    def configure_model(self, profile, caps):
        with self.condition:
            if profile!=self._model_profile:
                self.page_work.clear();self.stage_memory.clear();self._last_model_update=0.
                self._model_profile=profile
            self.stage_caps=tuple(caps)
            self._update_targets(force=True)
            self.condition.notify_all()

    def _update_targets(self, force=False):
        now=time.perf_counter()
        if not force and now-self._last_model_update<.25:return
        # Warm-up defaults give every stage a chance; actual service samples
        # then replace them without holding any permit while waiting on input.
        work=[self.page_work.get(stage,1.) for stage in range(3)]
        plan=allocate_stages(min(self.limit,self.planned_capacity or self.limit),work,self.stage_caps,
            [self.stage_memory.get(stage,0) for stage in range(3)],self.memory)
        self.targets=plan.targets;self._last_model_update=now

    def model_snapshot(self):
        with self.condition:
            return dict(work=dict(self.page_work),memory=dict(self.stage_memory),targets=self.targets,caps=self.stage_caps)

    def _ticket_key(self, ticket):
        stage=-ticket[0];target=self.targets[stage] if stage<len(self.targets) else 1
        active=self.active_by_stage.get(stage,0)
        return (ticket[1](),0 if active<target else 1,active/max(1,target),-stage,ticket[2])

    def _wake(self):
        with self.condition:self.condition.notify_all()

    @contextmanager
    def acquire(self, size=0, cancelled=lambda:False, priority=0, order=lambda:0, units=1., resident_size=None):
        size=max(0,int(size))
        resident=size if resident_size is None else max(0,int(resident_size))
        with self.condition:
            self.serial+=1;ticket=(-priority,order,self.serial,size)
            self.waiting.append(ticket)
            owner=getattr(self.reservation,'__self__',None)
            demand=(id(self),ticket[2])
            if owner is not None:owner.adjust_downstream_waiting(demand,size,self._wake)
            try:
                while True:
                    if cancelled():raise CancelledError()
                    lanes,memory=self.capacity() if self.capacity is not None else (self.limit,self.memory)
                    if self.memory is not None:memory=self.memory if memory is None else min(memory,self.memory)
                    ceiling=self.memory
                    shared=getattr(owner,'memory_budget',None)
                    if shared is not None:ceiling=shared if ceiling is None else min(ceiling,shared)
                    # The mode budget limits concurrency, not the size of a
                    # single display. Drain other work before borrowing RAM.
                    oversized=ceiling is not None and size>ceiling
                    fitting=[item for item in self.waiting if memory is None or self.bytes+item[3]<=memory
                             or (self.active==0 and ceiling is not None and item[3]>ceiling)]
                    if (self.active < min(self.limit,lanes) and fitting
                            and ticket==min(fitting,key=self._ticket_key)):
                        reservation=self.reservation
                        busy=self.active or (owner is not None and owner.memory_snapshot()[0])
                        if oversized and busy:
                            self.condition.wait(.05)
                            continue
                        if oversized or size>=32*1024**2:
                            available=available_memory_bytes()
                            unsafe=(available is None and oversized) or (available is not None and resident>int(available*.85))
                            if unsafe:
                                if busy:
                                    self.condition.wait(.05)
                                    continue
                                raise MemoryError('Not enough available system memory for this task; reduce layout or display scale')
                        if oversized:
                            if reservation is None:break
                            if owner is not None and owner.reserve_exclusive_downstream(size):break
                        elif reservation is None or reservation(1,size):break
                    self.condition.wait(.05)
            finally:
                self.waiting.remove(ticket);self.condition.notify_all()
                if owner is not None:owner.adjust_downstream_waiting(demand)
            profile=self._model_profile
            self.active+=1;self.bytes+=size
            self.active_threads.add(threading.get_ident())
            self.active_by_stage[priority]=self.active_by_stage.get(priority,0)+1
        started=time.perf_counter()
        try:yield
        finally:
            with self.condition:
                self.active_threads.discard(threading.get_ident())
                self.active-=1;self.bytes-=size;self.condition.notify_all()
                if reservation is not None:reservation(-1,-size)
                self.active_by_stage[priority]-=1
                elapsed=time.perf_counter()-started
                self.service[priority]=.8*self.service.get(priority,elapsed)+.2*elapsed
                if profile==self._model_profile:
                    per_page=elapsed/max(1e-9,units)
                    self.page_work[priority]=.9*self.page_work.get(priority,per_page)+.1*per_page
                    self.stage_memory[priority]=max(size,self.stage_memory.get(priority,0))
                self._update_targets()


class CustomPipeline:
    def __init__(self, directory, public_root=None, *, workers=None, pool=None):
        self.directory=Path(directory).resolve()
        self.lock=threading.RLock()
        self.readers=threading.Condition(self.lock)
        self.budget=WorkBudget()
        self.scheduler=DependencyScheduler()
        self.cleanup_pool=ThreadPoolExecutor(1,thread_name_prefix='algorithm-cleanup')
        self._prune_future=None;self._prune_revision=0
        self._owns_pool=pool is None
        self.pool=pool if pool is not None else ImageWorkers(max(1,int(workers) if workers is not None else (os.cpu_count() or 1)),thread_name_prefix='algorithm-work')
        # Only ready algorithm computation runs here; parent continuations
        # live in the metadata scheduler and never wait inside this pool.
        self.image_pool=self.pool  # One ready-work pool; parents now await via the scheduler.
        self.entries={};self.windows={};self.closed=False
        self.video_focus = None
        self.history={};self.hits=self.misses=0
        self.peak_active=0
        self._pending_deletions=set()
        self._retired_entries=[]
        self._initialized=False
        self._init_lock=threading.Lock()
        self._delete_lock=threading.RLock()
        self.visible=VisibleCache(public_root or MediaLayout(self.directory).algorithms,self._reserve_visible,self._release_visible)
        self.mosaic_stage=None

    def _reserve_visible(self,entry,size):
        with self.lock:
            entry['reserved']=entry.get('reserved',0)+size

    def _release_visible(self,entry,size):
        with self.lock:
            entry['bytes']=max(0,entry.get('bytes',0)-size)
            entry['_visible_copied']=max(0,entry.get('_visible_copied',0)-size)

    def configure(self, workers, memory, capacity=None, reservation=None):
        self.budget.configure(workers,memory,capacity,reservation)

    def set_window(self, owner, epoch, window, current, active=None, direction=None):
        # Metadata only: callable from the GUI without disk access.
        with self.lock:
            if owner != 'video':
                self.video_focus = None
            elif direction is not None:
                # Only the playback planner moves the queue focus. An older
                # page coordinator can finish setting up after a seek.
                self.video_focus = (epoch, current, direction)
            self.windows={owner:(epoch,tuple(window),current)}
            self.active_names=active

    def configure_stages(self,manager):
        registry=manager._custom_algorithm_registry
        indices=processing_indices(registry,manager.layout_params)
        caps=0;devices=set()
        for index in indices:
            spec=specification(registry,index)
            if spec['device']=='cpu':caps+=spec['max_concurrency']
            else:devices.add(spec['device'])
        caps+=len(devices)
        window=next(iter(self.windows.values()),None)
        pages=window[1][1]-window[1][0]+1 if window is not None else self.budget.limit
        profile=(tuple((owner,value[0]) for owner,value in self.windows.items()),repr(manager.layout_params),registry)
        self.budget.configure_model(profile,(caps,max(1,pages)*(len(indices)+1),
            max(1,pages) if (display_grid(registry,manager.layout_params)[0]*display_grid(registry,manager.layout_params)[1]>1
                or not display_indices(registry,manager.layout_params)) else 0))

    def node_valid(self,owner,epoch,batch,algorithm):
        return self._valid(owner,epoch,batch) and (getattr(self,'active_names',None) is None or algorithm in self.active_names)

    def _valid(self, owner, epoch, batch):
        value=self.windows.get(owner)
        return not self.closed and value is not None and value[0]==epoch and value[1][0]<=batch<=value[1][1]

    def _initialize(self):
        with self._init_lock:
            if self.closed:raise CancelledError()
            if self._initialized:return
            # This directory belongs exclusively to this pipeline instance.
            for path in self.directory.glob('*'):
                if path.is_dir() and path.name.startswith(('result_','tmp_')):
                    self._remove(path)
            self.visible.clear_owned()
            self._initialized=True

    def _remove(self, path):
        with self._delete_lock:self._remove_locked(path)

    def _remove_locked(self,path):
        candidate=Path(path).absolute()
        if candidate.parent!=self.directory:
            raise ValueError(f'Custom cache cleanup escaped its directory: {candidate} (root {self.directory})')
        if not candidate.exists():
            with self.lock:self._pending_deletions.discard(candidate)
            return
        # Resolve both sides at the same time. Windows can canonicalize a
        # partially-created/deleted ancestor differently from its startup path.
        # Child links escaping the current owned parent are still rejected.
        resolved=candidate.resolve();root=self.directory.resolve()
        if resolved.parent!=root:
            if not candidate.exists():
                with self.lock:self._pending_deletions.discard(candidate)
                return
            raise ValueError(f'Custom cache cleanup escaped its directory: {resolved!r} (root {root!r})')
        shutil.rmtree(str(candidate),ignore_errors=True)
        # Windows may temporarily retain a handle (e.g. antivirus). Keep a
        # retry record rather than orphaning the directory permanently.
        remaining=candidate.exists()
        with self.lock:
            if remaining:self._pending_deletions.add(candidate)
            else:self._pending_deletions.discard(candidate)

    def _retire_versions(self,key,algorithm,user):
        """One current version per page/algorithm/layer; active readers finish."""
        mosaic=key.startswith('mosaic:')
        for old_key,entry in self.entries.items():
            if old_key!=key and old_key.startswith('mosaic:')==mosaic and entry.get('algorithm')==algorithm:
                entry['users'].discard(user)

    def publish_entry(self,entry,valid=lambda:True):
        if '_public_target' in entry and not self.visible.current(entry):
            with self.lock:
                base=max(0,entry.get('bytes',0)-entry.get('_visible_copied',0))
            self.visible.publish(entry['_public_target'],entry['_public_files'],entry,valid,
                metadata=entry.get('_public_metadata'))
            if base:
                with self.lock:
                    entry['bytes']=base+entry.get('_visible_copied',0);entry['reserved']=0

    def request_prune(self):
        # Coalesced IO cleanup must not hold up dependency continuations or
        # publication of a ready frame. Logical window validity changes first.
        with self.lock:
            if self.closed:return
            self._prune_revision+=1
            if self._prune_future is not None and not self._prune_future.done():return
            def drain():
                while True:
                    with self.lock:revision=self._prune_revision
                    self._prune()
                    with self.lock:
                        if revision==self._prune_revision:
                            self._prune_future=None
                            return
            self._prune_future=self.cleanup_pool.submit(drain)

    def _park(self, entry):
        """Keep only published files while there are no pinned readers."""
        if self.directory.name != '.work' or entry.get('_parked') or not entry.get('_public_files'):
            return
        with self.visible.lock:
            key = entry.get('_visible_key')
            if (key in self.visible._changing or self.visible.owners.get(key) is not entry
                    or entry.get('_visible_incomplete')):
                return
            try:
                # Detach in one rename so a new reader can recreate its lease
                # immediately, while slow recursive cleanup runs outside locks.
                retired = self.directory / ('task-' + uuid.uuid4().hex)
                entry['directory'].rename(retired)
            except OSError:
                return
            entry['_parked'] = True
            return retired

    def restore(self, entry):
        """Called under the pipeline lock before pinning an idle entry."""
        if not entry.get('_parked'):
            return True
        with self.visible.lock:
            key = entry['_visible_key']
            if (key in self.visible._changing or self.visible.owners.get(key) is not entry
                    or entry.get('_visible_incomplete')):
                return False
            staging = self.directory / ('task-' + uuid.uuid4().hex)
            try:
                create_task(staging)
                for name in entry['_public_files']:
                    source = entry['_public_target'] / name
                    path = staging / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    version = entry['_published_versions'].get(name)
                    try:
                        os.link(source, path)
                        check = path
                    except OSError:
                        shutil.copy2(source, path)
                        check = source
                    if version and self.visible.file_version(check) != version:
                        raise OSError('Published frame was replaced')
                staging.rename(entry['directory'])
            except OSError:
                self._pending_deletions.add(staging)
                return False
            entry.pop('_parked')
            return True

    def _prune(self):
        # Only detach idle tasks under the lock. Delete their contents afterwards.
        detached=[]
        remove=[]
        with self.lock:
            remove,self._retired_entries=self._retired_entries,[]
            for key,entry in sorted(self.entries.items(),key=lambda pair:pair[1]['used']):
                entry['users']={user for user in entry['users'] if self._valid(*user)}
                if not entry['pins'] and entry['future'].done() and (
                        not entry['users'] or not entry.get('cacheable',True)
                        or entry['future'].cancelled() or entry['future'].exception() is not None
                        or (getattr(self,'active_names',None) is not None and entry.get('algorithm') not in self.active_names)):
                    self.entries.pop(key,None);remove.append((entry['directory'],entry))
                elif not entry['pins'] and entry['future'].done():
                    path=self._park(entry)
                    if path:detached.append(path)
            retry=self._pending_deletions-{entry['directory'] for entry in self.entries.values()}
        for path,entry in remove:
            try:self.visible.remove(entry)
            except OSError:
                with self.lock:self._retired_entries.append((path,entry))
                continue
            self._remove(path)
        for path in (*retry,*detached):self._remove(path)
        remove_empty_work(self.directory)

    def _input_signature(self,paths):
        signature=[];pixels=0
        provider=getattr(getattr(self,'pixel_cache',None),'get',lambda path:None)
        for value in paths:
            path=Path(value).resolve();info=path.stat()
            signature.append((str(path),info.st_size,info.st_mtime_ns))
            cached=provider(value)
            if cached is not None:pixels+=cached.width*cached.height
            else:
                with open(path,'rb') as stream, Image.open(stream) as image:pixels+=image.width*image.height
        return signature,pixels

    def _descriptor(self, manager, paths, index, owner, epoch, batch, inputs=None):
        registry=manager._custom_algorithm_registry
        spec=specification(registry,index)
        signature,pixels=self._input_signature(paths) if inputs is None else inputs
        version=(registry[index],signature,batch,cache_image_extension(manager),cache_quality(manager),cache_png_level(manager))
        if not spec['cacheable']:version+=(owner,repr(epoch),batch)
        digest=hashlib.sha256(repr(version).encode('utf-8')).hexdigest()
        size=max(32*1024**2,pixels*spec['working_set_bytes_per_pixel']+spec['working_set_bytes'])
        return digest,spec,size

    @contextmanager
    def lease_export_results(self,manager,paths,batch):
        """Lease immutable full-resolution results, never public cache aliases.

        Source identity/stat, algorithm implementation and page must match.
        Only successful, explicitly cacheable, unordered nodes are eligible.
        Missing/retired nodes are an optimization miss, not an export failure.
        """
        entries=[];results={}
        try:
            indices=processing_indices(manager._custom_algorithm_registry,manager.layout_params)
            inputs=self._input_signature(paths) if indices else None
            for index in indices:
                key,spec,_=self._descriptor(manager,paths,index,'export','page',batch,inputs)
                if spec['identity'] or not spec['cacheable'] or spec['ordered']:continue
                with self.lock:
                    entry=self.entries.get(key)
                    if self.closed or entry is None:continue
                    future=entry['future']
                    if not future.done() or future.cancelled() or future.exception() is not None:continue
                    if not self.restore(entry):continue
                    entry['pins']+=1;entries.append(entry)
                    results[index]=future.result()
            # A preview mosaic is an export mosaic only when BOTH scales
            # match. Use the production render key, not its public filename.
            if list(manager.layout_params[4])==list(manager.layout_params[5]):
                capture = getattr(manager, '_export_deferred_page', None)
                if capture is not None:
                    manager = copy.copy(manager)
                    manager._video_deferred_page = capture(paths)
                from .image_pipeline import mosaic_request_key
                from .custom_func.contract import original_index,display_indices
                original=original_index(manager._custom_algorithm_registry)
                mosaics={}
                for index in dict.fromkeys([original]+display_indices(manager._custom_algorithm_registry,manager.layout_params)):
                    inputs_for=paths if index is None or index==original else results.get(index)
                    if inputs_for is None:continue
                    key,_,_=mosaic_request_key(manager,index,inputs_for,manager.draw_points,batch)
                    with self.lock:
                        entry=self.entries.get(key)
                        if self.closed or entry is None or not entry.get('cacheable',True):continue
                        future=entry['future']
                        if not future.done() or future.cancelled() or future.exception() is not None:continue
                        if not self.restore(entry):continue
                        entry['pins']+=1;entries.append(entry)
                        mosaics[index]=future.result()
                results['_mosaics']=mosaics
        except (FileNotFoundError,OSError):pass
        try:
            valid={i:paths for i,paths in results.items() if i!='_mosaics' and all(Path(p).is_file() for p in paths)}
            valid['_mosaics']={i:value for i,value in results.get('_mosaics',{}).items() if Path(value[0]).is_file()}
            yield valid
        finally:
            with self.lock:
                for entry in entries:entry['pins']-=1
                self.readers.notify_all()
            self.request_prune()

    def composition_bytes(self, flist, results, manager=None, canvas_size=None):
        if canvas_size is not None:
            largest=max((image.width*image.height for image in manager.img_list),default=0)
            return mosaic_working_bytes(canvas_size,largest,getattr(manager,'_disk_backed_canvas',None))
        pixels=0;largest=0;width=height=1
        # Identity results reference the same inputs. Open each header once,
        # not once for the raw layer and again for every identity algorithm.
        paths=dict.fromkeys([p for group in results.values() for p in group]+list(flist))
        provider=getattr(getattr(self,'pixel_cache',None),'get',lambda path:None)
        for path in paths:
            cached=provider(path) or provider(('header',str(path)))
            if cached is not None:
                source_width,source_height=cached.size
            else:
                with open(path,'rb') as stream, Image.open(stream) as image:
                    source_width,source_height=image.size
            pixels+=source_width*source_height
            largest=max(largest,source_width*source_height)
            width=max(width,source_width);height=max(height,source_height)
        if manager is None:return max(32*1024**2,pixels*16)
        params=manager.layout_params
        resolution=params[6]
        if resolution[0]>0 and resolution[1]>0:width,height=resolution
        elif resolution[0]>0:height=height*resolution[0]/width;width=resolution[0]
        elif resolution[1]>0:width=width*resolution[1]/height;height=resolution[1]
        width=max(1,width*params[4][0]);height=max(1,height*params[4][1])
        rows=cols=1
        for grid in params[:3]:rows*=grid[0];cols*=grid[1]
        if params[32] or params[38]:
            from .custom_func.contract import display_grid
            extra_rows,extra_cols=display_grid(manager._custom_algorithm_registry,params)
            rows*=extra_rows;cols*=extra_cols
        gap=max([0]+[float(value) for value in params[3]])
        title=params[17]
        title_height=2*float(title[8]) if title[1] else 0
        canvas=(width+gap)*cols*(height+gap+title_height)*rows
        # One decoded source tile at a time, plus canvases and display copies.
        return mosaic_working_bytes((canvas,1),largest)

    @contextmanager
    def prepare(self, manager, flist, batch, owner, epoch, cancelled=lambda:False, on_ready=None):
        # Explicit Save/headless API stays synchronous. Live playback uses the
        # same lease generator through the nonblocking dependency scheduler.
        with ExitStack() as stack:
            result=run_inline(prepared(self.prepare_steps(manager,flist,batch,owner,epoch,cancelled,on_ready),stack))
            yield result

    def prepare_steps(self, manager, flist, batch, owner, epoch, cancelled=lambda:False, on_ready=None,defer_prune=False):
        params=manager.layout_params
        if len(params)<=38 or not (params[32] or params[38]):
            yield {};return
        self._initialize()
        paths,_=manager._normalize_flist_input(flist)
        paths=tuple(paths or ())
        registry=manager._custom_algorithm_registry
        self.configure_stages(manager)
        if not registry and params[32]:raise ValueError('No custom algorithms are installed')
        selected=params[37] if 0<=params[37]<len(registry) else 0
        indices=processing_indices(registry,params)
        leases=[];lease_indices={};results={}
        inputs=self._input_signature(paths) if indices else None
        try:
            for index in indices:
                if cancelled():raise CancelledError()
                key,spec,size=self._descriptor(manager,paths,index,owner,epoch,batch,inputs)
                algorithm=spec.get('cache_name',registry[index][0])
                reused=getattr(manager,'_export_reused_results',{}).get(index)
                if reused is not None and spec['cacheable'] and not spec['ordered']:
                    results[index]=reused
                    if on_ready is not None:on_ready(index,reused)
                    continue
                if spec['identity']:
                    results[index]=paths
                    if on_ready is not None:on_ready(index,paths)
                    continue
                with self.lock:
                    if not self.node_valid(owner,epoch,batch,algorithm):raise CancelledError()
                    self._retire_versions(key,algorithm,(owner,epoch,batch))
                    if spec['ordered'] and batch!=self.windows[owner][2]:raise CancelledError()
                    entry=self.entries.get(key)
                    if entry is not None and entry['future'].done():
                        try:
                            entry['future'].result()
                            if not self.restore(entry):
                                self._retired_entries.append((entry['directory'],entry))
                                entry=None
                        except Exception:entry=None
                        if entry is None:self.entries.pop(key,None)
                    if entry is None:
                        entry=dict(directory=self.directory/f'task-{uuid.uuid4().hex}',users=set(),pins=0,
                                   used=time.monotonic(),bytes=0,input_paths=paths,page=batch,cacheable=spec['cacheable'],algorithm=algorithm,jpeg_quality=cache_quality(manager),png_level=cache_png_level(manager))
                        self.entries[key]=entry;self.misses+=1
                        try:entry['future']=self._submit_process(manager,paths,index,spec,size,entry,owner,epoch,batch,cancelled)
                        except BaseException:
                            self.entries.pop(key,None);raise
                    else:self.hits+=1
                    entry['pins']+=1;entry['used']=time.monotonic()
                    entry['users'].add((owner,epoch,batch));leases.append(entry)
                    lease_indices[index]=entry
                    results[index]=entry['future']
                if on_ready is not None:
                    callback_ref=weakref.WeakMethod(on_ready) if getattr(on_ready,'__self__',None) is not None else weakref.ref(on_ready)
                    def ready(future,index=index,callback_ref=callback_ref):
                        callback=callback_ref()
                        if callback is not None and not future.cancelled() and future.exception() is None:callback(index,future.result())
                    entry['future'].add_done_callback(ready)
            for index,future in list(results.items()):
                if hasattr(future,'result'):
                    paths_ready=yield future
                    if not all(Path(path).is_file() for path in paths_ready):
                        entry=lease_indices[index]
                        _,spec,size=self._descriptor(manager,paths,index,owner,epoch,batch)
                        with self.lock:
                            if entry['future'] is future:
                                entry['bytes']=0
                                entry['future']=self._submit_process(manager,paths,index,spec,size,entry,owner,epoch,batch,cancelled)
                            future=entry['future']
                        paths_ready=yield future
                    results[index]=paths_ready
            if cancelled():raise CancelledError()
            for entry in leases:self.publish_entry(entry,lambda:not cancelled())
            yield results
        finally:
            with self.lock:
                for entry in leases:entry['pins']-=1
                self.readers.notify_all()
            self.request_prune() if defer_prune else self._prune()

    def _submit_process(self,manager,paths,index,spec,size,entry,owner,epoch,batch,cancelled):
        args=(manager,paths,index,spec,size,entry,owner,epoch,batch,cancelled)
        if spec.get('api_version')==2 and spec['processing_mode']=='image':
            return self.scheduler.start(self._process_steps,*args,priority=lambda:self._image_priority(owner,batch))
        key=('cpu',id(manager._custom_algorithm_session),index) if spec['device']=='cpu' else ('device',spec['device'])
        return self.pool.submit(self._process,*args,resource_key=key,
            max_concurrency=spec['max_concurrency'] if spec['device']=='cpu' else 1,
            priority=lambda:self._image_priority(owner,batch))

    def _process(self,*args):
        getattr(args[0],'_export_checkpoint',lambda:None)()
        return run_inline(self._process_steps(*args))

    def _process_steps(self, manager, paths, index, spec, size, entry, owner, epoch, batch, cancelled):
        from .custom_func.main import main, algorithm_context
        def stale():
            return not self.node_valid(owner,epoch,batch,spec.get('cache_name',manager._custom_algorithm_registry[index][0]))
        previous=(getattr(state,'registry',None),getattr(state,'preview',False),getattr(state,'session',None),
                  getattr(state,'sequence_context',None))
        image_mode=spec.get('api_version')==2 and spec['processing_mode']=='image'
        if not image_mode:
            state.registry=manager._custom_algorithm_registry
            state.session=manager._custom_algorithm_session;state.preview=True
            state.sequence_context=(owner,epoch,batch)
        temporary=self.directory/f'task-{uuid.uuid4().hex}'
        images=[];outputs=[]
        try:
            with ExitStack() as resources:
                started=time.perf_counter()
                if spec.get('api_version') == 2 and spec['processing_mode'] == 'image':
                    # No parent compute permit: each full-resolution image owns
                    # its admission, decode, kernel, cache write and pixel lifetime.
                    create_task(temporary)
                    names=processed_names(manager,paths)
                    sizes=[]
                    for path in paths:
                        with Image.open(path) as image:sizes.append(image.size)
                    preview_size=self._preview_size(manager,sizes)
                    jobs=[]
                    try:
                        for path,name,pixels in zip(paths,names,sizes):
                            if stale():raise CancelledError()
                            image_bytes=max(32*1024**2,pixels[0]*pixels[1]*spec['working_set_bytes_per_pixel']+spec['working_set_bytes'])
                            jobs.append(self.image_pool.submit(self._process_one,manager,path,name,index,
                                image_bytes,entry,temporary,preview_size,owner,epoch,batch,stale,
                                priority=lambda:self._image_priority(owner,batch),
                                resource_key=(id(manager._custom_algorithm_session),index),max_concurrency=spec['max_concurrency']))
                        yield gather(jobs)
                    except BaseException:
                        for job in jobs:
                            if not job.done():job.cancel()
                        # Drain writers through a Future; never occupy a worker
                        # waiting on sibling image tasks.
                        if any(not job.done() for job in jobs):yield gather(jobs,return_exceptions=True)
                        raise
                else:
                    # Legacy/GPU batches retain one call, one shared model, and
                    # their declared full-batch working-memory admission.
                    with algorithm_context(index):
                        resources.enter_context(self.budget.acquire(size,stale,units=1/max(1,len(processing_indices(manager._custom_algorithm_registry,manager.layout_params)))))
                        with self.lock:self.peak_active=max(self.peak_active,self.budget.active)
                        for path in paths:
                            with Image.open(path) as image:images.append(image.convert('RGB'))
                        outputs=list(main(images,'',name_list=[Path(p).name for p in paths],algorithm_type=index))
                    if len(outputs)!=len(paths) or not all(isinstance(image,Image.Image) for image in outputs):
                        raise ValueError('Custom main must return one Pillow image per input, in input order')
                    if stale():raise CancelledError()
                    self.request_prune()
                    create_task(temporary)
                    names=processed_names(manager,paths)
                    preview_size=self._preview_size(manager,[image.size for image in images])
                    for name,image,source_path in zip(names,outputs,paths):
                        self._write_output(entry,temporary,name,image,source_path,preview_size)
                args=(manager,paths,index,spec,entry,temporary,names,batch,started,cancelled,stale)
                if spec.get('api_version')==2 and spec['processing_mode']=='image':
                    return (yield self.pool.submit(self._finalize_processed,*args))
                return self._finalize_processed(*args)
        finally:
            with self.lock:entry['reserved']=0
            if not image_mode:state.registry,state.preview,state.session,state.sequence_context=previous
            for image in {id(image):image for image in images+outputs if isinstance(image,Image.Image)}.values():image.close()
            if temporary.exists():
                with self.lock:self._pending_deletions.add(temporary)
                self.request_prune()

    def _finalize_processed(self,manager,paths,index,spec,entry,temporary,names,batch,started,cancelled,stale):
        (temporary/'cache_info.json').write_text(json.dumps(dict(algorithm=manager._custom_algorithm_registry[index][0],
            algorithm_path=manager._custom_algorithm_registry[index][1],
            page=batch+1,cache_version=spec['cache_version'],inputs=list(paths),outputs=names),
            ensure_ascii=False,indent=2),encoding='utf-8')
        amount=sum(path.stat().st_size for path in temporary.rglob('*') if path.is_file())
        if stale():raise CancelledError()
        # Atomic directory publication: consumers see all results together.
        if entry['directory'].exists():self._remove(entry['directory'])
        for attempt in range(7):
            if stale():raise CancelledError()
            try:
                os.replace(str(temporary),str(entry['directory']))
                break
            except OSError as error:
                # Windows indexers/antivirus can briefly retain a
                # handle after PNG close. Retry only transient sharing
                # failures, on this background worker, with a hard bound.
                transient=getattr(error,'winerror',None) in (5,32,33)
                if not transient or attempt==6:raise
                time.sleep(.01*2**attempt)
        algorithm=component(manager._custom_algorithm_registry[index][0])
        visible=MediaLayout(self.visible.root.parent).processed(algorithm)
        entry['_public_target']=visible
        entry['_public_files']={name:entry['directory']/name for name in names}
        catalogs={}
        from .cache_layout import source_directory_names, source_names
        original_names=source_directory_names(manager)
        for name,source,relative in zip(names,paths,source_names(manager,paths)):
            folder=Path(name).parts[0]
            manifest=(Path(folder)/'source.json').as_posix()
            if manifest in catalogs:continue
            number=int(Path(relative).parts[0].removeprefix('source_'))-1
            value=source_record(manager,number,Path(source).parent)
            catalog_name=original_names.get(number,Path(value['path']).stem if value['media']=='video' else Path(value['path']).name)
            source_catalog=MediaLayout(self.visible.root.parent).source(catalog_name)/'source.json'
            value.update(algorithm=manager._custom_algorithm_registry[index][0],
                algorithm_path=str(Path(manager._custom_algorithm_registry[index][1]).absolute()),
                cache_version=spec['cache_version'],
                processed_encoding=cache_image_extension(manager),
                raw_frames_path=str(Path(source).parent.absolute()),
                processed_frames_path=str(visible/folder),
                source_catalog=str(source_catalog))
            catalogs[manifest]=value
        entry['_public_metadata']=catalogs
        self.publish_entry(entry,lambda:not cancelled())
        with self.lock:
            entry['bytes']=amount+entry.get('_visible_copied',0)
            entry['reserved']=0
            self.history.setdefault(index,deque(maxlen=32)).append(time.perf_counter()-started)
        return tuple(str(entry['directory']/name) for name in names)

    def _preview_size(self,manager,sizes):
        params=manager.layout_params
        if getattr(self,'pixel_cache',None) is None or not sizes or len(params)<=6 or not params[4] or not params[6]:
            return None
        from .canvas import source_resolution
        resolution=source_resolution(sizes,params[6],getattr(manager,'img_stitch_mode',0))
        return tuple(max(1,int(value*scale)) for value,scale in zip(resolution,params[4]))

    def _write_output(self,entry,temporary,name,image,source_path,preview_size):
        (temporary/name).parent.mkdir(parents=True,exist_ok=True)
        with open(temporary/name,'wb') as stream:
            save_cache_image(image,stream,Path(name).suffix.lstrip('.'),jpeg_quality=entry.get('jpeg_quality',100),png_level=entry.get('png_level',1))
        pixel_cache=getattr(self,'pixel_cache',None)
        if pixel_cache is not None:
            pixel_cache.put_header(str(entry['directory']/name),image.size,image.mode,owner=source_path)
        if preview_size is not None and pixel_cache is not None:
            source=image
            if image.mode not in ('RGB','RGBA'):
                source=image.convert('RGBA' if image.mode=='LA' or 'transparency' in image.info else 'RGB')
            try:
                preview=source.resize(preview_size,Image.BICUBIC)
                pixel_cache.put(('preview',str(entry['directory']/name),preview_size,int(Image.BICUBIC)),
                    preview,owner=source_path,priority=True)
            finally:
                if source is not image:source.close()

    def _image_priority(self,owner,batch):
        # Do not take the cache lock under the scheduler/budget locks.
        window=self.windows.get(owner)
        if window is None:
            return float('inf')
        focus = self.video_focus if owner == 'video' else None
        if focus is not None and focus[0] == window[0]:
            offset = batch - focus[1]
            behind = offset * focus[2] < 0
            return abs(offset) + (window[1][1] - window[1][0] + 1 if behind else 0)
        return abs(batch - window[2])

    def _process_one(self,manager,path,name,index,size,entry,temporary,preview_size,owner,epoch,batch,stale):
        getattr(manager,'_export_checkpoint',lambda:None)()
        from .custom_func.main import main,algorithm_context
        previous=tuple(getattr(state,key,None) for key in ('registry','preview','session','sequence_context'))
        state.registry=manager._custom_algorithm_registry;state.session=manager._custom_algorithm_session
        state.preview=True;state.sequence_context=(owner,epoch,batch)
        images=[];outputs=[]
        try:
            with ExitStack() as resources:
                with algorithm_context(index):
                    resources.enter_context(self.budget.acquire(size,stale,order=lambda:self._image_priority(owner,batch),
                        units=1/max(1,len(processing_indices(manager._custom_algorithm_registry,manager.layout_params))*len(entry.get('input_paths',(path,))))))
                    with self.lock:self.peak_active=max(self.peak_active,self.budget.active)
                    with Image.open(path) as image:images.append(image.convert('RGB'))
                    outputs=main(images,'',algorithm_type=index)
                if stale():raise CancelledError()
                self._write_output(entry,temporary,name,outputs[0],path,preview_size)
        finally:
            for image in {id(image):image for image in images+outputs if isinstance(image,Image.Image)}.values():image.close()
            state.registry,state.preview,state.session,state.sequence_context=previous

    def snapshot(self):
        model=self.budget.model_snapshot()
        with self.lock:
            return dict(hits=self.hits,misses=self.misses,active=self.budget.active,
                limit=self.budget.limit,bytes=sum(e.get('bytes',0) for e in self.entries.values()),
                stages=dict(self.budget.active_by_stage),stage_seconds=dict(self.budget.service),stage_model=model,
                service={str(k):sum(v)/len(v) for k,v in self.history.items() if v},dependencies=self.scheduler.snapshot())

    def close(self):
        with self.lock:
            if self.closed:return
            self.closed=True;self.windows.clear()
        with self.budget.condition:self.budget.condition.notify_all()
        self.scheduler.shutdown()
        self.cleanup_pool.shutdown(wait=False,cancel_futures=True)
        if self.mosaic_stage is not None:self.mosaic_stage.close()
        if self._owns_pool:
            self.pool.shutdown(wait=False,cancel_futures=True)
            self.image_pool.shutdown(wait=False,cancel_futures=True)
        # Never wait for image processing or disk deletion on the GUI thread.
        # This executor is joined by Python at normal process exit, so closing
        # the window does not abandon the work tree while writers still run.
        cleanup=ThreadPoolExecutor(1,thread_name_prefix='custom-cache-cleanup')
        self.cleanup_future=cleanup.submit(self._finish_close)
        cleanup.shutdown(wait=False)

    def _finish_close(self):
        self.scheduler.shutdown(wait_for_tasks=True)
        if not self._owns_pool:
            # A shared executor stays alive for other pages. Drain this page's
            # kernels before deleting its private files, including failed batches.
            with self.lock:pending=[entry['future'] for entry in self.entries.values()]
            wait(pending)
        self.cleanup_pool.shutdown(wait=True,cancel_futures=True)
        if self._owns_pool:
            self.pool.shutdown(wait=True,cancel_futures=True)
            self.image_pool.shutdown(wait=True,cancel_futures=True)
        if self.mosaic_stage is not None:
            self.mosaic_stage.pool.shutdown(wait=True,cancel_futures=True)
        with self.readers:
            while any(entry['pins'] for entry in self.entries.values()):
                self.readers.wait()
        self._prune()
        # Retire prior-run artifacts too; all current writers/readers are gone.
        with self._init_lock:
            try:paths=list(self.directory.iterdir())
            except FileNotFoundError:paths=[]
            for path in paths:
                if path.is_dir() and path.name.startswith(('result_','tmp_')):self._remove(path)
        for attempt in range(4):
            with self.lock:pending=bool(self._pending_deletions or self._retired_entries)
            if not pending:break
            time.sleep(.05*(attempt+1))
            self._prune()
        remove_empty_work(self.directory)
