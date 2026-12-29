"""인쇄용 배치 PDF(printPdf) 엔진 연산 테스트."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from pdf_editor.document import PdfDocument
from pdf_editor.engine import _handle

PT_PER_MM = 72.0 / 25.4
MM_PER_PT = 25.4 / 72.0


def _open(path: str) -> PdfDocument:
    document = PdfDocument()
    document.open_file(path)
    return document


def _annot_count(document: PdfDocument) -> int:
    return sum(1 for page in document._doc for _ in PdfDocument._iter_page_annots(page))


def _red_box(page: fitz.Page, dpi: int = 72):
    pix = page.get_pixmap(dpi=dpi, annots=False)
    xs: list[int] = []
    ys: list[int] = []
    scale = dpi / 72.0
    for y in range(pix.height):
        for x in range(pix.width):
            red, green, blue = pix.pixel(x, y)[:3]
            if red > 200 and green < 40 and blue < 40:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return tuple(v / scale for v in (min(xs), min(ys), max(xs), max(ys)))


class PrintPdfTests(unittest.TestCase):
    def test_layout_keeps_text_highlight_and_leaves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "src.pdf"
            src = fitz.open()
            page = src.new_page(width=300, height=400)
            page.insert_text((40, 80), "hello-print", fontsize=18)
            page.add_highlight_annot(fitz.Rect(36, 62, 150, 86))
            ink = page.add_ink_annot([[(40, 160), (120, 190), (70, 220)]])
            ink.set_colors(stroke=(0, 0, 1))
            ink.update()
            src.save(src_path)
            src.close()

            document = _open(str(src_path))
            before = _annot_count(document)
            out = Path(tmp) / "print.pdf"
            # 용지 100x140 mm, 여백 10 mm, 쪽을 칸에 맞춤.
            page_w_mm = 300 * MM_PER_PT
            page_h_mm = 400 * MM_PER_PT
            cell = {"x": 10, "y": 10, "w": 80, "h": 120}
            scale = min(cell["w"] / page_w_mm, cell["h"] / page_h_mm)
            img_w = page_w_mm * scale
            img_h = page_h_mm * scale
            sheets = [
                {
                    "cells": [
                        {
                            "i": 0,
                            "cell": cell,
                            "rotated": False,
                            "img": {
                                "x": (cell["w"] - img_w) / 2,
                                "y": (cell["h"] - img_h) / 2,
                                "w": img_w,
                                "h": img_h,
                            },
                        }
                    ]
                }
            ]
            opened, result = _handle(
                document,
                True,
                {
                    "op": "printPdf",
                    "path": str(out),
                    "indices": [0],
                    "sheetMm": [100, 140],
                    "sheets": sheets,
                },
            )
            self.assertTrue(opened)
            self.assertEqual(result["sheets"], 1)
            self.assertTrue(out.is_file())
            self.assertEqual(_annot_count(document), before)
            self.assertIn("hello-print", document._doc[0].get_text())

            printed = fitz.open(out)
            try:
                self.assertEqual(printed.page_count, 1)
                self.assertAlmostEqual(printed[0].rect.width, 100 * PT_PER_MM, delta=0.6)
                self.assertAlmostEqual(printed[0].rect.height, 140 * PT_PER_MM, delta=0.6)
                self.assertIn("hello-print", printed[0].get_text())
                pix = printed[0].get_pixmap(dpi=72, annots=False)
                yellow = 0
                blue = 0
                for y in range(pix.height):
                    for x in range(pix.width):
                        red, green, blue_v = pix.pixel(x, y)[:3]
                        if red > 180 and green > 180 and blue_v < 160:
                            yellow += 1
                        if blue_v > 140 and red < 80 and green < 80:
                            blue += 1
                self.assertGreater(yellow, 20)
                self.assertGreater(blue, 8)
            finally:
                printed.close()
            document.close()

    def test_clockwise_rotation_moves_source_top_left_to_visual_top_right(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "land.pdf"
            src = fitz.open()
            page = src.new_page(width=200, height=100)
            page.draw_rect(fitz.Rect(0, 0, 20, 20), color=(1, 0, 0), fill=(1, 0, 0))
            src.save(src_path)
            src.close()

            document = _open(str(src_path))
            out = Path(tmp) / "print.pdf"
            # 칸 100x100 mm 안에, 돌린 뒤 세로로 긴 상자가 들어가게 가로 쪽을 90도 돌린다.
            page_w_mm = 200 * MM_PER_PT
            page_h_mm = 100 * MM_PER_PT
            cell = {"x": 0, "y": 0, "w": 100, "h": 100}
            scale = min(cell["w"] / page_h_mm, cell["h"] / page_w_mm)
            img_w = page_w_mm * scale
            img_h = page_h_mm * scale
            img = {
                "x": (cell["w"] - img_w) / 2,
                "y": (cell["h"] - img_h) / 2,
                "w": img_w,
                "h": img_h,
            }
            _handle(
                document,
                True,
                {
                    "op": "printPdf",
                    "path": str(out),
                    "indices": [0],
                    "sheetMm": [100, 100],
                    "sheets": [{"cells": [{"i": 0, "cell": cell, "rotated": True, "img": img}]}],
                },
            )
            printed = fitz.open(out)
            try:
                box = _red_box(printed[0])
                self.assertIsNotNone(box)
                # 시계 방향 90도면 원본 왼쪽 위 빨간 칸이 돌린 상자의 오른쪽 위에 온다.
                visual_left = (img["x"] + img["w"] / 2 - img["h"] / 2) * PT_PER_MM
                visual_top = (img["y"] + img["h"] / 2 - img["w"] / 2) * PT_PER_MM
                visual_right = visual_left + img["h"] * PT_PER_MM
                self.assertGreater(box[0], (visual_left + visual_right) / 2)
                self.assertLess(box[1], visual_top + 16)
                self.assertGreater(box[2], visual_right - 16)
            finally:
                printed.close()
            document.close()

    def test_overflow_is_clipped_to_the_cell(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "big.pdf"
            src = fitz.open()
            page = src.new_page(width=200, height=200)
            page.draw_rect(page.rect, color=None, fill=(1, 0, 0))
            src.save(src_path)
            src.close()

            document = _open(str(src_path))
            out = Path(tmp) / "print.pdf"
            cell = {"x": 20, "y": 20, "w": 40, "h": 40}
            _handle(
                document,
                True,
                {
                    "op": "printPdf",
                    "path": str(out),
                    "indices": [0],
                    "sheetMm": [80, 80],
                    "sheets": [
                        {
                            "cells": [
                                {
                                    "i": 0,
                                    "cell": cell,
                                    "rotated": False,
                                    "img": {"x": -10, "y": -10, "w": 60, "h": 60},
                                }
                            ]
                        }
                    ],
                },
            )
            printed = fitz.open(out)
            try:
                box = _red_box(printed[0])
                self.assertIsNotNone(box)
                self.assertGreaterEqual(box[0], 20 * PT_PER_MM - 1.5)
                self.assertGreaterEqual(box[1], 20 * PT_PER_MM - 1.5)
                self.assertLessEqual(box[2], 60 * PT_PER_MM + 1.5)
                self.assertLessEqual(box[3], 60 * PT_PER_MM + 1.5)
                # 여백(칸 밖)은 빨갛지 않다.
                pix = printed[0].get_pixmap(dpi=72, annots=False)
                self.assertEqual(pix.pixel(8, 8)[:3], (255, 255, 255))
            finally:
                printed.close()
            document.close()

    def test_two_pages_share_one_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "two.pdf"
            src = fitz.open()
            left = src.new_page(width=200, height=280)
            left.insert_text((20, 40), "LEFT", fontsize=16)
            right = src.new_page(width=200, height=280)
            right.insert_text((20, 40), "RIGHT", fontsize=16)
            src.save(src_path)
            src.close()

            document = _open(str(src_path))
            out = Path(tmp) / "print.pdf"
            sheets = [
                {
                    "cells": [
                        {
                            "i": 0,
                            "cell": {"x": 5, "y": 5, "w": 90, "h": 130},
                            "rotated": False,
                            "img": {"x": 5, "y": 5, "w": 80, "h": 112},
                        },
                        {
                            "i": 1,
                            "cell": {"x": 105, "y": 5, "w": 90, "h": 130},
                            "rotated": False,
                            "img": {"x": 5, "y": 5, "w": 80, "h": 112},
                        },
                    ]
                }
            ]
            _handle(
                document,
                True,
                {
                    "op": "printPdf",
                    "path": str(out),
                    "indices": [0, 1],
                    "sheetMm": [200, 140],
                    "sheets": sheets,
                },
            )
            printed = fitz.open(out)
            try:
                self.assertEqual(printed.page_count, 1)
                text = printed[0].get_text()
                self.assertIn("LEFT", text)
                self.assertIn("RIGHT", text)
            finally:
                printed.close()
            document.close()

    def test_rejects_bad_requests_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "src.pdf"
            src = fitz.open()
            src.new_page(width=200, height=200)
            src.save(src_path)
            src.close()
            document = _open(str(src_path))
            out = Path(tmp) / "print.pdf"
            sheets = [
                {
                    "cells": [
                        {
                            "i": 0,
                            "cell": {"x": 0, "y": 0, "w": 100, "h": 100},
                            "rotated": False,
                            "img": {"x": 0, "y": 0, "w": 100, "h": 100},
                        }
                    ]
                }
            ]
            with self.assertRaises(ValueError):
                _handle(document, True, {"op": "printPdf", "path": str(out), "indices": [4], "sheetMm": [100, 100], "sheets": sheets})
            with self.assertRaises(ValueError):
                _handle(
                    document,
                    True,
                    {"op": "printPdf", "path": str(Path(tmp) / "missing" / "print.pdf"), "indices": [0], "sheetMm": [100, 100], "sheets": sheets},
                )
            with self.assertRaises(ValueError):
                _handle(document, False, {"op": "printPdf", "path": str(out), "indices": [0], "sheetMm": [100, 100], "sheets": sheets})
            self.assertFalse(out.exists())
            document.close()


if __name__ == "__main__":
    unittest.main()
