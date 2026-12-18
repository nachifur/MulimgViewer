"""Image and video exports, from render snapshots to background save jobs."""
import copy
import os
import math
import hashlib
import shutil
import subprocess
import threading
import uuid
from PIL import Image
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from dataclasses import dataclass
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryFile
from typing import Optional

from .cache_layout import MediaLayout, create_task, task_directory, open_rendered_canvas, page_name, save_cache_image, source_names, write_source_catalog
from .custom_func.contract import display_grid, display_indices, original_index, processing_indices
from .custom_pipeline import CustomPipeline, WorkBudget, current_only
from .image_encoding import (
    JPG,
    PNG,
    cache_extension,
    cache_png_level,
    ffmpeg_jpeg_args,
    jpeg_quality,
    lossless_export,
    manager_cache_format,
)
from .pipeline_executor import ImageWorkers
from .render_layout import gap_pair
from .video_decoder import DecoderBank, av
from .video_source import frame_filename, page_segments, resolve_video_tools


# Page rendering and output files
def source_slot(manager, grid=0):
    """Painted cell -> raw source slot, including repeated algorithm panes."""
    mapping=getattr(manager,'xy_grids_id_list',())
    variants=getattr(manager,'_status_source_slots',None)
    if not mapping:return 0 if getattr(manager,'flist',()) else None
    if not 0<=grid<len(mapping):return None
    slot=int(mapping[grid])
    if variants is not None:
        if not 0<=slot<len(variants):return None
        slot=variants[slot]
    return slot if 0<=slot<len(manager.flist) else None


def parallel_selection(manager):
    if getattr(manager,'parallel_to_sequential',False):return False
    mode=getattr(manager,'_cache_input_mode','')
    if mode:return mode in ('Parallel auto','Parallel manual')
    return getattr(manager,'type',None) in (0,1)


def selection_slots(manager, slot=0):
    """Only parallel auto/manual inputs select across sources, by position."""
    paths=list(manager.flist)
    if slot is None or not 0<=slot<len(paths):return []
    if not parallel_selection(manager):return [slot]
    groups={}
    for index,path in enumerate(paths):
        groups.setdefault(str(Path(path).parent.absolute()),[]).append(index)
    group=groups[str(Path(paths[slot]).parent.absolute())]
    offset=group.index(slot)
    return [items[offset] for items in groups.values() if offset<len(items)]


def _write_export_file(work,source,target,formats):
    checkpoint=getattr(work,'_export_checkpoint',lambda:None)
    cancelled=getattr(work,'_export_cancelled',lambda:False)
    checkpoint()
    target=Path(target).with_suffix('.png' if formats==PNG else '.jpg' if formats==JPG else '.pdf')
    target.parent.mkdir(parents=True,exist_ok=True)
    # Matching extensions still need the captured compression settings;
    # cached pixels remain reusable, but their encoded bytes may differ.
    with Image.open(source) as image:
        size=max(1024**2,image.width*image.height*16)
        budget=getattr(work,'_export_file_budget',None)
        with budget.acquire(size,cancelled) if budget is not None else nullcontext():
            # Once admitted this file is the current task. Finish and release
            # permits before the next checkpoint; pausing must not pin CPU lanes.
            if cancelled():raise CancelledError()
            # Keep the previous pick intact until the encoder has closed the
            # replacement. The encoder uses the suffix to choose its filename.
            temporary = target.with_name(f'.export-{uuid.uuid4().hex}{target.suffix}')
            try:
                work.ImgF.save_img_diff_format(temporary,image,formats,use_vector_titles=False)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    return target


def _write_export_files(work,jobs,formats):
    pool=getattr(work,'_export_writers',None)
    if pool is None:return [_write_export_file(work,source,target,formats) for source,target in jobs]
    futures=[pool.submit(_write_export_file,work,source,target,formats) for source,target in jobs]
    try:return [future.result() for future in futures]
    except BaseException:
        for future in futures:future.cancel()
        wait(futures)  # Drain readers before releasing cache leases or temp files.
        raise


def _save_selected(work,processed,paths,names,slots,base,raw,formats,moves):
    targets=_write_export_files(work,[(processed[index],base/MediaLayout.SELECT_IMAGES/names[index]) for index in slots],formats)
    if raw and work.layout_params[11] and not getattr(work,'video_mode',False):
        moves.extend((paths[index],target) for index,target in zip(slots,targets))


def _image_export_names(manager, paths):
    names = source_names(manager, paths, readable=True, deduplicate=False)
    counts = Counter(name.casefold() for name in names)
    reserved = set(counts)
    next_number = {}
    for index, (path, name) in enumerate(zip(paths, names)):
        if counts[name.casefold()] == 1:
            continue
        relative = Path(name)
        extension = Path(path).suffix[1:].lower()
        stem = f'{relative.stem}_{extension}'
        candidate = relative.with_name(stem + relative.suffix).as_posix()
        key = candidate.casefold()
        if key in reserved:
            number = next_number.get(key, 2)
            while True:
                candidate = relative.with_name(f'{stem}_{number:03d}{relative.suffix}').as_posix()
                number += 1
                if candidate.casefold() not in reserved:
                    break
            next_number[key] = number
        reserved.add(candidate.casefold())
        names[index] = candidate
    return names


