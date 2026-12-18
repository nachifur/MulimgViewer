"""Cache naming, publication, and directory lifecycle."""
import io
import json
import os
import shutil
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from PIL import Image
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


# Cache paths and publication
if __package__:
    from .canvas import new_canvas, disk_backed, DiskCanvas
else:
    from canvas import new_canvas, disk_backed, DiskCanvas


def canonical_path(path):
    value=str(Path(path).resolve())
    # Windows may add its extended prefix while another thread creates an
    # ancestor. It names the same directory, not a different cache root.
    if os.name=='nt':
        if value.startswith('\\\\?\\UNC\\'):value='\\\\'+value[8:]
        elif value.startswith('\\\\?\\'):value=value[4:]
    return Path(value)


def open_rendered_canvas(path, expected_size=None):
    """Open our encoder's output using dimensions retained by the render job."""
    limit = Image.MAX_IMAGE_PIXELS
    if expected_size is None or limit is None or expected_size[0]*expected_size[1] <= limit:
        image = Image.open(path)
    else:
        # Only generated caches with independently known geometry reach this
        # branch. Keep Pillow's process-wide guard for all source images.
        from PIL import JpegImagePlugin, PngImagePlugin
        reader = {'.jpeg': JpegImagePlugin.JpegImageFile, '.jpg': JpegImagePlugin.JpegImageFile,
                  '.png': PngImagePlugin.PngImageFile}[Path(path).suffix.lower()]
        image = reader(path)
    if expected_size is not None and image.size != tuple(expected_size):
        image.close()
        raise ValueError('Cached canvas dimensions differ from its render job')
    return image


class CachedCanvas:
    """An already encoded canvas: final publication can link it without reencoding."""
    def __init__(self,path,size):
        self.path=Path(path)
        self.size=tuple(size)
        self.width,self.height=self.size
    def save(self,path,**kwargs):
        try:os.link(self.path,path)
        except OSError:shutil.copyfile(self.path,path)


def cache_image_extension(manager):
    from .image_encoding import manager_cache_format
    return 'png' if manager_cache_format(manager)==1 else 'jpeg'


