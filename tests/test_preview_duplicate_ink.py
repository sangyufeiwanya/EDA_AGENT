from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from eda_agent.schematic_preview import rendered_page


class RenderedInkTests(unittest.TestCase):
    def test_exact_repaint_is_not_a_second_text_but_real_distinct_strokes_remain(self):
        def glyph(content, coordinates, transform=""):
            return (f'<g class="stroked-text" transform="{transform}"><desc>{content}</desc>'
                    f'<path d="{coordinates}"/></g>')
        original = glyph("C53", "M 90.5293 160.6628 L 90.5770 160.7104")
        with TemporaryDirectory() as folder:
            path = Path(folder, "sample.svg")
            path.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 297 210">' +
                            original + '<text opacity="0">C53</text>' + original +
                            glyph("C53", "M 90.53 160.66 L 90.5770 160.7104") +
                            glyph("VIN", "M 90.5293 160.6628 L 90.5770 160.7104") +
                            glyph("C53", "M 90.5293 160.6628 L 90.5770 160.7104", "translate(1 0)") +
                            '</svg>', encoding="utf-8")
            rendered = rendered_page(path)
        self.assertEqual([label for label, _ in rendered.text], ["C53", "C53", "VIN", "C53"])
