"""Visual index, page and source catalogues and spreadsheet export."""
import os
import re
import tempfile
from bisect import bisect_right
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from itertools import chain, islice
from pathlib import Path
from types import SimpleNamespace
from .data import input_mode_label, loaded_input_mode
from .image_encoding import manager_cache_format
from .status_bar import key
from .utils import local_file_destination, publish_local_file
from .video_source import frame_filename, page_count, page_segments


# Index data, visual order, and Excel export
def index_row_for_identifier(text, total):
    """Convert a one-based entry to a row in the current index view."""
    if not isinstance(text, str):
        raise ValueError('Invalid index entry')
    if total <= 0:
        return None
    text = text.strip()
    identifier = int(text) if len(text) <= 18 and re.fullmatch(r'[+-]?[0-9]+', text) else 1
    return min(total, max(1, identifier)) - 1


# Visual order and IDs
def visual_cells(outer, inner, vertical=(False,False)):
    """Invert renderer reshape_higher_dim, then visit global screen rows.

    Inner rows of adjacent outer groups interleave on screen; grouping source
    files first would assign the wrong IDs even when both flags are horizontal.
    """
    rows,cols=outer; subrows,subcols=inner
    for y in range(rows*subrows):
        for x in range(cols*subcols):
            oy,iy=divmod(y,subrows);ox,ix=divmod(x,subcols)
            group=ox*rows+oy if vertical[0] else oy*cols+ox
            item=ix*subrows+iy if vertical[1] else iy*subcols+ix
            yield y+1,x+1,group*(subrows*subcols)+item


INDEX_PANE_MINIMUM_DIP = 80
INDEX_CACHE_PROBE_LIMIT = 80
INDEX_CACHE_PROBE_INTERVAL_MS = 500
INDEX_COPY_ERROR = "Could not copy the path. Select it in the details field to copy manually."


def index_cache_present(path):
    """A frame may have been evicted between listing and probing it."""
    try:
        return Path(path).is_file()
    except OSError:
        return False


