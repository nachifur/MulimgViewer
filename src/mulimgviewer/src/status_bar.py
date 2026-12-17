"""Viewer status bar and image/video selection metadata."""
import os
from pathlib import Path

from .localization import tr



# Selection metadata and field sizing
def key(path):
    return os.path.normcase(os.path.normpath(str(path)))


class ImageSourceIndex:
    """Read-only dataset metadata, shared by render snapshots without copying."""
    def __init__(self, manager):
        self.folders, self.names, self.files = {}, {}, {}
        self._reverse_names = {}
        self._folder_starts = {}
        self.source_folders = {}  # Original spelling for exported paths and metadata.
        self.file_paths = manager.path_list
        paths = list(manager.path_list)
        names = manager.name_list
        if manager.type == 3:
            for offset, path in enumerate(paths):
                folder = key(Path(path).parent)
                if folder not in self.folders:
                    self.folders[folder] = len(self.folders)
                    self.source_folders[Path(path).parent] = self.folders[folder]
                self.files.setdefault(key(path), offset)
            self.total = len(paths)
        else:
            start = 0
            for offset, path in enumerate(paths):
                folder = key(path)
                self.folders[folder] = offset
                self.source_folders[Path(path)] = offset
                values = names[offset] if manager.parallel_to_sequential else names
                self.names[folder] = values
                self._folder_starts[folder] = start
                if manager.parallel_to_sequential:
                    start += len(values)
            self.total = 0

    def locate(self, path, hint=None):
        folder = key(Path(path).parent)
        directory = self.folders.get(folder)
        if self.files:
            position = self.files.get(key(path))
            if hint is not None and 0 <= hint < len(self.file_paths) and key(self.file_paths[hint]) == key(path):
                position = hint
            total = self.total
        else:
            names = self.names.get(folder, ())
            total = len(names)
            name = Path(path).name
            position = hint - self._folder_starts.get(folder, 0) if hint is not None else None
            if position is None or not (0 <= position < total and names[position] == name):
                # Normal page selections have an exact logical offset. Only
                # an out-of-order lookup needs a full reverse mapping.
                identity = id(names)
                if identity not in self._reverse_names:
                    self._reverse_names[identity] = {str(value): i for i, value in enumerate(names)}
                position = self._reverse_names[identity].get(name)
        return position, total, directory, len(self.folders)


def display_grid_order(manager):
    """Use painted coordinates rather than assuming grid IDs are row-major."""
    coordinates = getattr(manager, 'xy_grid', [])
    mapping = getattr(manager, 'xy_grids_id_list', [])
    variants = getattr(manager, '_status_source_slots', None)
    paths = getattr(manager, 'flist', [])
    valid = []
    for grid, slot in enumerate(mapping):
        if grid >= len(coordinates):
            break
        if variants is not None:
            slot = variants[slot] if 0 <= slot < len(variants) else -1
        if 0 <= slot < len(paths):
            valid.append(grid)
    return sorted(valid, key=lambda grid: (coordinates[grid][1], coordinates[grid][0]))

def source_slot(manager, grid=0):
    """Resolve a painted cell, including algorithm panes, to its raw source."""
    paths = getattr(manager, 'flist', [])
    mapping = getattr(manager, 'xy_grids_id_list', [])
    if not paths or grid < 0 or grid >= len(mapping):
        return None
    slot = int(mapping[grid])
    variants = getattr(manager, '_status_source_slots', None)
    if variants is not None:
        if not 0 <= slot < len(variants):
            return None
        slot = variants[slot]
    if not 0 <= slot < len(paths):
        return None
    if int(mapping[grid]) in getattr(manager, '_blank_img_ids', ()):
        return None
    return slot


def pixel_memory(size, mode):
    """Pillow pixel storage estimate; RGB uses four bytes internally too."""
    width, height = map(int, size)
    channels = 1 if mode in ('1', 'L', 'P') else 2 if mode.startswith('I;16') else 4
    return max(0, width)*max(0, height)*channels


def image_memory_tooltip(manager, canvas, grid=0, translate=tr):
    """Metadata only: never decode, allocate a canvas or inspect the disk here."""
    lines=[]
    slot=source_slot(manager,grid)
    sources=getattr(manager,'_status_source_images',())
    for label, info in (('Original (selected)', sources[slot] if slot is not None and slot<len(sources) else None),
                        ('Page mosaic',canvas)):
        if info is None:
            lines.append(translate('{label}: unavailable').format(label=translate(label)))
            continue
        size,mode=info
        amount=pixel_memory(size,mode)/1024**2
        lines.append(translate('{label}: {w} x {h} {mode} | pixels ~ {mib:.2f} MiB').format(
            label=translate(label), w=size[0], h=size[1], mode=mode, mib=amount))
    lines.append(translate('Pixel estimates only; codec, processing and GUI copies need extra RAM.'))
    return '\n'.join(lines)


