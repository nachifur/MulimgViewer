"""Native-plane conversion lifetime, RGB compatibility and bounded cache indexes."""
import gc
import io
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import numpy as np
from PIL import Image
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'src/mulimgviewer/src'))
from video_decoder import DecoderBank, DecoderSession, NativePreview, av
from native_frame import NativeFrames, NativeSource, SideDataContainer, frame_side_data
from canvas import PixelCache,LazyVideoImage


@unittest.skipUnless(av,'PyAV required')
class ConversionTests(unittest.TestCase):
    def setUp(self):
        # Conversion keeps a reformatter per session; no video is opened here.
        self.decoder=DecoderSession('conversion-only.mp4',25.,False,98*66)
        self.addCleanup(self.decoder.close)

    def frame(self,width=98,height=66):
        data=np.arange(width*height*3,dtype=np.uint8).reshape(height,width,3)
        return av.VideoFrame.from_ndarray(data,format='rgb24')

    def test_idle_codec_charge_and_eviction_use_live_software_format(self):
        area = 1024**2
        bank = DecoderBank(44 * area)
        self.addCleanup(bank.close)
        for path in ('a', 'b', 'c'):
            with bank.lease(path, 30., False, area) as decoder:
                codec = SimpleNamespace(name='h264', is_hwaccel=False, has_b_frames=False,
                                        format=SimpleNamespace(name='yuv420p'))
                decoder.stream = SimpleNamespace(codec_context=codec)
                decoder.container = SimpleNamespace(close=lambda: None)
                self.assertEqual(decoder.bytes_hint, 24 * area)
                for field, value in (('has_b_frames', True), ('is_hwaccel', True), ('name', 'hevc'),
                                     ('format', SimpleNamespace(name='yuv420p10le')), ('format', None)):
                    with patch.object(codec, field, value):
                        self.assertEqual(decoder.bytes_hint, 32 * area)
                with patch.object(decoder, 'threads', 2):
                    self.assertEqual(decoder.bytes_hint, 40 * area)
            self.assertEqual(bank.idle_bytes, 24 * area)
        # Closing clears stream metadata. Subtract the live estimate before
        # closing or eviction can leave a second decoder over budget.
        bank.configure(32 * area)
        with bank.lease('b', 30., False, area) as decoder:
            decoder.container = SimpleNamespace(close=lambda: None)
            decoder.stream = SimpleNamespace(codec_context=codec)
            bank.configure(18 * area)
        self.assertEqual(bank.idle_bytes, 0)

    def test_preview_allowance_ends_on_full_conversion_until_reopen(self):
        area = 1024**2
        decoder = self.decoder
        decoder.pixels = area
        codec = SimpleNamespace(name='h264', is_hwaccel=False, has_b_frames=False,
                                format=SimpleNamespace(name='yuv420p'))
        stream = SimpleNamespace(codec_context=codec)
        decoder.stream = stream
        frame = self.frame(320, 180).reformat(format='yuv420p')

        def convert(target):
            with patch.object(decoder, '_read_frames', return_value=[(0, frame)]):
                result = next(decoder.frames(0, 0, 1, lambda: False, True, shared_preview=target), None)
                self.assertIsNotNone(result)
                return result[1]

        self.assertEqual(decoder.bytes_hint, 24 * area)
        self.assertIsInstance(convert((80, 45)), NativePreview)
        self.assertEqual(decoder.bytes_hint, 20 * area)
        with patch.object(codec, 'has_b_frames', True):
            self.assertEqual(decoder.bytes_hint, 32 * area)
        self.assertIsInstance(convert((320, 180)), Image.Image)
        self.assertEqual(decoder.bytes_hint, 24 * area)
        self.assertIsInstance(convert((80, 45)), NativePreview)
        self.assertEqual(decoder.bytes_hint, 24 * area)
        decoder.close()
        decoder.stream = stream
        self.assertIsInstance(convert((80, 45)), NativePreview)
        self.assertEqual(decoder.bytes_hint, 20 * area)

    def test_pixels_jpeg_and_resize_match_for_supported_color_formats_and_strides(self):
        for width in (97,98,320):
            for fmt in ('rgb24','bgr24','yuv420p','yuv420p10le','yuv444p','gray'):
                with self.subTest(width=width,format=fmt):
                    frame=self.frame(width).reformat(format=fmt)
                    reference=frame.to_image()
                    image=self.decoder._buffered_image(frame)
                    self.assertEqual(image.mode,'RGB')
                    self.assertFalse(image.readonly)
                    self.assertEqual(image.convert('RGB').tobytes(),reference.tobytes())
                    a,b=io.BytesIO(),io.BytesIO()
                    reference.save(a,format='JPEG',quality=90)
                    image.save(b,format='JPEG',quality=90)
                    self.assertEqual(a.getvalue(),b.getvalue())
                    self.assertEqual(image.resize((31,17),Image.BICUBIC).convert('RGB').tobytes(),
                                     reference.resize((31,17),Image.BICUBIC).tobytes())

    def test_pixels_remain_valid_after_other_frames_and_source_variables_are_gone(self):
        frame=self.frame()
        expected=frame.to_image().tobytes()
        image=self.decoder._buffered_image(frame)
        converter=self.decoder._rgb_converter
        del frame
        for _ in range(40):self.decoder._buffered_image(self.frame(100,70))
        gc.collect()
        self.assertIs(self.decoder._rgb_converter,converter)
        self.assertEqual(image.convert('RGB').tobytes(),expected)
        self.assertFalse(hasattr(image,'_video_owner'))

    def test_native_plane_path_does_not_silently_use_old_conversion(self):
        frame=self.frame(97)
        with patch.object(Image.Image, 'frombytes', autospec=True,
                          side_effect=Image.Image.frombytes) as convert:
            image=self.decoder._buffered_image(frame)
        # The native path passes the decoder plane directly. The old fallback
        # copies it into Python bytes first, which would fail this assertion.
        convert.assert_called_once()
        self.assertIsInstance(convert.call_args.args[1],av.video.plane.VideoPlane)
        self.assertEqual(image.mode,'RGB')
        self.assertEqual(image.tobytes(),frame.to_image().tobytes())

    def test_image_does_not_alias_mutable_decoder_plane(self):
        frame=self.frame()
        image=self.decoder._buffered_image(frame)
        before=image.tobytes()
        memoryview(frame.planes[0])[:3]=bytes((10,20,30))
        self.assertEqual(image.tobytes(),before)

    def test_writer_plane_is_owned_until_consumed_and_then_released(self):
        import zlib
        import cache_png
        with patch('video_decoder.isal_zlib', zlib), patch.object(cache_png, 'isal_zlib', zlib):
            image = self.decoder._buffered_image(self.frame(97).reformat(format='yuv420p'), writer_png=True)
            expected = image.tobytes()
            for width in (99, 100, 319):
                self.decoder._buffered_image(self.frame(width).reformat(format='yuv420p'))
            self.decoder.close()
            with ThreadPoolExecutor(1) as pool:
                packet = pool.submit(DecoderSession.take_png, image).result(timeout=5)
            self.assertFalse(hasattr(image, '_video_cache_rgb'))
            self.assertIsNone(DecoderSession.take_png(image))
            with Image.open(io.BytesIO(packet)) as decoded:
                self.assertEqual(decoded.tobytes(), expected)
        with patch('video_decoder.isal_zlib', None):
            image = self.decoder._buffered_image(self.frame(), writer_png=True)
            self.assertFalse(hasattr(image, '_video_cache_rgb'))
            self.assertIsNone(DecoderSession.take_png(image))

    def test_plane_buffer_unavailable_falls_back_to_original_rgb(self):
        frame=self.frame()
        expected=frame.to_image().tobytes()
        original=Image.Image.frombytes
        def unsupported_buffer(image,data,*args,**kwargs):
            if isinstance(data,av.video.plane.VideoPlane):
                raise TypeError('unsupported plane buffer')
            return original(image,data,*args,**kwargs)
        with patch('video_decoder.Image.Image.frombytes',new=unsupported_buffer):
            image=self.decoder._buffered_image(frame)
        self.assertEqual(image.mode,'RGB')
        self.assertEqual(image.tobytes(),expected)

    def test_allocation_failure_does_not_attempt_another_large_conversion(self):
        with patch('video_decoder.Image.Image.frombytes',side_effect=MemoryError):
            with self.assertRaises(MemoryError):self.decoder._buffered_image(self.frame())

    def test_tagged_yuv_uses_declared_coefficients_and_resets_between_frames(self):
        # Fixed Y'CbCr triples, independently evaluated with the BT.601,
        # BT.709 and BT.2020 non-constant-luminance equations.
        frame = av.VideoFrame(128, 64, 'yuv420p')
        for plane, value in zip(frame.planes, (82, 90, 240)):
            plane.update(bytes([value]) * plane.buffer_size)
        for space, levels, expected in (
                (1, 1, (255, 25, 0)), (1, 2, (255, 37, 11)), (5, 2, (239, 15, 15)),
                (9, 1, (255, 11, 0)), (5, 1, (255, 1, 0)), (2, 0, (255, 1, 0))):
            with self.subTest(space=space, levels=levels):
                frame.colorspace, frame.color_range = space, levels
                rgb = self.decoder._buffered_image(frame)
                # FFmpeg uses fixed-point coefficients and rounding. Require
                # exact RGBX/RGB24 equality in addition to the equation check.
                for got, target in zip(rgb.getpixel((32, 16)), expected):
                    self.assertLessEqual(abs(got - target), 3)
                self.assertEqual(self.decoder._shared_preview(frame, (17, 9)).to_image().tobytes(),
                                 rgb.tobytes())

    def test_shared_preview_exact_for_verified_formats_scales_and_concurrent_readers(self):
        rng = np.random.default_rng(41)
        for fmt in ('yuv420p', 'yuvj420p', 'yuv422p', 'yuv444p'):
            frame = av.VideoFrame(320, 180, fmt)
            for plane in frame.planes:
                plane.update(rng.bytes(plane.buffer_size))
            reference = frame.to_image()
            preview = self.decoder._shared_preview(frame, (39, 19))
            self.assertIsInstance(preview, NativePreview)
            self.assertTrue(preview._view.readonly)
            self.assertEqual(preview.mode, 'RGB')
            self.assertIsNone(DecoderSession.take_png(preview))
            self.assertEqual(preview.to_image().tobytes(), reference.tobytes())
            frame = None
            self.decoder.close()
            def resize(args, preview=preview, reference=reference):
                size, method, gap = args
                actual = preview.resize(size, method, reducing_gap=gap)
                expected = reference.resize(size, method, reducing_gap=gap)
                self.assertEqual(actual.mode, 'RGB')
                self.assertEqual(actual.tobytes(), expected.tobytes())
            with ThreadPoolExecutor(3) as pool:
                list(pool.map(resize, [((39, 19), Image.BICUBIC, 3.0),
                                       ((80, 46), Image.BILINEAR, None),
                                       ((37, 18), Image.LANCZOS, None)]))

    def test_shared_preview_rejects_unsafe_geometry_alpha_hdr_and_full_size(self):
        for width, height, fmt in ((98, 66, 'yuv420p'), (97, 65, 'yuv420p'),
                                   (128, 65, 'yuv420p'), (128, 64, 'rgba'),
                                   (128, 64, 'yuva420p'), (128, 64, 'yuv444p12le')):
            with self.subTest(width=width, height=height, fmt=fmt):
                frame = av.VideoFrame(width, height, fmt)
                self.assertIsNone(self.decoder._shared_preview(frame, (17, 9)))
        frame = av.VideoFrame(128, 64, 'yuv420p')
        for target in ((128, 64), (256, 128)):
            self.assertIsNone(self.decoder._shared_preview(frame, target))
        with patch.object(self.decoder, 'stream', color_trc=16):
            self.assertIsNone(self.decoder._shared_preview(frame, (17, 9)))

    def test_padding_is_not_alpha_and_stride_is_validated(self):
        plane = bytearray((200, 10, 90, 0, 7, 8, 9, 234, 1, 2, 3, 4) * 3)
        class Plane(bytearray):
            line_size = 12
            buffer_size = len(plane)
        rgbx = SimpleNamespace(width=2, height=3, planes=[Plane(plane)])
        preview = NativePreview(rgbx)
        self.assertEqual(preview.to_image().tobytes(), bytes([200, 10, 90, 7, 8, 9]) * 3)
        rgbx.planes[0].line_size = 7
        with self.assertRaises(ValueError):
            NativePreview(rgbx)

    @unittest.skipUnless(SideDataContainer and hasattr(sys, 'getrefcount'), 'Requires PyAV view and CPython')
    def test_eviction_does_not_leave_decoder_surfaces_waiting_for_cyclic_gc(self):
        frame = self.frame()
        cache = NativeFrames()
        cache.configure(1024**2)
        source = NativeSource('unused', (), 0, None, ())
        references = sys.getrefcount(frame)
        cache.put(self, source, 0, frame)
        self.assertGreater(cache.bytes, 0)
        self.assertIsNone(frame_side_data(frame).get('DISPLAYMATRIX'))
        cache.discard(self)
        self.assertEqual(sys.getrefcount(frame), references)

    def test_native_planes_and_metadata_survive_eviction_without_losing_precision(self):
        cache = NativeFrames()
        cache.configure(2 * 1024**2)
        owner = object()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.av'
            path.write_bytes(b'original')
            source = NativeSource(str(path), NativeSource.signature(path), 0, None, (9, 1, 9, 16, None))
            for fmt in ('yuv420p10le', 'yuv422p10le', 'yuv444p12le', 'gbrp10le', 'rgba'):
                frame = av.VideoFrame(127, 65, fmt)
                frame.pts = 37
                for plane in frame.planes:
                    plane.update(np.arange(plane.buffer_size, dtype=np.uint8))
                cache.put(owner, source, 4, frame)
                original = cache.get(owner, 4)
                info = original.metadata
                self.assertEqual(info['format'], fmt)
                self.assertEqual(info['pts'], 37)
                self.assertEqual(info['stream_colors']['color_trc'], 16)
                self.assertEqual(info['strides'], tuple(p.line_size for p in frame.planes))
                self.assertEqual(info['components'][0][3], frame.format.components[0].bits)
                self.assertEqual(info['components'][-1][-1], fmt == 'rgba')
                self.assertGreaterEqual(cache.bytes, sum(p.buffer_size for p in frame.planes))
                self.assertTrue(all(p.readonly for p in original.planes))
                before = [bytes(p) for p in frame.planes]
                cache.configure(original.size_bytes - 1)
                self.assertEqual(cache.bytes, 0)
                self.assertEqual([bytes(p) for p in original.planes], before)
                cache.configure(2 * 1024**2)
            cache.put(owner, source, 4, frame)
            path.write_bytes(b'different file contents')
            with self.assertRaisesRegex(ValueError, 'changed'):
                cache.get(owner, 4)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_reuse_avoids_rewind_and_keeps_sources_and_thread_budgets_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = [Path(directory) / name for name in ('a.mp4', 'b.mp4')]
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=128x64:rate=10:duration=1', '-threads', '1',
                            '-c:v', 'libx264', str(first)], check=True, capture_output=True)
            shutil.copyfile(first, second)
            bank = DecoderBank(64 * 1024**2)
            try:
                with av.open(str(first)) as container:
                    reference = [f.to_image() for f in container.decode(video=0)]
                for path in (first, second):
                    with bank.lease(path, 10, False, 128 * 64, threads=3) as session:
                        frames = list(session.frames(0, 3, 1, lambda: False, buffer_images=True,
                                                     shared_preview=(31, 15)))
                        self.assertEqual(session.decoded, 4)
                        self.assertIsNone(session.native_frame(1))
                        self.assertEqual(session.native_frame(2).source.path, str(path))
                        self.assertTrue(all(isinstance(img, NativePreview) for _, img in frames))
                        self.assertEqual(frames[-1][1].to_image().tobytes(), reference[3].tobytes())
                    with bank.lease(path, 10, False, 128 * 64, threads=1, cpu_budget=4) as session:
                        self.assertEqual(session.threads, 3)
                        images = list(session.frames(2, 4, 1, lambda: False, buffer_images=True))
                        self.assertEqual([im.tobytes() for _, im in images],
                                         [im.tobytes() for im in reference[2:5]])
                        self.assertEqual((session.opens, session.decoded, session.seeks), (1, 5, 0))
                    with bank.lease(path, 10, False, 128 * 64, threads=1, cpu_budget=3) as session:
                        self.assertEqual(session.threads, 1)
                        self.assertIsNone(session.native_frame(4))
                self.assertEqual(len(bank.sessions), 2)
            finally:
                bank.close()
            self.assertEqual(bank.native_frames.bytes, 0)

    def test_lazy_crop_resize_and_explicit_conversion_keep_public_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'source.jpeg'
            frame=self.frame();expected=frame.to_image()
            image=self.decoder._buffered_image(frame)
            image.save(str(path),format='JPEG',quality=90)
            cache=PixelCache(1024**2);cache.put(str(path),image)
            source=LazyVideoImage(path,cache.get)
            tile=source.resize((20,16),Image.BICUBIC)
            self.assertEqual(tile.mode,'RGB')
            self.assertEqual(tile.tobytes(),expected.resize((20,16),Image.BICUBIC).tobytes())
            crop=source.crop((3,4,31,20))
            self.assertEqual(crop.mode,'RGB')
            self.assertEqual(crop.tobytes(),expected.crop((3,4,31,20)).tobytes())
            self.assertEqual(source.convert('RGBA').mode,'RGBA')
            cache.prune(set())
            self.assertEqual(image.convert('RGB').tobytes(),expected.tobytes())