class VisualCatalogMixin:
    def _init_visual(self, manager, config):
        layout=getattr(manager,'layout_params',[])
        if len(layout)>25:
            outer,inner=tuple(layout[0]),tuple(layout[1])
            vertical=(bool(layout[24]),bool(layout[25]))
        else:
            outer=(1,len(self.paths) if not self.linear else 1)
            inner=(1,self.size);vertical=(False,False)
        self._visual_page = lru_cache(maxsize=2)(self._build_visual_page)
        self.cells=tuple(visual_cells(outer,inner,vertical))
        self.cell_algorithms={};self.cell_algorithm_indices={}
        self.algorithm_registry=getattr(manager,'_custom_algorithm_registry',()) or ()
        self.naming_manager=SimpleNamespace(path_list=tuple(manager.path_list),
            _status_source_index=getattr(manager,'_status_source_index',None),
            video_mode=self.video,_cache_original_paths=tuple(config.real_video_path) if self.video else (),
            cache_save_format=manager_cache_format(manager))
        self.algorithm_root=Path(getattr(manager,'_algorithm_cache_root',Path('cache_frames')/'algorithms')).absolute()
        self.algorithm_search=' '.join(str(v) for entry in self.algorithm_registry for v in entry[:2]).casefold()
        self.capacity=len(self.cells)
        if len(layout)>40 and (layout[32] or layout[38]):
            from .custom_func.contract import display_grid, display_indices
            original=self.cells
            registry=getattr(manager,'_custom_algorithm_registry',()) or ()
            rows,cols=display_grid(registry,layout)
            selected=display_indices(registry,layout)
            variants=len(selected);column_first=bool(layout[40])
            cells=[]
            for pane in range(variants):
                if column_first:row=pane%rows;col=pane//rows
                else:row,col=divmod(pane,cols)
                for y,x,slot in original:
                    cell=(y+row*outer[0]*inner[0],x+col*outer[1]*inner[1],slot)
                    cells.append(cell)
                    index=selected[pane]
                    self.cell_algorithms[cell]='Original' if index is None else registry[index][0]
                    self.cell_algorithm_indices[cell]=index
            self.cells=tuple(sorted(cells))
        self.cache_extension='png' if manager_cache_format(manager)==1 else 'jpeg'
        self.cache_paths=tuple(str(Path(p).absolute()) for p in getattr(config,'video_path',manager.path_list))
        # Visible item counts are piecewise constant. Store only stream-end
        # breakpoints, never an entry per page or frame of a long video.
        points={0,self.pages}
        if self.linear:
            points.add(self.prefix[-1]//self.size)
        else:
            for n in self.counts:
                q=(n-1)//self.size if self.video and n else n//self.size
                points.update((q,q+1))
        points=sorted(p for p in points if 0<=p<=self.pages)
        self.visual_ranges=[];self.visual_ends=[];total=0
        for first,last in zip(points,points[1:]):
            count=len(self._visual_page(first))
            if count:
                self.visual_ranges.append((first,last,count,total))
                total+=(last-first)*count
                self.visual_ends.append(total)
        self.visual_total=total

    def _build_visual_page(self, page):
        """Compute one page of file references; no stat, image load or decoding."""
        items=[]
        if self.video:
            for video,first,stop in page_segments(self.counts,self.size,page,self.serial):
                for frame in range(first,stop):
                    if len(items)>=self.capacity:break
                    original=str(Path(self.paths[video]).absolute())
                    path=str(Path(self.cache_paths[video])/frame_filename(frame,self.fps[video],self.step,self.cache_extension))
                    seconds=frame*self.step/self.fps[video] if self.fps[video]>0 else 0
                    items.append(dict(source=original,path=path,label=f'Video {video+1}',
                                      item=f'Frame {frame+1}/{self.counts[video]} | {seconds:.3f}s',
                                      video=video,frame=frame))
                if len(items)>=self.capacity:break
        else:
            if self.linear:
                offsets=range(page*self.size,min((page+1)*self.size,self.sources))
            else:
                offsets=(self.prefix[v]+i for v,n in enumerate(self.counts)
                         for i in range(page*self.size,min((page+1)*self.size,n)))
            for offset in offsets:
                if len(items)>=self.capacity:break
                folder,local,path=self._image(offset)
                items.append(dict(source=path,path=path,label=f'Folder {folder+1}',item=f'Image {local+1}',offset=offset))
        from .cache_layout import processed_names, MediaLayout
        from .custom_func.contract import specification
        names=processed_names(self.naming_manager,[item['path'] for item in items]) if self.cell_algorithms else ()
        visible=[]
        for y,x,slot in self.cells:
            if slot>=len(items):continue
            item=items[slot]
            algorithm=self.cell_algorithms.get((y,x,slot))
            if algorithm:
                index=self.cell_algorithm_indices[(y,x,slot)]
                spec=specification(self.algorithm_registry,index) if index is not None else {'identity':True}
                path=item['path'] if spec['identity'] else str(MediaLayout(self.algorithm_root.parent).processed(algorithm)/names[slot])
                item=dict(item,algorithm=algorithm,algorithm_path=self.algorithm_registry[index][1] if index is not None else '',
                    raw_path=item['path'],path=path,processed=not spec['identity'],item=item['item']+' | '+algorithm)
            visible.append((y,x,item))
        return visible

    def visual_entry(self, index):
        interval=bisect_right(self.visual_ends,index)
        first,_,count,base=self.visual_ranges[interval]
        page=first+(index-base)//count
        rank=(index-base)%count
        y,x,item=self._visual_page(page)[rank]
        return dict(item,id=index+1,page=page,row=y,column=x)

    def visual_row(self, index, *, entry=None):
        if entry is None:
            entry = self.visual_entry(index)
        return (str(index+1),str(entry['page']+1),entry['label'],entry['item'],entry['source'],
                f'Row {entry["row"]}, Col {entry["column"]}',entry['path'], 'Checking...' if self.video or entry.get('processed') else 'Original')

    def visual_page_start(self, page):
        for first,last,count,base in self.visual_ranges:
            if first<=page<last:return base+(page-first)*count
        return self.visual_total

    def _visible_video_pages(self, video, first, last):
        """Keep lazy page iteration bound to one video and its page limits."""
        for a,b,_,_ in self.visual_ranges:
            start,end=max(a,first),min(b,last+1)
            if start<end and any(entry['video']==video for _,_,entry in self._visual_page(start)):
                yield from range(start,end)

    def visual_search(self, text, stop, limit=10000):
        text=text.strip().casefold();matches=[]
        if not text:return [],False
        if text.startswith('page:'):
            try:page=int(text[5:])-1
            except ValueError:return [],False
            if not 0<=page<self.pages:return [],False
            first=self.visual_page_start(page);last=self.visual_page_start(page+1)
            return list(range(first,min(last,first+limit))),last-first>limit
        if text.startswith('id:'):
            try:index=int(text[3:])-1
            except ValueError:return [],False
            return ([index] if 0<=index<self.visual_total else []),False
        if self.video:
            # Timestamp + frame-in-second narrows full-path queries to a few
            # candidate ordinals, including fractional-FPS rounding.
            exact=re.search(r'(\d+(?:\.\d+)?)s_frame_\d+\.(?:jpeg|png)$',text)
            matched=set()
            for video in range(len(self.paths)):
                if stop():return [],False
                if exact:
                    filename=exact.group(0)
                    guess=round(float(exact.group(1))*self.fps[video]/self.step)
                    radius=max(2,int(self.fps[video]*.006/self.step)+2)
                    frames=[i for i in range(max(0,guess-radius),min(self.counts[video],guess+radius+1))
                            if (Path(frame_filename(i,self.fps[video],self.step)).stem+'.'+filename.rsplit('.',1)[-1]).casefold()==filename]
                    candidates=sorted({(self.prefix[video]+i)//self.size if self.serial else i//self.size for i in frames})
                    if candidates and not self.serial and any(i//self.size==(self.counts[video]-1)//self.size for i in frames):
                        first=candidates[0]
                        candidates=self._visible_video_pages(video,first,self.pages-1)
                else:
                    haystack=(' '.join(self.source_row(video))+' '+self.cache_paths[video]).casefold()
                    if text not in haystack and text not in self.algorithm_search:continue
                    first=self.prefix[video]//self.size if self.serial else 0
                    last=(self.prefix[video+1]-1)//self.size if self.serial else self.pages-1
                    candidates=self._visible_video_pages(video,first,last)
                for page in candidates:
                    if stop():return [],False
                    entries=self._visual_page(page)
                    base=self.visual_page_start(page)
                    for rank,(_,_,entry) in enumerate(entries):
                        if entry['video']!=video or (exact and entry['frame'] not in frames):continue
                        if exact and '/' not in text and '\\' not in text and Path(entry['path']).name.casefold()!=filename:continue
                        if exact and ('/' in text or '\\' in text):
                            query=os.path.normcase(os.path.normpath(str(Path(text).absolute()))).casefold()
                            paths=(entry['path'],entry.get('raw_path',''))
                            if not any(os.path.normcase(os.path.normpath(p)).casefold()==query for p in paths if p):continue
                        if not exact and text not in (' '.join(map(str,entry.values()))+' '+haystack).casefold():continue
                        matched.add(base+rank)
                    if len(matched)>=limit:return sorted(matched)[:limit],True
            return sorted(matched),False
        for index in range(self.visual_total):
            if stop():return [],False
            if text and text in ' '.join(self.visual_row(index)).casefold():
                matches.append(index)
                if len(matches)>=limit:return matches,True
        return matches,False


# Source and page catalog
class IndexCatalog(VisualCatalogMixin):
    columns = ('ID', 'Page(s)', 'Source', 'Image / frame', 'Original source', 'Visual position', 'Image / frame path', 'Cache state')

    def __init__(self, manager, config, parallel_sequential=False):
        self.video = bool(config.video_mode)
        self.kind = manager.type
        self.serial = bool(config.parallel_to_sequential if self.video else manager.parallel_to_sequential)
        layout = getattr(manager, 'layout_params', ())
        self.parallel_sequential = bool(layout[22] if len(layout) > 22 else parallel_sequential)
        self.linear = self.serial or (not self.video and self.kind in (2,3))
        self.size = max(1, int(manager.count_per_action))
        self.paths = tuple(config.real_video_path if self.video else manager.path_list)
        self.names = manager.name_list if not self.video else None
        self._row_cache = {}
        self.folder_ids = {}
        if not self.video and self.kind == 3:
            for path in self.paths:
                self.folder_ids.setdefault(key(Path(path).parent), len(self.folder_ids))
        self.step = max(1, int(config.skip_frames)+1)
        self.fps = tuple(config.video_fps_list)
        if self.video:
            self.counts = tuple(max(0, int(n)) for n in config.video_num_list)
        elif self.kind == 3:
            self.counts = (len(self.paths),)
        elif self.serial:
            self.counts = tuple(len(names) for names in self.names)
        else:
            self.counts = tuple(len(self.names) for _ in self.paths)
        self.prefix = [0]
        for count in self.counts:
            self.prefix.append(self.prefix[-1]+count)
        self.pages = page_count(self.counts, self.size, self.linear)
        self.sources = len(self.paths) if self.video else self.prefix[-1]
        self._init_visual(manager,config)
        self.input_mode = loaded_input_mode(manager, config)
        parallel = len(self.paths) > 1 if self.video else self.kind in (0, 1)
        self.order = ('parallel_to_sequential' if self.serial else
                      'parallel_sequential' if self.parallel_sequential else 'parallel') if parallel else 'sequential'

    def _image(self, offset):
        if self.kind == 3:
            return self.folder_ids[key(Path(self.paths[offset]).parent)], offset, str(Path(self.paths[offset]).absolute())
        folder = bisect_right(self.prefix, offset)-1
        local = offset-self.prefix[folder]
        names = self.names[folder] if self.serial else self.names
        return folder, local, str((Path(self.paths[folder])/str(names[local])).absolute())

    def source_row(self, offset):
        if self.video:
            count = self.counts[offset]
            first = self.prefix[offset]//self.size if self.serial else 0
            last = (self.prefix[offset+1]-1)//self.size if self.serial else self.pages-1
            fps = self.fps[offset]
            duration = (count-1)*self.step/fps if count and fps > 0 else 0
            return (str(offset+1), f'{first+1}-{last+1}' if count else '-',
                    f'Video {offset+1}', f'Frames 1-{count}' if count else 'No frames',
                    f'{Path(self.paths[offset]).absolute()} | 0-{duration:.3f}s | sample step {self.step}')
        folder, local, path = self._image(offset)
        page = offset//self.size if self.linear else local//self.size
        return (str(offset+1), str(page+1), f'Folder {folder+1}',
                f'Image {local+1}', path)

    def page_row(self, batch):
        if self.video:
            spans = page_segments(self.counts, self.size, batch, self.serial)
            return (str(batch+1), str(batch+1), '; '.join(f'Video {v+1}' for v,a,b in spans),
                    '; '.join(f'{a+1}-{b}' for v,a,b in spans),
                    '; '.join(f'{Path(self.paths[v]).absolute()} [{a*self.step/self.fps[v]:.3f}s]'
                              if self.fps[v] > 0 else str(self.paths[v]) for v,a,b in spans))
        if self.linear:
            offsets = range(batch*self.size, min((batch+1)*self.size, self.sources))
        else:
            offsets = (self.prefix[folder]+i for folder,count in enumerate(self.counts)
                       for i in range(batch*self.size, min((batch+1)*self.size,count)))
        items = [self._image(i) for i in offsets]
        return (str(batch+1), str(batch+1), '; '.join(dict.fromkeys(f'Folder {f+1}' for f,i,p in items)),
                '; '.join(str(i+1) for f,i,p in items), '; '.join(p for f,i,p in items))

    def rows(self, view):
        return self.visual_total if view == 2 else self.sources if view == 0 else self.pages

    def row(self, view, index):
        cache_key = (view,index)
        if cache_key not in self._row_cache:
            if len(self._row_cache) >= 128:
                self._row_cache.pop(next(iter(self._row_cache)))
            values = self.visual_row(index) if view == 2 else self.source_row(index) if view == 0 else self.page_row(index)
            self._row_cache[cache_key] = values + ('',)*(len(self.columns)-len(values))
        return self._row_cache[cache_key]

    def target(self, view, row):
        if view == 2:return self.visual_entry(row)['page']
        if view == 1:
            return row
        if self.video:
            return self.prefix[row]//self.size if self.serial else 0
        folder, local, path = self._image(row)
        return row//self.size if self.linear else local//self.size

    def jump_location(self, view, index):
        """Map a row in any index view to its page and visible cell rank."""
        page = self.target(view, index)
        first = self.visual_page_start(page)
        if view == 2:
            return page, index - first
        if view == 0:
            field = 'video' if self.video else 'offset'
            for candidate in range(first, self.visual_page_start(page + 1)):
                if self.visual_entry(candidate).get(field) == index:
                    return page, candidate - first
        return page, 0

    def locate_visual_row(self, page, rank):
        if not self.pages:
            return None
        page = max(0, min(page, self.pages - 1))
        first, last = self.visual_page_start(page), self.visual_page_start(page + 1)
        if first == last:
            return None
        return first + rank if 0 <= rank < last - first else first

    @staticmethod
    def search_view(text, view):
        return 2 if text.strip().casefold().startswith('id:') else view

    def summary_fields(self):
        return dict(mode='Video' if self.video else 'Image', input=input_mode_label(self.input_mode),
                    pages=self.pages, sources=self.sources, items=self.visual_total)

    def search(self, text, view, stop, limit=10000):
        if view == 2:return self.visual_search(text,stop,limit)
        text = text.strip().casefold()
        if not text:
            return [], False
        if text.startswith('page:'):
            try:
                page = int(text[5:])-1
            except ValueError:
                return [], False
            if not 0 <= page < self.pages:
                return [], False
            if view == 1:
                return [page], False
        matches = set()
        page_query = text.startswith('page:')
        for index in range(self.sources):
            if stop():
                return [], False
            row = self.source_row(index)
            if page_query:
                first = self.target(0,index)
                last = ((self.prefix[index+1]-1)//self.size if self.serial else self.pages-1) if self.video else first
                found = first <= page <= last
            else:
                found = text in ' '.join(row).casefold()
            if found:
                if view == 0:
                    matches.add(index)
                elif self.video:
                    first = self.target(0, index)
                    last = (self.prefix[index+1]-1)//self.size if self.serial else self.pages-1
                    matches.update(range(first, min(last+1, first+limit)))
                else:
                    matches.add(self.target(0,index))
            if len(matches) >= limit:
                return sorted(matches)[:limit], True
        return sorted(matches), False


# Columns shared by the virtual table and the Excel export.
VIEW_NAMES = ('Sources', 'Pages', 'Visual items')


@dataclass(frozen=True)
class IndexColumn:
    key: object
    label: str
    width: int


def view_columns(view, video):
    C = IndexColumn
    if view == 2:
        columns = [C(0,'Visual ID',94), C(1,'Page',65), C(2,'Video' if video else 'Folder',100),
                   C(3,'Frame / time' if video else 'Image',170),
                   C(4,'Original video' if video else 'Image path',330), C(5,'Position',115)]
        columns.append(C(6,'Frame path' if video else 'Image / cache path',340))
        columns.extend((C('algorithm','Algorithm',140),C('algorithm_path','Algorithm path',340)))
        columns.append(C(7,'Cache state' if video else 'File status',145))
        return tuple(columns)
    if view == 1:
        columns = [C(1,'Page',65), C(2,'Videos' if video else 'Folders',150),
                   C(3,'Frame ranges' if video else 'Image positions',200)]
        if video:
            columns.extend((C('page_times','Time ranges (s)',240), C('page_paths','Video paths',450)))
        else:
            columns.append(C(4,'Image paths',500))
        return tuple(columns)
    if video:
        return (C(0,'Video #',75), C(1,'Pages',95), C('frames','Frames',95),
                C('source_path','Video path',400), C('last_time','Last frame time (s)',145),
                C('step','Sample step',100))
    return (C(0,'Source #',75), C(1,'Page',65), C(2,'Folder',110),
            C(3,'Image',110), C(4,'Image path',500))


def view_row(model, view, index, raw=None, *, translate=None, entry=None):
    """Project canonical metadata without depending on the displayed column order."""
    if view == 2:
        if entry is None:
            entry = model.visual_entry(index)
        if raw is None:
            raw = model.visual_row(index, entry=entry)
    elif raw is None:
        raw = model.source_row(index) if view == 0 else model.page_row(index)
    spans = None
    result = []
    for column in view_columns(view,model.video):
        key = column.key
        if isinstance(key,int):
            value = raw[key]
            if key in (0,1) and str(value).isdigit():
                value = int(value)
            # Translate only generated display labels. Never translate a path
            # or search/export metadata, even when a filename is a message ID.
            elif translate and key == 2:
                name = 'Video' if model.video else 'Folder'
                value = value.replace(name + ' ', translate(name) + ' ')
            elif translate and key == 3 and view != 1:
                name = 'Frame' if model.video else 'Image'
                value = value.replace(name + ' ', translate(name) + ' ', 1)
            elif translate and key == 5:
                value = f'{translate("Row")} {entry["row"]}, {translate("Col")} {entry["column"]}'
        elif key in ('algorithm','algorithm_path'):
            value = entry.get(key, 'Original' if key == 'algorithm' else '')
            if translate and key == 'algorithm' and value == 'Original' and not entry.get('algorithm_path'):
                value = translate(value)
        elif key == 'frames':
            value = model.counts[index]
        elif key == 'source_path':
            value = str(Path(model.paths[index]).absolute())
        elif key == 'last_time':
            fps = model.fps[index]
            value = max(0,model.counts[index]-1)*model.step/fps if fps > 0 else 0
        elif key == 'step':
            value = model.step
        else:
            if spans is None:
                spans = page_segments(model.counts,model.size,index,model.serial)
            if key == 'page_paths':
                value = '; '.join(str(Path(model.paths[v]).absolute()) for v,a,b in spans)
            else:
                unknown = translate('Unknown') if translate else 'Unknown'
                value = '; '.join(f'{a*model.step/model.fps[v]:.3f}-{(b-1)*model.step/model.fps[v]:.3f}'
                                  if model.fps[v] > 0 else unknown for v,a,b in spans)
        result.append(value)
    return tuple(result)


def index_cache_status(virtual, state, *, unchecked='Checking...'):
    """Describe a known or unknown file check for the index and workbook."""
    if state is None:
        return unchecked
    if virtual:
        return 'Cached' if state else 'Virtual / not cached'
    return 'Exists' if state else 'Missing'


def index_display_cells(model, view, index, cache_state=None, *, translate=None, entry=None):
    if view == 2 and entry is None:
        entry = model.visual_entry(index)
    values = list(view_row(model, view, index, translate=translate, entry=entry))
    if view == 2:
        status = index_cache_status(model.video or entry.get('processed'), cache_state)
        values[-1] = translate(status) if translate else status
    return values


def index_display_entry(model, view, index, cache_state=None, *, translate=None, include_cells=True):
    """Return the same row detail and clipboard targets for every viewer."""
    translate = translate or (lambda text: text)
    entry = dict(source='', path='', page=model.target(view, index))
    if view == 2:
        entry = model.visual_entry(index)
        status = index_cache_status(model.video or entry.get('processed'), cache_state)
        details = [
            f'ID {entry["id"]} | {translate("Page")} {entry["page"]+1} | '
            f'{translate("Row")} {entry["row"]}, {translate("Col")} {entry["column"]} | {translate(status)}',
            f'{translate("Original source")}: {entry["source"]}',
            f'{translate("Image / frame path")}: {entry["path"]}',
        ]
        if entry.get('algorithm'):
            for label, key in (('Algorithm', 'algorithm'), ('Algorithm path', 'algorithm_path'),
                               ('Raw image / frame path', 'raw_path')):
                details.append(f'{translate(label)}: {entry.get(key, "")}')
        cells = index_display_cells(model, view, index, cache_state, translate=translate, entry=entry) if include_cells else None
    else:
        if view == 0:
            original = str(Path(model.paths[index]).absolute()) if model.video else str(model._image(index)[2])
            entry.update(source=original, path='' if model.video else original)
        values = view_row(model, view, index, translate=translate)
        details = [f'{translate(column.label)}: {value}'
                   for column, value in zip(view_columns(view, model.video), values)]
        cells = values if include_cells else None
    entry['details'] = '\n'.join(details)
    if cells is not None:
        entry['cells'] = cells
    return entry


def export_filename(view, video):
    return ('video' if video else 'image') + '_index_' + ('sources','pages','visual_items')[view] + '.xlsx'


# Excel export
EXCEL_ROWS = 1048576
MAX_TEXT_UNITS = 32000


def _text_parts(value):
    """Excel counts UTF-16 code units, not Python Unicode code points."""
    encoded = value.encode('utf-16-le')
    start = 0
    while start < len(encoded):
        end = min(len(encoded),start+MAX_TEXT_UNITS*2)
        if end < len(encoded) and 0xD800 <= int.from_bytes(encoded[end-2:end],'little') <= 0xDBFF:
            end -= 2
        yield encoded[start:end].decode('utf-16-le')
        start = end


def index_export_path(directory, name):
    return local_file_destination(directory, name, '.xlsx', 'Use the .xlsx extension for Excel export')


def write_index_xlsx(path, model, view, cancelled=lambda:False, cache_states=None,
                     sheet_rows=EXCEL_ROWS, *, overwrite=True):
    try:
        from xlsxwriter import Workbook
    except ImportError as error:
        raise RuntimeError('Excel export requires XlsxWriter. Install it with python -m pip install XlsxWriter') from error
    if not 2 <= sheet_rows <= EXCEL_ROWS:
        raise ValueError('Invalid Excel worksheet row limit')
    path = Path(path)
    if path.suffix.lower() != '.xlsx':
        raise ValueError('Use the .xlsx extension for Excel export')
    if not overwrite and path.exists():
        raise FileExistsError(path)
    columns = view_columns(view,model.video)

    @lru_cache(maxsize=16)
    def cached_files(directory):
        # One bounded directory snapshot avoids a stat for every virtual frame.
        try:
            with os.scandir(directory) as entries:
                files = list(islice(entries, 4097))
                if len(files) > 4096:
                    return None
                return {file.name for file in files if file.is_file()}
        except FileNotFoundError:
            return set()
        except OSError:
            return None

    def file_state(frame_path, virtual):
        if cache_states is not None:
            return cache_states.get(frame_path)
        path = Path(frame_path)
        if virtual:
            names = cached_files(path.parent)
            if names is not None:
                return path.name in names
        try:
            return path.is_file()
        except OSError:
            return None

    total = model.rows(view)
    with tempfile.TemporaryDirectory(prefix='.index_excel_',dir=path.parent) as work:
        temporary = Path(work)/'index.xlsx'
        with Workbook(str(temporary), {'constant_memory': True, 'strings_to_formulas': False,
                                      'strings_to_urls': False, 'tmpdir': work, 'use_zip64': True}) as workbook:
            title = workbook.add_format({'bold':True,'font_color':'white','bg_color':'#30577E',
                                         'text_wrap':True,'valign':'vcenter'})
            body = workbook.add_format({'text_wrap':True,'valign':'top'})
            info = workbook.add_worksheet('Info')
            info.set_column(0,0,24); info.set_column(1,1,70)
            for row,values in enumerate((('View',VIEW_NAMES[view]),('Media','Video' if model.video else 'Image'),
                                        ('Input mode',getattr(model,'input_mode','Input')),
                                        ('Order',model.order),('Records',total),
                                        ('Created UTC',datetime.now(timezone.utc).isoformat()),
                                        ('Cache state','Snapshot of checked files; Not checked does not mean missing'),
                                        ('Long text','Cells beyond Excel text limits continue in Long text sheets'))):
                info.write_row(row,0,values,body)
            sheet = None; row = 0; number = 0
            long_sheet = None; long_row = 0; long_number = 0
            for index in range(max(1,total)):
                if cancelled():
                    raise CancelledError('Index export canceled')
                if sheet is None or row >= sheet_rows:
                    if sheet is not None:sheet.autofilter(0,0,row-1,len(columns)-1)
                    number += 1
                    sheet = workbook.add_worksheet(f'{VIEW_NAMES[view]} {number}')
                    sheet.freeze_panes(1,1)
                    for col,column in enumerate(columns):sheet.set_column(col,col,max(10,min(75,column.width/7)))
                    sheet.set_row(0,30)
                    sheet.write_row(0,0,[c.label for c in columns],title)
                    row = 1
                if not total:break
                values = list(view_row(model,view,index))
                if view == 2:
                    entry = model.visual_entry(index)
                    frame_path = entry['path']
                    cached = model.video or entry.get('processed',False)
                    state = file_state(frame_path, cached)
                    values[-1] = index_cache_status(cached, state, unchecked='Not checked')
                for col,value in enumerate(values):
                    if not isinstance(value,str) or len(value) < 16000:
                        continue
                    parts = iter(_text_parts(value))
                    first = next(parts,'')
                    rest = next(parts,None)
                    if rest is None:continue
                    values[col] = first+'\n[Full text continues in Long text sheets]'
                    for part,chunk in enumerate(chain((first,rest),parts),1):
                        if long_sheet is None or long_row >= sheet_rows:
                            long_number += 1
                            long_sheet = workbook.add_worksheet(f'Long text {long_number}')
                            long_sheet.freeze_panes(1,0)
                            long_sheet.set_column(0,0,20);long_sheet.set_column(1,3,12);long_sheet.set_column(4,4,75)
                            long_sheet.write_row(0,0,('Sheet','Excel row','Column','Part','Text'),title)
                            long_row = 1
                        long_sheet.write_row(long_row,0,(sheet.name,row+1,columns[col].label,part,chunk),body)
                        long_row += 1
                sheet.write_row(row,0,values,body)
                row += 1
            if sheet is not None:sheet.autofilter(0,0,max(0,row-1),len(columns)-1)
        if cancelled():
            raise CancelledError('Index export canceled')
        publish_local_file(temporary, path, overwrite=overwrite)
    return total
