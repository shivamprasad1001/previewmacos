"""Tests for editing existing PDF text content while preserving style and colors by default."""

import os
import tempfile
import unittest
import pymupdf

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QPointF

from preview.core.annotations import AnnotationType
from preview.core.document import Document
from preview.ui.pdf_text_edit_dialog import PdfTextEditDialog
from preview.ui.markup_toolbar import MarkupToolbar

app = QApplication.instance()
if not app:
    app = QApplication([])


class TestPdfTextEdit(unittest.TestCase):

    def test_01_detect_and_edit_pdf_text_preserves_style_and_colors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "styled.pdf")
            doc_pdf = pymupdf.open()
            page = doc_pdf.new_page(width=400, height=200)
            # Colored background banner (light blue: 0.8, 0.9, 1.0 -> ~204, 230, 255)
            page.draw_rect(pymupdf.Rect(20, 30, 360, 90), color=None, fill=(0.8, 0.9, 1.0))
            # Bold red text inside banner
            page.insert_text(
                pymupdf.Point(40, 65),
                "Original Title",
                fontname="hebo",
                fontsize=18,
                color=(0.8, 0.1, 0.1),
            )
            doc_pdf.save(pdf_path)
            doc_pdf.close()

            doc = Document(pdf_path)
            spans = doc.get_pdf_text_spans(0)
            self.assertEqual(len(spans), 1)
            s = spans[0]
            self.assertEqual(s["text"], "Original Title")
            self.assertAlmostEqual(s["size"], 18.0, delta=0.5)
            self.assertTrue(s["is_bold"])
            self.assertFalse(s["is_italic"])
            # Red text color (~204, 25, 25)
            self.assertGreater(s["color"][0], 180)
            self.assertLess(s["color"][1], 50)

            # Hit-test with background sampling
            bx0, by0, bx1, by1 = s["bbox"]
            hit = doc.get_pdf_text_span_at(0, QPointF((bx0 + bx1) / 2, (by0 + by1) / 2), include_bg=True)
            self.assertIsNotNone(hit)
            # Sampled background should be light blue (~204, 230, 255), not pure white
            self.assertLess(hit["bg_color"][0], 220)
            self.assertGreater(hit["bg_color"][2], 240)

            # Edit text keeping detected style & colors by default
            res = doc.edit_pdf_text(
                page_idx=0,
                bbox=hit["bbox"],
                origin=hit["origin"],
                new_text="Updated Title",
                font_name=hit["font"],
                font_size=hit["size"],
                text_color=hit["color"],
                bg_color=hit["bg_color"],
                is_bold=hit["is_bold"],
                is_italic=hit["is_italic"],
            )
            self.assertIsNotNone(res)
            before_bytes, after_bytes = res

            new_spans = doc.get_pdf_text_spans(0)
            self.assertEqual(len(new_spans), 1)
            ns = new_spans[0]
            self.assertEqual(ns["text"], "Updated Title")
            self.assertAlmostEqual(ns["size"], 18.0, delta=0.5)
            self.assertTrue(ns["is_bold"])
            self.assertGreater(ns["color"][0], 180)
            self.assertLess(ns["color"][1], 50)

            # Undo restores original text; Redo re-applies updated text
            doc.restore_pdf_bytes(before_bytes, 0)
            self.assertEqual(doc.get_pdf_text_spans(0)[0]["text"], "Original Title")
            doc.restore_pdf_bytes(after_bytes, 0)
            self.assertEqual(doc.get_pdf_text_spans(0)[0]["text"], "Updated Title")

    def test_02_dialog_defaults_to_original_style_and_colors(self):
        span = {
            "text": "Hello",
            "font": "Times-BoldItalic",
            "size": 14.5,
            "is_bold": True,
            "is_italic": True,
            "color": (12, 120, 210),
            "bg_color": (245, 240, 200),
        }
        dlg = PdfTextEditDialog(span)
        res = dlg.get_result()
        self.assertEqual(res["text"], "Hello")
        self.assertAlmostEqual(res["font_size"], 14.5, places=1)
        self.assertTrue(res["is_bold"])
        self.assertTrue(res["is_italic"])
        self.assertEqual(res["text_color"], (12, 120, 210))
        self.assertEqual(res["bg_color"], (245, 240, 200))

        # Modify and reset
        dlg.size_spin.setValue(24.0)
        dlg.bold_btn.setChecked(False)
        dlg._reset_style()
        res_reset = dlg.get_result()
        self.assertAlmostEqual(res_reset["font_size"], 14.5, places=1)
        self.assertTrue(res_reset["is_bold"])

    def test_03_toolbar_exposes_edit_pdf_text_button(self):
        tb = MarkupToolbar()
        tb.update_theme("Dark")
        self.assertTrue(hasattr(tb, "edit_pdf_text_btn"))
        self.assertFalse(tb.edit_pdf_text_btn.icon().isNull())
        emitted = []
        tb.tool_changed.connect(emitted.append)
        tb.edit_pdf_text_btn.click()
        self.assertIn(AnnotationType.EDIT_TEXT, emitted)

    def test_04_sign_icon_line_style_popup_and_save_dialog_responsive(self):
        from PyQt6.QtWidgets import QToolButton, QWidget
        from preview.ui.save_dialog import MacSaveConfirmationDialog

        tb = MarkupToolbar()
        tb.update_theme("Dark")
        self.assertEqual(tb.sign_btn.property("icon_name"), "signature")
        self.assertFalse(tb.sign_btn.icon().isNull())
        self.assertEqual(tb.width_btn.popupMode(), QToolButton.ToolButtonPopupMode.InstantPopup)

        parent = QWidget()
        parent.resize(390, 500)
        dlg = MacSaveConfirmationDialog("very_long_filename_without_any_spaces_at_all_1234567890.pdf", parent=parent)
        dlg.show()
        self.assertLessEqual(dlg.width(), 390)
        self.assertGreaterEqual(dlg.width(), 340)
        self.assertIn("…", dlg.title_label.text())
        self.assertGreaterEqual(dlg.title_label.height(), dlg.title_label.heightForWidth(dlg.title_label.width()))
        dlg.close()

    def test_05_stroke_style_renders_dashed_and_dotted_lines(self):
        from PyQt6.QtGui import QImage, QPainter, QColor
        from PyQt6.QtCore import Qt
        from preview.core.annotations import AnnotationItem, AnnotationType

        def _render_line(style: str) -> QImage:
            img = QImage(120, 20, QImage.Format.Format_ARGB32)
            img.fill(Qt.GlobalColor.transparent)
            p = QPainter(img)
            item = AnnotationItem(AnnotationType.LINE)
            item.points = [QPointF(5, 10), QPointF(115, 10)]
            item.stroke_color = QColor("#ff0000")
            item.stroke_width = 2.0
            item.stroke_style = style
            item.draw(p, zoom=1.0)
            p.end()
            return img

        solid_img = _render_line("solid")
        dash_img = _render_line("dash")
        dot_img = _render_line("dot")

        solid_alpha = sum(1 for x in range(10, 110) if solid_img.pixelColor(x, 10).alpha() > 0)
        dash_alpha = sum(1 for x in range(10, 110) if dash_img.pixelColor(x, 10).alpha() > 0)
        dot_alpha = sum(1 for x in range(10, 110) if dot_img.pixelColor(x, 10).alpha() > 0)

        self.assertEqual(solid_alpha, 100)
        self.assertLess(dash_alpha, solid_alpha)
        self.assertLess(dot_alpha, dash_alpha)


if __name__ == "__main__":
    unittest.main()