class CacheIndexTests(unittest.TestCase):
    def consistent(self,cache):
        self.assertEqual(cache.bytes,sum(v[1] for v in cache.entries.values()))
        self.assertEqual(cache.priority_bytes,sum(v[1] for v in cache.entries.values() if v[3]))
        self.assertEqual(set(cache._raw)|set(cache._priority),set(cache.entries))
        self.assertFalse(set(cache._raw)&set(cache._priority))
        self.assertLessEqual(cache.bytes,cache.limit)

    def test_priority_replacements_lru_shrink_and_owner_pruning(self):
        cache=PixelCache(1200);image=Image.new('RGB',(10,10))
        cache.put('raw_a',image);cache.put('protected',image,owner='owner',priority=True)
        cache.put('raw_b',image);cache.get('raw_a');cache.put('raw_c',image)
        self.assertIsNone(cache.get('raw_b'))
        self.assertIs(cache.get('protected'),image)
        cache.put('raw_a',image,priority=True);self.consistent(cache)
        cache.put('raw_a',image,priority=False);self.consistent(cache)
        cache.prune({'owner'});self.consistent(cache)
        cache.configure(0);self.consistent(cache)
        cache.configure(800);cache.put('x',image,priority=True);cache.clear();self.consistent(cache)

    def test_mapped_stride_storage_counts_towards_byte_cap(self):
        image=Image.new('RGBX',(3,2));image._video_buffer_bytes=512
        cache=PixelCache(500)
        self.assertFalse(cache.put('padded',image))
        cache.configure(512);self.assertTrue(cache.put('padded',image))
        self.assertEqual(cache.bytes,512)

    def test_concurrent_put_get_prune_preserves_indexes_and_limits(self):
        cache=PixelCache(8000);image=Image.new('RGB',(10,10))
        def work(worker):
            for index in range(100):
                key=str((index+worker)%30)
                cache.put(key,image,priority=index%3==0)
                cache.get(str(index%30))
                if index%17==0:cache.prune({str(i) for i in range(25)})
        with ThreadPoolExecutor(8) as pool:list(pool.map(work,range(8)))
        self.consistent(cache)


if __name__=='__main__':unittest.main()
