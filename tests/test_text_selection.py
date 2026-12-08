"""본문 드래그 선택: OCR 덩어리 유지, 빈 영역은 먼 단어로 스냅하지 않음."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from pdf_editor.document import PdfDocument
from pdf_editor.ocr import _mark_ocr_box, apply_ocr_lines
from pdf_editor.ocr_engine import OcrLine


def _blank_pdf(tmp: str, *, width: float = 595, height: float = 842) -> str:
    src = fitz.open()
    src.new_page(width=width, height=height)
    path = Path(tmp) / "blank.pdf"
    src.save(path)
    src.close()
    return str(path)


def _open(path: str) -> PdfDocument:
    document = PdfDocument()
    document.open_file(path)
    return document


class TextSelectionTests(unittest.TestCase):
    def test_empty_area_does_not_snap_to_distant_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            doc = _open(path)
            page = doc._doc[0]
            page.insert_text(fitz.Point(40, 60), "Hello", fontsize=12, fontname="helv")
            words = list(page.get_text("words") or [])
            self.assertTrue(words)
            idx = PdfDocument._word_index_at_point(words, fitz.Point(500, 700))
            self.assertEqual(idx, -1)
            page_rect, rects, text, selected = doc.get_text_block_selection(
                0, fitz.Point(500, 700), fitz.Point(520, 720), 1.0
            )
            self.assertIsNone(page_rect)
            self.assertEqual(text, "")
            self.assertEqual(selected, [])
            doc.close()

    def test_ocr_same_row_clusters_stay_selectable(self):
        """Same visual row, wide gap: both OCR clusters must remain selectable.

        _drop_detached_words used to keep only the largest cluster, so dragging
        on the smaller left cluster snapped to unrelated text.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            doc = _open(path)
            zoom = 180 / 72
            lines = [
                OcrLine(
                    text="대한 민국",
                    x=50 * zoom,
                    y=100 * zoom,
                    w=80 * zoom,
                    h=16 * zoom,
                    conf=0.9,
                ),
                OcrLine(
                    text="서울특별시",
                    x=200 * zoom,
                    y=100 * zoom,
                    w=100 * zoom,
                    h=16 * zoom,
                    conf=0.9,
                ),
                OcrLine(
                    text="문서번호",
                    x=50 * zoom,
                    y=200 * zoom,
                    w=70 * zoom,
                    h=16 * zoom,
                    conf=0.9,
                ),
            ]
            written = apply_ocr_lines(doc, 0, lines, zoom)
            self.assertEqual(written, 3)

            page_rect, _rects, text, selected = doc.get_text_block_selection(
                0, fitz.Point(55, 108), fitz.Point(120, 108), 1.0
            )
            self.assertIsNotNone(page_rect)
            self.assertIn("대한", text)
            self.assertNotIn("문서번호", text)
            self.assertGreaterEqual(len(selected), 1)

            _pr2, _r2, text2, _s2 = doc.get_text_block_selection(
                0, fitz.Point(210, 108), fitz.Point(290, 108), 1.0
            )
            self.assertIn("서울특별시", text2)
            doc.close()

    def test_drag_onto_word_from_empty_selects_that_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            doc = _open(path)
            page = doc._doc[0]
            page.insert_text(fitz.Point(40, 60), "Alpha", fontsize=14, fontname="helv")
            page_rect, _rects, text, selected = doc.get_text_block_selection(
                0, fitz.Point(200, 55), fitz.Point(45, 55), 1.0
            )
            self.assertIsNotNone(page_rect)
            self.assertIn("Alpha", text)
            self.assertEqual(len(selected), 1)
            doc.close()

    def test_same_row_drag_stays_in_hit_cluster(self):
        """Body drag on a row must not stretch into a detached margin OCR cluster."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            doc = _open(path)
            zoom = 180 / 72
            lines = [
                OcrLine(
                    text="본문 왼쪽 글자",
                    x=40 * zoom,
                    y=120 * zoom,
                    w=120 * zoom,
                    h=16 * zoom,
                    conf=0.95,
                ),
                OcrLine(
                    text="여백잡음",
                    x=420 * zoom,
                    y=120 * zoom,
                    w=60 * zoom,
                    h=16 * zoom,
                    conf=0.5,
                ),
            ]
            self.assertEqual(apply_ocr_lines(doc, 0, lines, zoom), 2)
            _pr, rects, text, selected = doc.get_text_block_selection(
                0, fitz.Point(45, 128), fitz.Point(150, 128), 1.0
            )
            self.assertIsNotNone(_pr)
            self.assertIn("본문", text)
            self.assertNotIn("여백잡음", text)
            self.assertTrue(selected)
            # Highlight band must not reach the margin cluster.
            right = max(x + w for x, _y, w, _h in rects)
            self.assertLess(right, 400)
            doc.close()

    def test_ocr_highlight_clips_to_detector_box(self):
        """Font-metric word boxes may spill past the OCR detector; highlights must not."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            doc = _open(path)
            zoom = 180 / 72
            box_w = 300.0
            lines = [
                OcrLine(
                    text="이 책을 준비하며 하나의 질문이 끈질기게 머릿속을 맴돌았다.",
                    x=72 * zoom,
                    y=200 * zoom,
                    w=box_w * zoom,
                    h=18 * zoom,
                    conf=0.9,
                ),
            ]
            self.assertEqual(apply_ocr_lines(doc, 0, lines, zoom), 1)
            page = doc._doc[0]
            words = list(page.get_text("words") or [])
            self.assertTrue(words)
            # Even if extracted words overrun the detector, the band must stop at it.
            ocr_right = 72.0 + box_w
            _pr, rects, text, selected = doc.get_text_block_selection(
                0, fitz.Point(80, 210), fitz.Point(ocr_right - 5, 210), 1.0
            )
            self.assertIsNotNone(_pr)
            self.assertTrue(selected)
            self.assertTrue(text.strip())
            right = max(x + w for x, _y, w, _h in rects)
            self.assertLessEqual(right, ocr_right + 1.0)
            doc.close()

    def test_existing_unspaced_ocr_selects_inside_a_word_and_preserves_markup_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _blank_pdf(tmp)
            # On an existing OCR page, the first invisible character is wider
            # than its visible counterpart and MuPDF treats the line as one word.
            with fitz.open(path) as source:
                page = source[0]
                page.insert_text((80, 120), "리삶에직접적인영향", fontname="korea", fontsize=16, render_mode=3)
                page.insert_text((80, 165), "Native selection", fontsize=12)
                _mark_ocr_box(page, fitz.Rect(80, 105, 170, 125))
                self.assertEqual(page.get_text("words")[0][4], "리삶에직접적인영향")
                source.saveIncr()

            doc = _open(path)
            try:
                start = fitz.Point(94, 115)
                end = fitz.Point(105, 115)
                for anchor, cursor in ((start, end), (end, start)):
                    page_rect, rects, text, units = doc.get_text_block_selection(0, anchor, cursor, 1.0)
                    self.assertEqual(text, "삶에")
                    self.assertEqual(len(rects), 1)
                    self.assertAlmostEqual(rects[0][0], 90, delta=1)
                    self.assertAlmostEqual(rects[0][0] + rects[0][2], 110, delta=1)

                self.assertTrue(doc.add_text_underline(0, page_rect, (1, 0.7, 0), selected_words=units))
                self.assertEqual([entry.text for entry in doc.get_text_markup_entries()], ["삶에"])
                _, _, text, _ = doc.get_text_block_selection(
                    0, fitz.Point(85, 160), fitz.Point(96, 160), 1.0
                )
                self.assertEqual(text, "Native")
            finally:
                doc.close()

    def test_ocr_character_selection_preserves_spaces_between_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = _open(_blank_pdf(tmp))
            try:
                lines = [OcrLine(text="리 삶에 직접적인", x=40, y=100, w=120, h=16, conf=0.9)]
                self.assertEqual(apply_ocr_lines(doc, 0, lines, 1.0), 1)
                _, _, text, _ = doc.get_text_block_selection(
                    0, fitz.Point(72, 108), fitz.Point(155, 108), 1.0
                )
                self.assertEqual(text, "삶에 직접적인")
            finally:
                doc.close()


if __name__ == "__main__":
    unittest.main()