def export_page(manager,root,output,memory=None,workers=1,defer_moves=False,selected_slots=None,progress=lambda value:None,cancelled=lambda:False,processing=None,write_catalog=True,image_names=None):
    """Process once, export each algorithm at output scale, compose from disk."""
    checkpoint=getattr(manager,'_export_checkpoint',lambda:None)
    report=progress
    def report_progress(value):
        checkpoint()
        report(value)
    checkpoint()
    params=copy.deepcopy(manager.layout_params)
    if getattr(manager,'video_mode',False):params[11]=False
    registry=manager._custom_algorithm_registry
    original=original_index(registry)
    indices=list(dict.fromkeys([original]+processing_indices(registry,params)))
    paths=list(manager.flist)
    if not paths:raise ValueError('No source images available for export')
    formats=params[35];bits=output+1
    if not manager.draw_points:bits &= ~4
    if not bits:
        report_progress(1.)
        return []
    root=Path(root)/('video' if getattr(manager,'video_mode',False) else 'image')
    root.mkdir(parents=True,exist_ok=True)
    if write_catalog:write_source_catalog(manager,root)
    names = image_names
    if names is None and bits & 6:
        if getattr(manager,'video_mode',False):
            names = source_names(manager, paths, readable=True)
        else:
            names = _image_export_names(manager, paths)
    slots=selection_slots(manager) if selected_slots is None else list(dict.fromkeys(selected_slots))
    if any(not 0<=i<len(paths) for i in slots):raise ValueError('Selection is outside the exported page')
    moves=[]
    visible=display_indices(registry,params)
    direct_composite=len(visible)==1 and tuple(display_grid(registry,params))==(1,1)
    layout=MediaLayout(root)
    with task_directory(getattr(manager, '_export_temp_root', None)) as directory:
        stage=processing if processing is not None else CustomPipeline(Path(directory)/'processing',
            workers=workers,pool=getattr(manager,'_export_image_pool',None))
        if processing is None:
            shared=getattr(manager,'_export_budget',None)
            if shared is not None:stage.budget=shared
            else:stage.configure(workers,memory,
                capacity=getattr(manager,'_export_capacity',None),reservation=getattr(manager,'_export_reservation',None))
        getattr(manager,'_export_set_budget',lambda budget:None)(stage.budget)
        stage.set_window('export','page',(manager.action_count,manager.action_count),manager.action_count)
        stage._prune()  # Retire the previous page before producing this page.
        try:
            with stage.prepare(manager,paths,manager.action_count,'export','page',cancelled=cancelled) as results:
                mosaics={};states={};reference=None
                for algorithm_number,index in enumerate(indices):
                    if cancelled():raise CancelledError()
                    report_progress(algorithm_number/max(1,len(indices)))
                    work=manager.video_stitch_snapshot()
                    work.layout_params=copy.deepcopy(params)
                    work.layout_params[38]=False
                    work.layout_params[32]=index is not None and index!=original
                    work.layout_params[37]=0 if index is None else index
                    work._custom_results=results
                    work._video_pixel_provider=None
                    work._video_lazy_frames=True
                    work._video_memory_budget=memory
                    work._export_file_budget=stage.budget
                    work.flist=paths
                    work.draw_points=copy.deepcopy(manager.draw_points)
                    if reference is not None:work.layout_params[6]=list(reference)
                    algorithm='original' if index is None else work.algorithm_output_name(index)
                    base=layout.algorithm(algorithm)
                    processed=results.get(index,paths)
                    raw=index==original or index is None
                    if bits&2:
                        _save_selected(work,processed,paths,names,slots,base,raw,formats,moves)
                        if not raw:
                            _write_export_files(work,[(source,layout.processed(algorithm)/relative)
                                for source,relative in zip(processed,names)],formats)
                    estimate=work.video_stitch_snapshot()
                    estimate.layout_params[4]=list(estimate.layout_params[5])
                    charge=stage.composition_bytes(paths,{index:processed},estimate) if bits&5 else 0
                    checkpoint()
                    with stage.budget.acquire(charge,cancelled,priority=1):
                        if not bits&5:
                            work.clear_cache()
                            continue
                        # Stitch initialization also supplies output-scale crop geometry.
                        cached_mosaic=getattr(manager,'_export_reused_mosaics',{}).get(index)
                        # A JPEG preview already baked compression artefacts into
                        # its titles. Render these again from source/processed
                        # tiles for final JPEG output; PNG mosaics remain reusable.
                        if formats==JPG and cached_mosaic is not None and Path(cached_mosaic[0]).suffix.lower() in ('.jpg','.jpeg'):
                            cached_mosaic=None
                        if bits&1 and cached_mosaic is not None:
                            work.stitch_img_init(1,copy.deepcopy(work.draw_points),flist=paths)
                            with open_rendered_canvas(cached_mosaic[0],cached_mosaic[1].get('_rendered_canvas_size')) as image:work.img=image.convert('RGBA')
                            work.pdf_title_layers=copy.deepcopy(cached_mosaic[1].get('pdf_title_layers',[]))
                        elif bits&1:
                            work.stitch_images(1,copy.deepcopy(work.draw_points),flist=paths)
                            if work.img is None:raise RuntimeError(f'{algorithm}: export stitch failed')
                        else:
                            work.stitch_img_init(1,copy.deepcopy(work.draw_points),flist=paths)
                        if reference is None:reference=work.img_resolution_origin
                        if bits&1:
                            target=layout.stitched(algorithm)/page_name(manager.action_count)
                            target.parent.mkdir(parents=True,exist_ok=True)
                            if cached_mosaic is not None and formats==PNG and Path(cached_mosaic[0]).suffix.lower()=='.png' and getattr(work,'png_compression_level',6)==1:shutil.copyfile(cached_mosaic[0],target)
                            else:work.ImgF.save_img_diff_format(target,work.img,formats)
                            private=target.with_suffix('.png' if formats==PNG else '.jpg' if formats==JPG else '.pdf')
                            if index in visible and not direct_composite:
                                create_task(directory)
                                private=Path(directory)/f'mosaic_{len(mosaics)}.png'
                                work.img.save(private,format='PNG',compress_level=1)
                            mosaics[index]=(private,work.img.size)
                            states[index]=copy.deepcopy(work.pdf_title_layers)
                        if bits&4 and work.draw_points:
                            work.crop_points_process(copy.deepcopy(work.draw_points),img_mode=1)
                            for number,(image,relative) in enumerate(zip(work.img_list,names)):
                                if number in getattr(work,'_blank_img_ids',()):continue
                                tile=work.img_preprocessing(image,rowcol=work.get_img_row_col(number))
                                try:
                                    # Local tile coordinates: mosaic offsets must not
                                    # shift the rectangles on individually saved images.
                                    boxed=work.ImgF.draw_rectangle(tile,[[0,0]],work.crop_points,
                                        work.layout_params[9],line_width=work.layout_params[10][0],single_box=True)
                                    try:
                                        target=base/'origin_img_with_box'/relative
                                        target.parent.mkdir(parents=True,exist_ok=True)
                                        work.ImgF.save_img_diff_format(target,boxed,formats,use_vector_titles=False)
                                    finally:boxed.close()
                                    for crop_id,crop in enumerate(work.magnifier_preprocessing(tile,img_mode=1,id=number)):
                                        try:
                                            target=base/'magnifier_images'/Path(relative).parent/f'{crop_id+1:03d}_{Path(relative).name}'
                                            target.parent.mkdir(parents=True,exist_ok=True)
                                            work.ImgF.save_img_diff_format(target,crop,formats,use_vector_titles=False)
                                        finally:crop.close()
                                finally:tile.close()
                        work.clear_cache()
                if bits&1 and not direct_composite:
                    width=max(mosaics[i][1][0] for i in (visible or [original]))
                    height=max(mosaics[i][1][1] for i in (visible or [original]))
                    rows,cols=display_grid(registry,params)
                    gap_x,gap_y=gap_pair(params[3], 'func')
                    canvas_width=width*cols+gap_x*(cols-1)
                    canvas_height=height*rows+gap_y*(rows-1)
                    charge=(canvas_width*canvas_height+width*height)*8
                else:charge=0
                checkpoint()
                with stage.budget.acquire(charge,cancelled,priority=2):
                    if bits&1 and direct_composite:
                        source=mosaics[visible[0]][0]
                        target=(layout.composed/page_name(manager.action_count)).with_suffix(source.suffix)
                        target.parent.mkdir(parents=True,exist_ok=True)
                        shutil.copyfile(source,target)
                    elif bits&1:
                        if memory is not None and charge>memory:raise MemoryError('Export canvas exceeds the memory budget')
                        canvas=Image.new('RGBA',(canvas_width,canvas_height),tuple(manager.gap_color))
                        titles=[]
                        for slot,index in enumerate(visible):
                            row,col=(slot%rows,slot//rows) if (params[32] or params[38]) and params[40] else divmod(slot,cols)
                            x,y=col*(width+gap_x),row*(height+gap_y)
                            with open_rendered_canvas(*mosaics[index]) as image:canvas.paste(image,(x,y))
                            for title in states[index]:
                                title=copy.deepcopy(title);title['x']+=x;title['y']+=y;titles.append(title)
                        manager.pdf_title_layers=titles
                        target=layout.composed/page_name(manager.action_count)
                        target.parent.mkdir(parents=True,exist_ok=True)
                        manager.ImgF.save_img_diff_format(target,canvas,formats)
                        canvas.close()
                if cancelled():raise CancelledError()
                if not defer_moves:
                    _finish_moves(moves)
                report_progress(1.)
        finally:
            if processing is None:
                _close_export_processing(stage)
    return moves


def _close_export_processing(stage):
    stage.close()
    if stage._owns_pool:stage.pool.shutdown(wait=True)
    stage.cleanup_future.result()


def _finish_moves(moves):
    outputs = {}
    originals = {}
    for source, target in moves:
        source_path = Path(source)
        original = source_path.resolve()
        destination = Path(target).resolve()
        if not destination.is_file() or destination.stat().st_size == 0:
            raise ValueError(f'Cannot move source images: missing or empty export {target}')
        if destination in outputs and outputs[destination] != original:
            raise ValueError(f'Cannot move source images: multiple sources share export {target}')
        outputs[destination] = original
        originals[source_path] = original
    for source, original in originals.items():
        if original not in outputs and source.is_file():
            source.unlink()


def export_selection(manager, output, boxes, bulk, painted, grid):
    if output == 3 and not boxes:
        raise ValueError('Skipped: no magnification boxes')
    pages = range(manager.max_action_num) if bulk else [manager.action_count]
    if not pages:
        raise ValueError('Skipped: no pages to save')
    if not bulk and painted != manager.action_count:
        raise ValueError('Wait for the requested page before selecting images')
    clicked = source_slot(manager, grid)
    if not bulk and (output + 1) & 2 and clicked is None:
        raise ValueError('Select a source image before saving')
    return pages, clicked


def _set_image_export_paths(manager, work, page):
    if page == manager.action_count and manager.flist:
        work.flist = list(manager.flist)
        work._flist_groups = copy.deepcopy(manager._flist_groups)
    else:
        work.get_flist()


def _plan_image_export_names(manager, pages, checkpoint, cancelled):
    # Use all pages, including completed ones, to keep resumed names stable.
    work = copy.copy(manager)
    paths = []
    offsets = [0]
    for page in pages:
        checkpoint()
        if cancelled():
            raise CancelledError()
        work.set_action_count(page)
        _set_image_export_paths(manager, work, page)
        paths.extend(work.flist)
        offsets.append(len(paths))
    names = _image_export_names(manager, paths)
    return [names[start:end] for start, end in zip(offsets, offsets[1:])]


def execute_export(manager, job_config, root, output, *, pages, bulk, clicked, boxes, save_format,
                   decoder, cancelled, checkpoint, progress, resume=None, reuse=None, isolate_video=False):
    """Run a snapshot export without reading controls or posting GUI events."""
    completed=min(len(pages),max(0,int(resume.get('completed',0)))) if resume is not None else 0
    moves=list(resume.get('moves',())) if resume is not None and not job_config.video_mode else []
    with ExitStack() as resources:
        source=manager;manager=source.video_stitch_snapshot()
        temp_root = getattr(manager, '_export_temp_root', None)
        manager.video_mode=bool(job_config.video_mode)
        if manager.video_mode:
            manager.layout_params[11]=False
            manager._cache_original_paths=list(getattr(job_config,'real_video_path',
                getattr(manager,'_cache_original_paths',())))
        manager.flist=list(getattr(source,'flist',()))
        manager._flist_groups=copy.deepcopy(getattr(source,'_flist_groups',None))
        bits = output + 1
        named_images = not manager.video_mode and (bits & 2 or (boxes and bits & 4))
        image_names = _plan_image_export_names(manager, pages, checkpoint, cancelled) if named_images else None
        manager._export_checkpoint=checkpoint
        manager._export_writers=resources.enter_context(ThreadPoolExecutor(
            max(1,int(job_config.thread)),thread_name_prefix='export-file'))
        manager._export_cancelled=cancelled
        # All ready kernels (decode/process/stitch/compose/file encoding) borrow
        # the same permits. Coordinators never hold a permit while awaiting children.
        budget=WorkBudget()
        budget.configure(job_config.thread,job_config.memory_budget,
            capacity=getattr(manager,'_export_capacity',None),reservation=getattr(manager,'_export_reservation',None))
        manager._export_budget=budget
        getattr(manager,'_export_set_budget',lambda value:None)(budget)
        manager._export_image_pool=ImageWorkers(job_config.thread,thread_name_prefix='export-process')
        resources.callback(manager._export_image_pool.shutdown,wait=True,cancel_futures=True)
        page_workers=min(max(1,int(job_config.thread)),len(pages)) if bulk else 1
        if current_only(manager):page_workers=1  # Stateful plugins require page order.
        renderers=resources.enter_context(ThreadPoolExecutor(page_workers,thread_name_prefix='export-page'))
        decoders=resources.enter_context(ThreadPoolExecutor(max(1,int(job_config.thread)),thread_name_prefix='export-decode'))
        processing=None
        if page_workers==1:
            directory=resources.enter_context(task_directory(temp_root))
            processing=CustomPipeline(Path(directory)/'processing',pool=manager._export_image_pool)
            processing.budget=budget
            resources.callback(_close_export_processing,processing)
        pending=[]
        def commit():
            number,_page,future,leases=pending.pop(0)
            try:
                moves.extend(future.result())
                if resume is not None:resume.update(completed=number+1,moves=list(moves))
                progress((number+1)/max(1,len(pages)))
            finally:leases.close()

        def render(work,slots,number):
            try:
                return export_page(work,root,output,job_config.memory_budget,job_config.thread,
                    defer_moves=True,selected_slots=slots,cancelled=cancelled,processing=processing,
                    write_catalog=number==completed, image_names=None if image_names is None else image_names[number])
            finally:work.clear_cache()

        def decode(path,first,last,vid,config):
            checkpoint()
            # Do not hold export permits while waiting for a playback worker.
            prepare = getattr(decoder, 'prepare_cache', None)
            if prepare is not None:
                prepare(vid, first, last)
            # Codec reference frames and one decoded output, in addition to the
            # separately reserved resident decoder cache. Never queue pixels.
            charge=getattr(decoder,'working_bytes',lambda path:64*1024**2)(path)
            with budget.acquire(charge,cancelled):
                decoder._save_frame(path,first,last,vid,config=config)

        try:
            for number,page in enumerate(pages):
                if number<completed:continue
                checkpoint()
                if cancelled():raise CancelledError()
                if len(pending)>=page_workers:commit()
                work=manager.video_stitch_snapshot()
                work.set_action_count(page)
                work.layout_params[35]=save_format
                work.draw_points=copy.deepcopy(boxes)
                work.show_box=bool(work.layout_params[14])
                if job_config.video_mode:
                    cfg=job_config
                    spans=page_segments(cfg.video_num_list,cfg.count_per_action,page,cfg.parallel_to_sequential)
                    work.flist=[str(Path(cfg.video_path[vid])/decoder._filename_converter(index,vid,cfg))
                                for vid,first,stop in spans for index in range(first,stop)]
                else:
                    _set_image_export_paths(manager, work, page)
                slots=list(range(len(work.flist))) if bulk else selection_slots(work,clicked)
                leases=ExitStack()
                try:
                    cached=leases.enter_context(reuse(work,list(work.flist),page) if reuse else nullcontext({}))
                    work._export_reused_results={i:value for i,value in cached.items() if i!='_mosaics'}
                    work._export_reused_mosaics=cached.get('_mosaics',{})
                    if job_config.video_mode and (isolate_video or not all(Path(p).is_file() for p in work.flist)):
                        raw=leases.enter_context(task_directory(temp_root))
                        create_task(raw)
                        config=copy.copy(job_config)
                        config.video_path=[str(Path(raw)/f'source_{i+1:03d}') for i in range(len(config.real_video_path))]
                        for vid,_,_ in spans:Path(config.video_path[vid]).mkdir(parents=True,exist_ok=True)
                        jobs=[decoders.submit(decode,config.real_video_path[vid],first,stop-1,vid,config)
                              for vid,first,stop in spans]
                        try:
                            for job in jobs:job.result()
                        finally:
                            for job in jobs:job.cancel()
                            wait(jobs)  # Readers finish before private frame directories disappear.
                        work.flist=[str(Path(config.video_path[vid])/decoder._filename_converter(index,vid,config))
                                    for vid,first,stop in spans for index in range(first,stop)]
                        work.path_list=list(config.video_path)
                        work._status_source_index=None
                        work._cache_original_paths=list(config.real_video_path)
                    pending.append((number,page,renderers.submit(render,work,slots,number),leases))
                except BaseException:
                    leases.close();work.clear_cache();raise
            while pending:commit()
        except BaseException:
            # Drain every reader before releasing leases or temporary directories.
            for _,_,future,_ in pending:future.cancel()
            wait([item[2] for item in pending])
            for _,_,_,leases in pending:leases.close()
            raise
    checkpoint()
    if cancelled():raise CancelledError()
    if not job_config.video_mode:_finish_moves(moves)


# Background export and private video decoding
class ExportControl:
    """Cooperative pause: running kernels finish, queued work waits without GUI locks."""
    def __init__(self,cancel):
        self.cancel=cancel;self.ready=threading.Event();self.ready.set()
        self.lock=threading.Lock();self.paused=False;self.acknowledged=False;self.on_paused=None
        self.working_threads={};self.waiting_threads=set();self.work_budget=None

    @contextmanager
    def working(self):
        thread=threading.get_ident()
        with self.lock:self.working_threads[thread]=self.working_threads.get(thread,0)+1
        try:yield
        finally:
            with self.lock:
                depth=self.working_threads[thread]-1
                if depth:self.working_threads[thread]=depth
                else:self.working_threads.pop(thread,None)

    def set_budget(self,budget):
        with self.lock:self.work_budget=budget

    def active_count(self):
        with self.lock:
            count=len(set(self.working_threads)-self.waiting_threads)
            budget=self.work_budget
            waiting=set(self.waiting_threads)
        if budget is not None:
            with budget.condition:count+=budget.active-len(budget.active_threads & waiting)
        return count

    def toggle(self):
        with self.lock:
            self.paused=not self.paused;self.acknowledged=False
            if self.paused:self.ready.clear()
            else:self.ready.set()
            return self.paused

    def checkpoint(self):
        thread=threading.get_ident()
        try:
            while True:
                if self.cancel.is_set():raise CancelledError()
                notify=None
                with self.lock:
                    if not self.paused:break
                    self.waiting_threads.add(thread)
                    if not self.acknowledged:
                        self.acknowledged=True;notify=self.on_paused
                if notify is not None:notify()
                self.ready.wait(.1)
        finally:
            with self.lock:self.waiting_threads.discard(thread)


class ExportDecoder:
    def __init__(self,cancelled,cache=None,decoder_budget=0,checkpoint=lambda:None,working=nullcontext):
        self.cancelled,self.cache=cancelled,cache
        self.checkpoint=checkpoint
        self.working=working
        self.bank=DecoderBank(decoder_budget)
        self.dimensions={}
        self.source_versions = {}
        self.prepare_cache = None

    def working_bytes(self,path):
        key=str(path)
        if key not in self.dimensions and av is not None:
            try:
                with av.open(key, metadata_errors='replace') as container:
                    codec=container.streams.video[0].codec_context
                    self.dimensions[key]=int(codec.width)*int(codec.height)
            except (OSError,ValueError,IndexError):pass
        return max(8*1024**2,self.dimensions.get(key,1920*1080)*40)

    def close(self):
        self.bank.close()
        self.dimensions.clear()

    def _decode_native(self,path,first,last,video,config):
        if not self.bank.available or str(path) in self.bank.disabled:return False
        try:
            if str(path) not in self.dimensions:
                with av.open(str(path), metadata_errors='replace') as container:
                    codec=container.streams.video[0].codec_context
                    pixels=int(codec.width)*int(codec.height)
                if pixels<=0:return False
                self.dimensions[str(path)]=pixels
            step=max(1,int(config.skip_frames)+1)
            count=0
            with self.bank.lease(path,config.video_fps_list[video],False,self.dimensions[str(path)]) as decoder:
                frames=decoder.frames(first*step,last*step,step,self.cancelled,buffer_images=True)
                try:
                    for physical,image in frames:
                        try:
                            self.checkpoint()
                            if self.cancelled():raise CancelledError()
                            target=Path(config.video_path[video])/self._filename_converter(physical//step,video,config)
                            save_cache_image(image,target,cache_extension(config),jpeg_quality=jpeg_quality(config),
                                             png_level=cache_png_level(config))
                            count+=1
                        finally:image.close()
                finally:frames.close()
            if self.cancelled():raise CancelledError()
            if count!=last-first+1:raise RuntimeError('Incomplete export frame range')
            return True
        except (OSError,ValueError,RuntimeError,IndexError,TypeError,AttributeError):
            # Unsupported streams/transforms retain the exact FFmpeg fallback.
            self.bank.disabled.add(str(path))
            self.bank.trim(set(self.bank.sessions)-{str(path)})
            return False

    @staticmethod
    def _filename_converter(index,video,config):
        return frame_filename(index,config.video_fps_list[video],config.skip_frames+1,cache_extension(config))

    def _save_frame(self,path,first,last,video,config=None):
        with self.working():return self._save_frame_impl(path,first,last,video,config)

    def _save_frame_impl(self,path,first,last,video,config=None):
        # Exact ordinal selection for VFR too. Output stops once this page is
        # complete; no shared playback session or mutable cache directory.
        if self.cancelled():raise CancelledError()
        self.checkpoint()
        folder=Path(config.video_path[video])
        if self.cache is None:
            self._decode_range(path, first, last, video, config)
            return
        # Preserve individually edited, materialized frames in mixed windows.
        # A missing neighbor may require decoding from the source video.
        missing = None
        for index in range(first, last + 1):
            destination = folder / self._filename_converter(index, video, config)
            if self.cache(index, video, destination):
                if missing is not None:
                    self._decode_range(path, missing, index - 1, video, config)
                    missing = None
            elif missing is None:
                missing = index
        if missing is not None:
            self._decode_range(path, missing, last, video, config)

    def _decode_range(self, path, first, last, video, config):
        if self.cancelled():raise CancelledError()
        expected = self.source_versions.get(str(path))
        if expected is not None:
            from .deferred_frames import require_source_version
            require_source_version(path, expected)
        folder = Path(config.video_path[video])
        if self._decode_native(path,first,last,video,config):return
        tools,env=resolve_video_tools()
        step=config.skip_frames+1
        extension=cache_extension(config)
        pattern=folder/f'export_%09d.{extension}'
        expression=f'between(n,{first*step},{last*step})*not(mod(n,{step}))'
        command=[tools['ffmpeg'],'-nostdin','-hide_banner','-loglevel','error','-threads','1',
            '-i',str(path),'-vf',f'select={expression.replace(chr(44),chr(92)+chr(44))}',
            '-fps_mode','passthrough','-threads','1','-frames:v',str(last-first+1),'-start_number',str(first),
            *(['-c:v','png','-pix_fmt','rgb24','-compression_level',str(cache_png_level(config))] if extension=='png' else ffmpeg_jpeg_args(config)),str(pattern)]
        flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
        with TemporaryFile() as errors:
            process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=errors,env=env,creationflags=flags)
            try:
                while True:
                    try:code=process.wait(timeout=.1);break
                    except subprocess.TimeoutExpired:
                        if self.cancelled():raise CancelledError()
                if code:
                    errors.seek(0);raise RuntimeError(errors.read().decode('utf-8',errors='replace')[-2000:])
            finally:
                if process.poll() is None:process.kill();process.wait()
        for index in range(first,last+1):
            (folder/f'export_{index:09d}.{extension}').replace(folder/self._filename_converter(index,video,config))


def _input_stamp(manager,config,checkpoint):
    """Check input versions on the worker before resuming, using bounded metadata."""
    if config.video_mode:paths=iter(config.real_video_path)
    elif manager.type==3:paths=iter(manager.path_list)
    elif manager.type in (0,1) and manager.parallel_to_sequential:
        paths=(Path(folder)/name for folder,names in zip(manager.path_list,manager.name_list) for name in names)
    else:paths=(Path(folder)/name for folder in manager.path_list for name in manager.name_list)
    digest=hashlib.sha256()
    for path in paths:
        checkpoint();path=Path(path)
        try:
            info=path.stat();version=(info.st_size,info.st_mtime_ns)
        except OSError:version=None
        digest.update(repr((str(path.absolute()),version)).encode('utf-8'))
    return digest.hexdigest()


EXPORT_SETTINGS = (
    'auto_save_all', 'move_file', 'output_scale', 'magnifier_out_scale',
    'save_format', 'save_quality', 'cache_save_format', 'png_compression', 'pdf_compression',
)


@dataclass(frozen=True)
class ExportPresentation:
    batch: int
    files: tuple
    groups: object
    source_slots: object


@dataclass(frozen=True)
class ExportRequest:
    settings: dict
    directory: str
    mode: int
    boxes: list
    grid: int
    painted_page: int
    selection_only: bool = False
    presentation: Optional[ExportPresentation] = None


def prepare_export(session, settings, boxes, control, presentation=None):
    """Freeze source identity, encoding and resource limits before queuing an export."""
    manager=session.manager.video_stitch_snapshot()
    # Private export metadata carries the batch directory into the snapshot.
    manager._export_temp_root = session.image_pipeline.cache_root  # skipcq: PYL-W0212
    # Rendering snapshots deliberately drop pixel and painted source state.
    # Export must retain the displayed cell -> original source mapping.
    manager._export_checkpoint=control.checkpoint
    manager._export_working=control.working
    manager._export_set_budget=control.set_budget
    manager.flist=list(getattr(session.manager,'flist',()))
    manager._flist_groups=copy.deepcopy(getattr(session.manager,'_flist_groups',None))
    manager._status_source_slots=copy.deepcopy(getattr(session.manager,'_status_source_slots',None))
    if presentation is not None:
        manager.set_action_count(presentation.batch)
        manager.flist = list(presentation.files)
        manager._flist_groups = copy.deepcopy(presentation.groups)
        manager._status_source_slots = copy.deepcopy(presentation.source_slots)
    params = manager.layout_params
    for index, name in ((5, 'output_scale'), (31, 'magnifier_out_scale')):
        pair = [float(value) for value in settings[name].split(',')]
        if len(pair) != 2 or not all(math.isfinite(value) for value in pair):
            raise ValueError(f'Invalid {name}')
        params[index] = pair
    viewer_format = params[35] = settings['save_format']
    if len(params) < 43:
        params.extend([None] * (43 - len(params)))
    params[41] = settings['cache_save_format']
    quality = params[42] = settings['save_quality']
    params[11] = settings['move_file']
    manager.draw_points = copy.deepcopy(boxes)
    manager.png_compression_level = (1, 6, 9)[settings['png_compression']]
    manager.pdf_compression = settings['pdf_compression']
    manager.cache_jpeg_quality = quality
    config=copy.copy(session.cfg)
    for name in ('video_path','real_video_path','video_fps_list','video_num_list'):
        setattr(config,name,list(getattr(config,name)))
    manager.video_mode=bool(config.video_mode)
    if config.video_mode:manager.layout_params[11]=False
    # Auto playback may already have chosen lossless PNG. Keep that raw
    # format for JPG picks instead of decoding a second set of JPEGs and
    # then recompressing them. The final encoder still uses viewer_format.
    if not (config.video_mode and params[41] == 2 and viewer_format == JPG
            and config.cache_save_format == PNG):
        config.cache_save_format = manager_cache_format(manager, viewer_format)
    manager.resolved_cache_format = config.cache_save_format
    config.save_quality=quality
    # Reserve a bounded quarter for independent codecs; rendering gets the rest.
    decoder_budget=max(0,int(config.memory_budget or 0)//4) if config.video_mode and av is not None else 0
    if config.memory_budget is not None:config.memory_budget-=decoder_budget
    config.thread=max(1,int(config.thread))
    if config.is_playing:config.thread=max(1,config.thread//4)  # Prioritize playback while it runs.
    vm=session.video_pipeline
    token=vm._window_token if vm else None
    if config.video_mode and getattr(vm, '_deferred', None) is not None:
        manager._export_deferred_page = lambda paths: vm._deferred.page(paths, token, vm._pixel_cache.get)
    def original(index, video):
        return Path(config.video_path[video]) / frame_filename(
            index, config.video_fps_list[video], config.skip_frames + 1, cache_extension(config))

    def prepare_cache(video, first, last):
        # A cache miss outside the active window belongs to the private export
        # decoder. Never grow the playback window for a bulk export.
        for index in range(first, last + 1):
            control.checkpoint()
            try:
                future = vm.request_original(original(index, video), (video, index), export=(config, token))
                if future is not None:
                    while not future.done():
                        control.checkpoint()
                        wait([future], timeout=.1)
                    future.result()
            except (CancelledError, OSError, RuntimeError, ValueError):
                # A seek, shutdown or failed cache write need not abort export.
                # The independent decoder checks the captured source version.
                control.checkpoint()

    def cached(index,video,target):
        if control.cancel.is_set():raise CancelledError()
        if vm is None or not vm.export_frame_current(config, token, video, index):return False
        try:
            physical = index * (config.skip_frames + 1)
            # Use the producer file lock to protect the captured frame.
            with vm._raw_io_lock(video, config).entry(physical):  # skipcq: PYL-W0212
                if not vm.export_frame_current(config, token, video, index):return False
                source=original(index, video)
                if lossless_export(manager,viewer_format):
                    with Image.open(source) as image:
                        if image.format!='PNG':return False
                # A private read-only link survives atomic playback eviction.
                # Custom code receives its own copy in case it edits the input.
                if manager.layout_params[32] or manager.layout_params[38]:
                    shutil.copyfile(source,target)
                else:
                    try:os.link(source,target)
                    except OSError:shutil.copyfile(source,target)
                if vm.export_frame_current(config, token, video, index):return True
                target.unlink(missing_ok=True)
        except OSError:pass
        return False
    processing=session.image_pipeline.processing
    # Managed video playback and export atomically share its downstream CPU/RAM permits.
    if config.is_playing and config.video_mode and processing.budget.reservation is not None:
        manager._export_capacity=processing.budget.capacity
        manager._export_reservation=processing.budget.reservation
    manager.cache_save_format = config.cache_save_format
    decoder = ExportDecoder(control.cancel.is_set, cached, decoder_budget, control.checkpoint, control.working)
    if config.video_mode and vm is not None:
        decoder.prepare_cache = prepare_cache
    if getattr(vm, '_deferred', None) is not None:
        with vm._cache_guard:
            decoder.source_versions = dict(vm._deferred_versions)
    return manager, config, decoder


@dataclass
class ExportSnapshot:
    manager: object
    config: object
    directory: str
    mode: int
    bulk: bool
    painted: int
    grid: int
    decoder: ExportDecoder
    control: ExportControl
    progress: object
    resume: dict
    reuse: object


def write_snapshot(job):
    from .viewer_backend import ViewerBackend
    manager = job.manager
    try:
        pages, clicked = export_selection(manager, job.mode, manager.draw_points,
                                          job.bulk, job.painted, job.grid)
    except ValueError as error:
        return 'Save: ' + str(error)
    ViewerBackend(manager, job.config).export(
        job.directory, job.mode, pages=pages, bulk=job.bulk, clicked=clicked, boxes=manager.draw_points,
        save_format=manager.layout_params[35], decoder=job.decoder, cancelled=job.control.cancel.is_set,
        checkpoint=job.control.checkpoint, progress=job.progress, resume=job.resume,
        reuse=job.reuse, isolate_video=True)
    return 'Save: success'


def start_session_export(session, request, control, deliver, *, prepared=None):
    """Submit a click-time snapshot. Notifications run on the worker thread."""
    settings, directory, mode = request.settings, request.directory, request.mode
    boxes, selected_grid = request.boxes, request.grid
    painted, selection_only = request.painted_page, request.selection_only
    control.on_paused=lambda:deliver('Save: paused')
    last=[-1]
    def progress(value):
        percent=min(99,int(value*100))
        if percent!=last[0]:last[0]=percent;deliver(f'Saving: {percent}%')
    manager, config, decoder = (prepared if prepared is not None else
                                prepare_export(session, settings, boxes, control, request.presentation))
    processing = session.processing
    bulk=bool(settings['auto_save_all'] and not selection_only)
    key=repr((settings,mode,boxes,str(directory),manager.layout_params,tuple(manager.gap_color),manager.img_alpha,
        manager._custom_algorithm_registry,manager.input_path,manager.type,manager.count_per_action,manager.max_action_num,
        tuple(config.real_video_path),tuple(config.video_num_list),config.skip_frames,manager.exif_cache_key,
        id(manager.name_list) if not config.video_mode else None))
    resume=session.export_resume
    if not bulk or resume is None or resume.get('key')!=key or resume.get('finished'):
        resume=dict(key=key,completed=0,moves=[],stamp=None,finished=False)
    session.export_resume=resume
    job = ExportSnapshot(manager, config, str(directory), 1 if selection_only else mode, bulk,
                         painted, selected_grid, decoder, control, progress, resume if bulk else None,
                         processing.lease_export_results)
    def run():
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
            if bulk:
                with control.working():stamp=_input_stamp(manager,config,control.checkpoint)
                if resume['stamp'] is not None and stamp!=resume['stamp']:
                    resume.update(completed=0,moves=[])
                resume['stamp']=stamp
            outcome = write_snapshot(job)
            if outcome == 'Save: success':
                resume['finished'] = True
        except CancelledError:outcome='Save: cancelled'
        except Exception as error:outcome=f'Save failed: {error}'
        try:decoder.close()
        except Exception as error:outcome=f'Save failed during cleanup: {error}'
        deliver(outcome,True)  # Re-enable Save only after file/codec handles are released.
    try:
        return session.submit_export(control, run)
    except BaseException:
        decoder.close()
        raise
