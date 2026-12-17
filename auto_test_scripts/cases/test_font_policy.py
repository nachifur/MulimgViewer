"""Regression checks for installed fonts, historical indices and PDF embedding."""
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'src'))

from mulimgviewer.src.config_values import ConfigurationStore
from mulimgviewer.src.render_layout import (bundled_title_fonts,
    legacy_browser_title_fonts, load_title_font, pdf_font_embedding_allowed,
    title_font_index)


class TitleFontPolicyTests(unittest.TestCase):
    def test_distributed_font_files_and_notices(self):
        fonts = bundled_title_fonts()
        self.assertEqual([p.name for p in fonts],
                         ['07_Fira-Code.ttf', '10_WenQuanYi-Micro-Hei.ttf'])
        directory = fonts[0].parent
        self.assertEqual(set(directory.glob('*.ttf')), set(fonts))
        self.assertFalse(list(directory.glob('*.ttc')))
        for name in ('NOTICE.txt', 'Fira-Code-OFL.txt', 'WenQuanYi-Apache-2.0.txt'):
            self.assertTrue((directory / name).is_file())
        for font in fonts:
            self.assertTrue(pdf_font_embedding_allowed(font))

    def test_old_numeric_and_named_preferences_map_to_existing_local_fonts(self):
        old = legacy_browser_title_fonts()
        self.assertEqual(len(old), 9)
        fallback = bundled_title_fonts()[-1]
        fonts = [('Times New Roman', '/installed/times.ttf'),
                 ('Arial Bold', '/installed/arialbd.ttf'),
                 ('WenQuanYi Micro Hei', str(fallback))]
        store = ConfigurationStore(Path('.'), fonts=fonts)
        for number, expected in ((1, 1), (7, 0), (8, 2), (0, 2)):
            document = {'output': {'title_font': number}}
            self.assertEqual(store._resolve_font(document, old)['output']['title_font'], expected)
        self.assertEqual(title_font_index(fonts, 'Arial Bold (bundled)'), 1)
        self.assertEqual(title_font_index(fonts, 'Missing font'), 2)

    def test_missing_selected_font_uses_offline_fallback(self):
        font, path = load_title_font(['/missing/title-font.ttf'], 0, 18)
        self.assertIn(Path(path), bundled_title_fonts())
        self.assertGreater(font.getbbox('MulimgViewer')[2], 0)

    def test_pdf_rejects_restricted_or_no_subsetting_fonts(self):
        source = bundled_title_fonts()[0].read_bytes()
        count = struct.unpack_from('>H', source, 4)[0]
        offset = next(struct.unpack_from('>I', source, 12 + 16 * i + 8)[0]
                      for i in range(count)
                      if source[12 + 16 * i:16 + 16 * i] == b'OS/2')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'font.ttf'
            for flags, allowed in ((0, True), (4, True), (8, True), (2, False),
                                   (0x100, False), (0x200, False)):
                data = bytearray(source)
                struct.pack_into('>H', data, offset + 8, flags)
                path.write_bytes(data)
                self.assertEqual(pdf_font_embedding_allowed(path), allowed, flags)
            path.write_bytes(b'not a font')
            self.assertFalse(pdf_font_embedding_allowed(path))

    def test_pdf_preserves_raster_title_without_embedding_restricted_font(self):
        from PIL import Image, ImageDraw
        from mulimgviewer.src.utils_img import ImgManager

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # An unavailable font cannot supply an embeddable face.
            manager = ImgManager()
            manager.pdf_title_layers = [
                {'font_path': str(root / 'unavailable.ttf'), 'visible': True}]
            target = root / 'title.pdf'
            with Image.new('RGB', (100, 40), 'white') as image:
                ImageDraw.Draw(image).text((4, 4), 'Title', fill='black')
                with patch('mulimgviewer.src.utils_img.TTFont') as register:
                    manager.save_pdf_with_vector_text(target, image)
                    register.assert_not_called()
            self.assertTrue(target.read_bytes().startswith(b'%PDF-'))
            self.assertNotIn(b'/FontFile', target.read_bytes())


if __name__ == '__main__':
    unittest.main()