def save_cache_image(image,path,extension,checkpoint=None,jpeg_quality=100,png_level=1):
    """Encode with the captured cache policy; JPEG has no alpha channel."""
    if not isinstance(image,Image.Image):
        # CachedCanvas already has this policy's encoding; keep the link fast path.
        image.save(path)
        return
    # For ordinary preview pages Pillow's native JPEG file encoder releases
    # the GIL across compression and writes. Keep mid-encode cancellation
    # for larger canvases, whose compression can take appreciably longer.
    short_jpeg = extension != 'png' and image.width * image.height <= 2 * 1024**2
    if checkpoint is not None:
        checkpoint()
    if extension == 'png' and png_level == 1:
        from .cache_png import save_preview_png
        if save_preview_png(image, path, checkpoint):
            return
    if checkpoint is not None and hasattr(path,'write') and not short_jpeg:
        original=path
        class Writer:
            @staticmethod
            def write(data):
                checkpoint()
                return original.write(data)

            @staticmethod
            def flush():
                return original.flush()

            @staticmethod
            def fileno():
                raise io.UnsupportedOperation('Use cancellable write chunks')
        path=Writer()
    # The encoder reads the same mapping. Paging of temporary canvas pixels
    # is managed by the OS and needs no synchronous writeback before encoding.
    if extension=='png':
        from .image_encoding import cache_png_options
        image.save(path, format='PNG', **cache_png_options(png_level))
        return
    converted=None
    try:
        if image.mode not in ('RGB', 'RGBX'):
            if (image.mode == 'RGBA' and not isinstance(image, DiskCanvas)
                    and not disk_backed(image.size) and image.getextrema()[3][0] == 255):
                # For opaque video grids the white matte would reproduce the
                # same pixels. Avoid allocating and blending RGBA stripes.
                converted = image.convert('RGB')
            elif image.mode in ('RGBA','LA') or 'transparency' in image.info:
                mapped=isinstance(image,DiskCanvas) or disk_backed(image.size)
                converted=new_canvas('RGBX' if mapped else 'RGB',image.size,None if mapped else 'white',mapped=mapped)
                # Flatten bounded strips instead of duplicating a huge RGBA
                # canvas and its full-size alpha channel alongside the RGB copy.
                rows=max(1,(4*1024**2)//max(1,image.width*4))
                for top in range(0,image.height,rows):
                    if checkpoint is not None:checkpoint()
                    with image.crop((0,top,image.width,min(image.height,top+rows))) as strip:
                        rgba=strip if strip.mode=='RGBA' else strip.convert('RGBA')
                        try:
                            with rgba.getchannel('A') as alpha:
                                if mapped:
                                    # Initialize only this stripe, not the huge
                                    # mapped RGBX buffer before overwriting it.
                                    with Image.new('RGB',rgba.size,'white') as matte:
                                        matte.paste(rgba,mask=alpha)
                                        converted.paste(matte,(0,top))
                                else:converted.paste(rgba,(0,top),mask=alpha)
                        finally:
                            if rgba is not strip:rgba.close()
            else:converted=image.convert('RGB')
        (converted if converted is not None else image).save(path,format='JPEG',quality=jpeg_quality,subsampling=0)
        if checkpoint is not None and short_jpeg:
            checkpoint()
    finally:
        if converted is not None:converted.close()


def page_name(batch,extension='png'):
    return f'page_{batch+1:06d}.{extension}'


def component(name):
    # Algorithm names are existing folder names. Do not allow reserved traversal.
    value=str(name)
    if not value or value in ('.','..') or Path(value).name!=value or '/' in value or '\\' in value:
        raise ValueError('Invalid cache component')
    return value


class MediaLayout:
    """Shared cache/export paths. Resolving a path never creates a directory."""

    STITCH_IMAGES = 'stitch_images'
    PROCESSED_IMG = 'processed_img'
    SELECT_IMAGES = 'select_images'

    def __init__(self, root):
        self.root = Path(root)
        self.sources = self.root / 'sources'
        self.algorithms = self.root / 'algorithms'
        self.composed = self.root / 'composed'
        self.work = self.root / '.work'

    def source(self, name):
        return self.sources / component(name)

    def frames(self, name):
        return self.source(name) / 'frames'

    def algorithm(self, name):
        return self.algorithms / component(name)

    def processed(self, name):
        return self.algorithm(name) / self.PROCESSED_IMG

    def stitched(self, name):
        return self.algorithm(name) / self.STITCH_IMAGES


# A concurrent last-reader cleanup must not remove .work between mkdir
# of the parent and creation of a new task. Never hold this during encoding.
_work_lock = threading.Lock()


def create_task(path):
    with _work_lock:
        Path(path).mkdir(parents=True, exist_ok=True)


def remove_empty_work(work):
    if work.name == '.work':
        with _work_lock:
            try:
                work.rmdir()
            except OSError:
                pass


@contextmanager
def task_directory(root):
    from tempfile import TemporaryDirectory
    if root is None:
        with TemporaryDirectory(prefix='mulimg-task-') as directory:
            yield Path(directory)
        return
    work = MediaLayout(root).work
    path = work / ('task-' + uuid.uuid4().hex)
    try:
        yield path
    finally:
        if path.exists():
            shutil.rmtree(path)
        remove_empty_work(work)


def source_names(manager, paths, *, readable=False, deduplicate=True):
    from .status_bar import key
    index=getattr(manager,'_status_source_index',None)
    folders={key(Path(p).absolute()):i for p,i in index.folders.items()} if index is not None else {
        key(Path(p).absolute()):i for i,p in enumerate(getattr(manager,'path_list',()))}
    directories=source_directory_names(manager) if readable else {}
    result=[];seen={}
    for path in paths:
        source=key(Path(path).parent.absolute())
        if source not in folders:folders[source]=len(folders)
        directory=(directories.get(folders[source],Path(path).parent.name) if readable
                   else f'source_{folders[source]+1:03d}')
        name=Path(directory)/(Path(path).stem+'.png')
        if deduplicate:
            count=seen.get(str(name),0)+1;seen[str(name)]=count
            if count>1:name=name.parent/f'entry_{count:03d}'/name.name
        result.append(name.as_posix())
    return result


def processed_names(manager, paths):
    """Mirror source directory names beneath processed_img, keeping stems."""
    directories=source_directory_names(manager)
    result=[]
    for path,name in zip(paths,source_names(manager,paths)):
        relative=Path(name)
        number=int(relative.parts[0].removeprefix('source_'))-1
        directory=directories.get(number,Path(path).parent.name)
        result.append((Path(directory)/Path(*relative.parts[1:])).with_suffix(
            '.'+cache_image_extension(manager)).as_posix())
    return result


def page_catalog_path(image_path):
    path=Path(image_path)
    return path.with_suffix('.json')


def write_page_catalog(image_path,batch,media,inputs,size=None):
    if size is None:
        with Image.open(image_path) as image:size=image.size
    target=page_catalog_path(image_path)
    if not target.parent.is_dir():
        target.parent.mkdir(parents=True,exist_ok=True)
    temporary=target.with_name('__tmp_'+uuid.uuid4().hex)
    try:
        temporary.write_text(json.dumps(dict(page=batch+1,media=media,inputs=list(inputs),
            size=list(size),frame=str(Path(image_path).absolute())),ensure_ascii=False,indent=2),encoding='utf-8')
        os.replace(temporary,target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def remove_page_catalog(image_path):
    """An old PNG cleanup must not erase a newer JPG page's descriptor."""
    target=page_catalog_path(image_path)
    try:
        data=json.loads(target.read_text(encoding='utf-8'))
        if os.path.normcase(os.path.abspath(data['frame']))==os.path.normcase(os.path.abspath(image_path)):
            target.unlink(missing_ok=True)
    except (OSError,ValueError,KeyError,TypeError):pass


def source_record(manager, number, path):
    """Describe a source without enumerating its images or decoded frames."""
    originals=getattr(manager,'_cache_original_paths',())
    layout=getattr(manager,'layout_params',())
    value=dict(source=number+1,media='video' if getattr(manager,'video_mode',False) else 'image',
        path=str(Path(originals[number] if number<len(originals) else path).absolute()),
        input_mode=getattr(manager,'_cache_input_mode',''),
        frame_encoding=cache_image_extension(manager) if getattr(manager,'video_mode',False) else 'original',
        parallel_to_sequential=bool(getattr(manager,'parallel_to_sequential',False)),
        parallel_sequential=bool(layout[22]) if len(layout)>22 else False,
        input=str(getattr(manager,'input_path','')))
    if getattr(manager,'video_mode',False):
        fps=getattr(manager,'video_fps_list',())
        counts=getattr(manager,'video_num_list',())
        value.update(fps=float(fps[number]) if number<len(fps) else None,
            frames=int(counts[number]) if number<len(counts) else None,step=int(getattr(manager,'skip',0))+1)
    return value


def source_folders(manager):
    index=getattr(manager,'_status_source_index',None)
    return (index.source_folders if index is not None else
            {Path(path):i for i,path in enumerate(getattr(manager,'path_list',()))})


def source_directory_names(manager):
    from .video_source import video_source_names
    folders=source_folders(manager)
    video=bool(getattr(manager,'video_mode',False))
    originals=getattr(manager,'_cache_original_paths',())
    ordered=sorted(folders.items(),key=lambda item:item[1])
    labels=[originals[number] if video and number<len(originals) else path for path,number in ordered]
    return dict(zip((number for _,number in ordered),video_source_names(labels,directories=not video)))


def write_source_catalog(manager, root, prune=False):
    layout=MediaLayout(root)
    root=layout.sources
    video=bool(getattr(manager,'video_mode',False))
    names=source_directory_names(manager)
    folders=source_folders(manager)
    published=set()
    for path,number in folders.items():
        name=names.get(number,f'source_{number+1:03d}')
        target=layout.source(name)/'source.json'
        target.parent.mkdir(parents=True,exist_ok=True)
        value=source_record(manager,number,path)
        serialized = json.dumps(value, ensure_ascii=False, indent=2)
        if not video:
            # Layout refreshes normally keep the source descriptions. Check the
            # actual file so missing or externally modified catalogs still heal.
            try:
                if stat.S_ISREG(target.lstat().st_mode):
                    with target.open(encoding='utf-8') as existing:
                        if existing.read(len(serialized) + 1) == serialized:
                            published.add(target.parent.name)
                            continue
            except (OSError, UnicodeError):
                pass
        temporary=target.with_name('__tmp_'+uuid.uuid4().hex)
        temporary.write_text(serialized, encoding='utf-8')
        os.replace(temporary,target)
        published.add(target.parent.name)
    if prune:
        for target in root.glob('*/source.json'):
            if target.parent.name in published or target.parent.resolve().parent!=root.resolve():continue
            try:
                value=json.loads(target.read_text(encoding='utf-8'))
                if 'media' in value and 'source' in value and 'path' in value:
                    target.unlink()
                    target.parent.rmdir()
            except (OSError,ValueError,AttributeError):pass


class VisibleCache:
    """Publish readable views; readers keep immutable private artifacts.

    Keeping a private hard link while publishing deterministic names lets a new
    page/version replace a public view without changing any active reader's data.
    """
    def __init__(self, root, reserve=None, release=None):
        # Never let a pre-existing junction redirect clear_owned() to a
        # different tree. Resolve aliases in the parent only after this check.
        self._entry(Path(root))
        self.root=canonical_path(root);self.lock=threading.RLock();self.owners={}
        self.reserve=reserve;self.release=release
        self.file_users={};self.metadata={};self.algorithm_locks={}
        self._changing = set()
        self._parent_files = {}

    def _algorithm_lock(self, path):
        # Independent algorithms publish to disjoint trees. Keep only their
        # own IO serialized; the registry lock never spans filesystem work.
        value=Path(os.path.abspath(path))
        try:
            parts=value.relative_to(self.root).parts[:2]
            if not parts:raise ValueError('Cache target must name a layer')
            name=Path(*parts)
        except (ValueError,IndexError):raise ValueError('Cache target escaped its root')
        with self.lock:return self.algorithm_locks.setdefault(name,threading.RLock())

    @staticmethod
    def _entry(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            raise ValueError('Cache target must not be a symlink or junction')
        return info

    def _inside(self, path, checked=None, *, directory=False, create=False):
        """Validate each distinct directory chain within one locked operation."""
        value = Path(os.path.abspath(path))
        if self.root not in value.parents:
            raise ValueError(f'Cache target escaped its root: {value!r}')
        if checked is None:
            checked = {}
        if self.root not in checked:
            if canonical_path(self.root) != self.root:
                raise ValueError('Cache root changed during use')
            checked[self.root] = True
        parent = value if directory else value.parent
        if parent not in checked:
            # A new descendant must recheck even previously used ancestors.
            item = self.root
            for part in parent.relative_to(self.root).parts:
                item = item / part
                info = self._entry(item)
                if info is None and create:
                    item.mkdir(parents=True, exist_ok=True)
                    info = self._entry(item)
                if info is not None and not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError(item)
            checked[parent] = True
        if not directory:
            # A hard link may resolve to the private work alias on Windows.
            # Check the public entry itself without following it.
            self._entry(value)
        return value

    def _track(self, path, key):
        users = self.file_users.get(path)
        if users is None:
            users = self.file_users[path] = set()
            self._parent_files[path.parent] = self._parent_files.get(path.parent, 0) + 1
        users.add(key)

    def _release_file(self, path, key):
        users = self.file_users.get(path)
        if users is not None:
            users.discard(key)
            if users:
                return
        path.unlink(missing_ok=True)
        self.metadata.pop(path, None)
        if self.file_users.pop(path, None) is not None:
            self._parent_files[path.parent] -= 1
            if not self._parent_files[path.parent]:
                del self._parent_files[path.parent]

    def clear_owned(self):
        """Clear a previous run's generated layers, preserving unrelated files."""
        if not self.root.exists():return
        with self.lock:
            for algorithm in self.root.iterdir():
                if not algorithm.is_dir():continue
                for kind in (MediaLayout.PROCESSED_IMG, MediaLayout.STITCH_IMAGES):
                    target=self._inside(algorithm/kind)
                    if target.is_dir():shutil.rmtree(str(target))
                try:algorithm.rmdir()
                except OSError:pass
            self.owners.clear();self.file_users.clear();self.metadata.clear()
            self._parent_files.clear()

    @contextmanager
    def _change_page(self, target, owner):
        # Directory mutations still serialize per layer. Readers for other
        # pages need only the ownership record, never the filesystem lock.
        key = (Path(os.path.abspath(target)), owner.get('page'))
        with self._algorithm_lock(target):
            with self.lock:
                self._changing.add(key)
            names = []
            try:
                yield names
            except Exception:
                # Files are replaced atomically, but a whole page can span
                # several files. Keep partial work removable and force the
                # next reader to republish from its immutable private copy.
                with self.lock:
                    prior = self.owners.get(key)
                    if names:
                        if prior is None:
                            prior = self.owners[key] = owner
                            prior['_visible_key'], prior['_visible_target'] = key, key[0]
                        prior['_visible_names'] = tuple(set(prior.get('_visible_names', ())).union(names))
                    if prior is not None:
                        prior['_visible_incomplete'] = True
                raise
            finally:
                with self.lock:
                    self._changing.discard(key)

    def publish(self, target, files, owner, valid=lambda:True, metadata=None):
        with self._change_page(target, owner) as names:
            if not valid():return
            # Canonicalization must share the publication/cleanup lock too:
            # the parent directory may otherwise disappear while resolving it.
            checked={}
            target=self._inside(target,checked,directory=True,create=True)
            owner_key=(target,owner.get('page'))
            previous=self.owners.get(owner_key)
            old_names=set(previous.get('_visible_names',())) if previous is not None else set()
            copied=0
            versions={}
            for name,source in files.items():
                path=self._inside(target/name,checked,create=True)
                try:
                    # Linking directly is atomic and cannot overwrite a reader's file.
                    os.link(source, path)
                except OSError:
                    # Replacements and cross-volume copies need a private name.
                    temporary = path.with_name('__tmp_' + uuid.uuid4().hex)
                    try:
                        try:
                            os.link(source, temporary)
                        except OSError:
                            size = Path(source).stat().st_size
                            if self.reserve is not None:
                                self.reserve(owner, size)
                            shutil.copyfile(source, temporary)
                            copied += size
                        os.replace(temporary, path)
                    finally:
                        temporary.unlink(missing_ok=True)
                if owner.get('_public_metadata'):
                    # Several pages can publish the same processed source name.
                    # A later lease must never silently pick up a replacement.
                    versions[name] = self.file_version(path)
                names.append(name)
                self._track(path,owner_key)
            owner['_published_versions'] = versions
            for name,value in (metadata or {}).items():
                path=Path(os.path.abspath(target/name))
                # Source descriptors are shared by pages and are immutable until
                # their source/algorithm configuration changes. No per-frame IO.
                if self.metadata.get(path)!=value:
                    path=self._inside(path,checked,create=True)
                    temporary=path.with_name('__tmp_'+uuid.uuid4().hex)
                    encoded=json.dumps(value,ensure_ascii=False,indent=2).encode('utf-8')
                    try:
                        if self.reserve is not None:self.reserve(owner,len(encoded))
                        temporary.write_bytes(encoded)
                        os.replace(temporary,path)
                    except BaseException:
                        temporary.unlink(missing_ok=True)
                        raise
                    self.metadata[path]=value;copied+=len(encoded)
                names.append(name)
                self._track(path,owner_key)
            for name in old_names-set(names):
                path=self._inside(target/name,checked)
                self._release_file(path,owner_key)
            owner['_visible_names']=tuple(names);owner['_visible_target']=target
            with self.lock:
                owner.pop('_visible_incomplete', None)
                owner['_visible_key'] = owner_key
                self.owners[owner_key] = owner
            if previous is not None and self.release is not None:
                self.release(previous,previous.get('_visible_copied',0))
            owner['_visible_copied']=copied

    @staticmethod
    def file_version(path):
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def publication_available(self, owner):
        """Check the owner without waiting for an in-progress publication."""
        with self.lock:
            key = owner.get('_visible_key')
            return (key is not None and key not in self._changing
                    and self.owners.get(key) is owner and not owner.get('_visible_incomplete'))

    def current(self,owner):
        target=owner.get('_visible_target')
        if target is None:return False
        key = owner.get('_visible_key')
        with self.lock:
            if key is not None and key not in self._changing:
                return self.owners.get(key) is owner and not owner.get('_visible_incomplete')
        with self._algorithm_lock(target):
            return self.owners.get(owner.get('_visible_key')) is owner and not owner.get('_visible_incomplete')

    def remove(self, owner):
        target=owner.get('_visible_target')
        if target is None:return
        with self._change_page(target, owner):
            key=owner['_visible_key']
            if self.owners.get(key) is not owner:return
            checked = {}
            for name in owner.get('_visible_names',()):
                path=self._inside(target/name, checked)
                self._release_file(path,key)
            with self.lock:
                self.owners.pop(key, None)
            if self.release is not None:self.release(owner,owner.get('_visible_copied',0))
            owner['_visible_copied']=0
            # Empty containers are cosmetic; never recursively remove peers.
            directories=set()
            for name in owner.get('_visible_names',()):
                directory=(target/name).parent
                while directory!=target and target in directory.parents:
                    directories.add(directory);directory=directory.parent
            occupied = target in self._parent_files
            for directory in sorted(directories,key=lambda path:len(path.parts),reverse=True):
                if directory in self._parent_files:
                    occupied = True
                    continue
                try:directory.rmdir()
                except OSError:pass
            if occupied:
                return
            try:target.rmdir()
            except OSError:return
            parent=target.parent
            while parent!=self.root and self.root in parent.parents:
                try:parent.rmdir()
                except OSError:break
                parent=parent.parent


# Startup and shutdown cleanup
def _cache_root(root):
    """Expand parent aliases (including Windows 8.3 names), reject a linked root."""
    requested=Path(root).absolute()
    if requested.name!='cache_frames' or requested.is_symlink():
        raise ValueError('Cache cleanup target must be the actual cache_frames directory')
    # TEMP can be C:\Users\RUNNER~1 while resolve() spells runneradmin. Resolve
    # only the parent first: resolving the root itself would hide a root link.
    canonical=requested.parent.resolve()/requested.name
    if canonical.is_symlink() or canonical.resolve()!=canonical:
        raise ValueError('Cache cleanup target must be the actual cache_frames directory')
    return canonical


def clear_cache_on_startup(root):
    """Remove stale layers synchronously BEFORE creating any cache producers.

    Failure aborts startup rather than letting the new session reuse a partly
    cleaned tree. Only the literal, non-linked cache_frames root is eligible.
    """
    import stat
    root=_cache_root(root)
    try:
        info=root.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('Startup cache_frames target is not a directory')
    identity=(info.st_dev,info.st_ino)
    print('[Cache] Clearing previous session cache...')
    for attempt in range(4):
        try:
            info=root.lstat()
            if root.resolve()!=root or (info.st_dev,info.st_ino)!=identity:
                raise ValueError('Startup cache directory was replaced; refusing to delete its replacement')
            shutil.rmtree(root)
            print('[Cache] Previous session cache cleared')
            return True
        except OSError as error:
            # rmtree can also report a missing child while the root survives.
            # Only a missing root means startup cleanup is actually complete.
            if isinstance(error,FileNotFoundError) and not root.exists():return True
            if attempt==3:
                raise RuntimeError(f'Cannot clear previous cache before startup: {root}: {error}') from error
            time.sleep(.05*(attempt+1))


def schedule_cache_removal(root,pools=(),futures=(), *, temporary=None, session=None, reader=None):
    if session is not None:
        root = Path(root).absolute()
        if (root.parent != Path(session.name).resolve() or root.resolve() != root
                or root.name.partition('-')[0] not in ('video', 'image')
                or not root.name.partition('-')[2].isdecimal()):
            raise ValueError('Invalid session batch directory')
    elif temporary is None:
        root = _cache_root(root)
    else:
        owned = Path(temporary.name).absolute()
        root = owned.parent.resolve() / owned.name
        if root.is_symlink() or root.resolve() != root:
            raise ValueError('Temporary cache directory was replaced')
    try:
        info=root.stat();identity=(info.st_dev,info.st_ino)
    except FileNotFoundError:identity=None

    def finish():
        if reader is not None:
            from concurrent.futures import wait
            wait([reader])
        for pool in pools:
            if pool is not None:pool.shutdown(wait=True)
        for future in futures:
            if future is not None:future.result()
        for attempt in range(4):
            try:
                info=root.stat()
                if root.resolve()!=root or (identity is not None and (info.st_dev,info.st_ino)!=identity):
                    raise ValueError('Cache directory was replaced; refusing to delete its replacement')
                if temporary is None:
                    shutil.rmtree(root)
                else:
                    temporary.cleanup()
                return
            except FileNotFoundError:return
            except OSError:
                if attempt==3:raise
                time.sleep(.05*(attempt+1))

    executor=ThreadPoolExecutor(1,thread_name_prefix='cache-shutdown')
    future=executor.submit(finish)
    executor.shutdown(wait=False)
    def report(completed):
        error=completed.exception()
        if error is not None:print(f'[Cache] Close-time cleanup failed: {error}')
    future.add_done_callback(report)
    return future