def selection_info(manager, cfg, grid=0, translate=tr, *, painted_batch=None):
    """Resolve layout cell -> source, using only already displayed metadata."""
    paths = getattr(manager, 'flist', [])
    slot = source_slot(manager, grid)
    if slot is None:
        return None
    if cfg.video_mode:
        sources = getattr(manager, '_status_video_sources', ())
        if slot >= len(sources):
            return None
        video, logical = sources[slot]
        videos = manager._status_video_paths
        counts = manager._status_video_counts
        if not 0 <= video < min(len(videos), len(counts)):
            return None
        step = manager._status_video_step
        physical = logical * step
        fps = manager._status_video_fps[video]
        seconds = physical / fps if fps > 0 else 0
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(int(minutes), 60)
        timestamp = f'{hours:02}:{minutes:02}:{seconds:06.3f}'
        return dict(position=f'{translate("Frame")} {logical+1}/{counts[video]} | {translate("Video")} {video+1}/{len(videos)}',
                    source=os.path.abspath(os.path.expanduser(str(videos[video]))), detail=f'{translate("Time")} {timestamp}; {translate("original frame")} {physical+1}'
                    + ('; '+translate('sample every {n} frames').format(n=step) if step > 1 else ''), timestamp=timestamp)
    index = getattr(manager, '_status_source_index', None)
    if index is None:
        return None
    count = max(1, int(manager.count_per_action))
    within = slot % count if manager.type in (0, 1) and not manager.parallel_to_sequential else slot
    # A seek advances the cursor before the new page replaces flist. Using
    # that cursor can index an entire folder or select the wrong duplicate.
    if painted_batch is None:
        painted_batch = getattr(manager, 'action_count', 0)
    hint = int(painted_batch) * count + within
    position, total, folder, folders = index.locate(paths[slot], hint)
    if position is None or folder is None:
        return None
    return dict(position=f'{translate("Image")} {position+1}/{total} | {translate("Folder")} {folder+1}/{folders}',
                source=os.path.abspath(os.path.expanduser(str(paths[slot]))),
                detail=os.path.abspath(os.path.expanduser(str(Path(paths[slot]).parent))), timestamp='')


def painted_grid_at(manager, x, y):
    return next((i for i in range(len(manager.xy_grid)-1,-1,-1)
                 if manager.xy_grid[i][0]<=x and manager.xy_grid[i][1]<=y),0)


def selection_fields(manager, cfg, grid, batch, selected_box, box_count, translate=tr):
    from .data import input_mode_label, loaded_input_mode
    info = selection_info(manager, cfg, grid, translate, painted_batch=batch)
    mode = translate(input_mode_label(loaded_input_mode(manager, cfg, painted=True)))
    page = f'{translate("Page")} {batch+1}/{max(1,manager.max_action_num)}'
    position = info['position'] if info else translate('No source selected')
    total = min(box_count,len(getattr(manager,'crop_points',())))
    if 0<=selected_box<total:
        position += f' | {translate("Box")} {selected_box+1}/{total}'
    source = mode
    detail = ''
    if info:
        source += ' | '+info['source']
        if info['timestamp']: source += ' | '+info['timestamp']
        detail = info['detail']
    return (page+' | '+position,source), (f'{page}\n{position}\n{detail}'.rstrip(),
                                         f'{mode}\n{info["source"]}\n{detail}' if info else mode)


STATUS_WIDTH_POLICY = dict(mode=(125, 260), page=(260, 520), source=180, output=140, padding=24, source_share=.65)


def status_widths(width, measured):
    """Protect selection information; let long paths share the remaining room."""
    width = max(4, int(width))
    policy = STATUS_WIDTH_POLICY
    padding = policy['padding']
    mode_min, mode_max = policy['mode']
    page_min, page_max = policy['page']
    preferred = [max(mode_min, min(mode_max, measured[0]+padding)),
                 max(page_min, min(page_max, measured[1]+padding)), policy['source'], policy['output']]
    if sum(preferred) > width:
        total = sum(preferred)
        result = [max(1, int(value * width / total)) for value in preferred]
    else:
        spare = width-sum(preferred)
        result = preferred[:]
        source_spare = int(spare * policy['source_share'])
        result[2] += source_spare
        result[3] += spare - source_spare
    result[-1] += width-sum(result)
    return result


# Status bar events and display


def output_status_text(message, translate):
    translated = translate(message)
    if translated == message:
        for prefix in ('Saving:', 'Output:', 'Save failed:'):
            if message.startswith(prefix):
                return translate(prefix) + message[len(prefix):]
    return translated
