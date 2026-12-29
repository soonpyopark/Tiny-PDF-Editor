"""인쇄 미리보기와 같은 배치로 임시 PDF 를 만든다.

원본 문서는 바꾸지 않는다. 강조·밑줄은 Tiny 화면과 같은 모양으로 내용에 그리고,
나머지 보이는 주석과 양식은 내용에 합친 뒤 용지 위에 올린다.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf as fitz

from pdf_editor.document import PdfDocument

_PT_PER_MM = 72.0 / 25.4
# 미리보기 밑줄 두께(화면 배율 1에서 약 2px)에 가깝게 둔다.
_UNDERLINE_WIDTH_PT = 1.5


def _num(value, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"인쇄 배치 값({name})이 올바르지 않습니다.") from exc
    if number != number:  # NaN
        raise ValueError(f"인쇄 배치 값({name})이 올바르지 않습니다.")
    return number


def _rect_mm(box: dict, name: str) -> fitz.Rect:
    if not isinstance(box, dict):
        raise ValueError(f"인쇄 배치 값({name})이 올바르지 않습니다.")
    x = _num(box.get("x"), f"{name}.x")
    y = _num(box.get("y"), f"{name}.y")
    w = _num(box.get("w"), f"{name}.w")
    h = _num(box.get("h"), f"{name}.h")
    if w <= 0 or h <= 0:
        raise ValueError(f"인쇄 배치 값({name})의 크기가 올바르지 않습니다.")
    return fitz.Rect(x * _PT_PER_MM, y * _PT_PER_MM, (x + w) * _PT_PER_MM, (y + h) * _PT_PER_MM)


def _flatten_for_print(doc: fitz.Document) -> None:
    """주석을 쪽 내용에 합친다. 강조·밑줄은 MuPDF 모양 대신 Tiny 기하를 쓴다."""
    skip = PdfDocument._ANNOT_SKIP_FLAGS
    markup = PdfDocument._MARKUP_ANNOT_TYPES
    alpha = PdfDocument._MARKUP_HIGHLIGHT_ALPHA
    for page in doc:
        pending: list[fitz.Annot] = []
        for annot in list(PdfDocument._iter_page_annots(page)):
            try:
                annot_type = annot.type[0] if annot.type else -1
                flags = int(annot.flags or 0)
            except (RuntimeError, ValueError, TypeError):
                continue
            if flags & skip:
                pending.append(annot)
                continue
            if annot_type not in markup:
                continue
            colors = annot.colors or {}
            stroke = colors.get("stroke") or colors.get("fill")
            quads = PdfDocument._highlight_annot_quad_rects(annot)
            if annot_type == fitz.PDF_ANNOT_HIGHLIGHT:
                rgb = tuple(float(v) for v in (stroke or (1.0, 1.0, 0.0))[:3])
                for quad in quads:
                    if quad.is_empty or quad.is_infinite:
                        continue
                    page.draw_rect(quad, color=None, fill=rgb, fill_opacity=alpha, overlay=True, width=0)
            else:
                rgb = tuple(float(v) for v in (stroke or (1.0, 0.0, 0.0))[:3])
                for quad in quads:
                    if quad.is_empty or quad.is_infinite:
                        continue
                    page.draw_line(
                        fitz.Point(quad.x0, quad.y1),
                        fitz.Point(quad.x1, quad.y1),
                        color=rgb,
                        width=_UNDERLINE_WIDTH_PT,
                        overlay=True,
                    )
            pending.append(annot)
        for annot in pending:
            try:
                page.delete_annot(annot)
            except Exception:
                continue
    doc.bake(annots=True, widgets=True)


def _place_cell(sheet: fitz.Page, source: fitz.Document, page_index: int, cell: dict) -> None:
    cell_box = cell.get("cell") if isinstance(cell, dict) else None
    img_box = cell.get("img") if isinstance(cell, dict) else None
    cell_rect = _rect_mm(cell_box, "cell")
    img = img_box if isinstance(img_box, dict) else None
    if img is None:
        raise ValueError("인쇄 배치 값(img)이 올바르지 않습니다.")
    img_x = _num(img.get("x"), "img.x")
    img_y = _num(img.get("y"), "img.y")
    img_w = _num(img.get("w"), "img.w")
    img_h = _num(img.get("h"), "img.h")
    if img_w <= 0 or img_h <= 0:
        raise ValueError("인쇄 배치 값(img)의 크기가 올바르지 않습니다.")
    rotated = bool(cell.get("rotated"))

    # 미리보기와 같이, 칸 밖으로 나간 부분은 칸 크기 쪽에 올려 자른다.
    stamp = fitz.open()
    try:
        tile = stamp.new_page(width=cell_rect.width, height=cell_rect.height)
        if rotated:
            # CSS rotate(90deg) 와 같이 시계 방향으로 돌린다. 중심은 돌리기 전 상자와 같다.
            cx = img_x + img_w / 2
            cy = img_y + img_h / 2
            visual_w = img_h
            visual_h = img_w
            target = fitz.Rect(
                (cx - visual_w / 2) * _PT_PER_MM,
                (cy - visual_h / 2) * _PT_PER_MM,
                (cx + visual_w / 2) * _PT_PER_MM,
                (cy + visual_h / 2) * _PT_PER_MM,
            )
            tile.show_pdf_page(target, source, page_index, rotate=-90)
        else:
            target = fitz.Rect(
                img_x * _PT_PER_MM,
                img_y * _PT_PER_MM,
                (img_x + img_w) * _PT_PER_MM,
                (img_y + img_h) * _PT_PER_MM,
            )
            tile.show_pdf_page(target, source, page_index)
        sheet.show_pdf_page(cell_rect, stamp, 0)
    finally:
        stamp.close()


def write_print_pdf(
    source: fitz.Document,
    path: str | Path,
    indices: list[int],
    sheet_mm: list | tuple,
    sheets: list,
) -> dict:
    """선택 쪽을 배치한 인쇄용 PDF 를 *path* 에 쓴다. *source* 는 바꾸지 않는다."""
    target = Path(path)
    if not target.parent.is_dir():
        raise ValueError("인쇄용 PDF 를 쓸 폴더가 올바르지 않습니다.")
    if not isinstance(indices, list) or not indices:
        raise ValueError("인쇄할 쪽이 없습니다.")
    page_indices: list[int] = []
    for raw in indices:
        try:
            index = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("페이지 번호가 올바르지 않습니다.") from exc
        if index < 0 or index >= source.page_count:
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        page_indices.append(index)
    if not isinstance(sheet_mm, (list, tuple)) or len(sheet_mm) != 2:
        raise ValueError("인쇄 용지 크기가 올바르지 않습니다.")
    sheet_w = _num(sheet_mm[0], "sheetMm.w")
    sheet_h = _num(sheet_mm[1], "sheetMm.h")
    if sheet_w <= 0 or sheet_h <= 0:
        raise ValueError("인쇄 용지 크기가 올바르지 않습니다.")
    if not isinstance(sheets, list) or not sheets:
        raise ValueError("인쇄할 장이 없습니다.")

    before_annots = sum(1 for page in source for _ in PdfDocument._iter_page_annots(page))
    prepared = fitz.open()
    output = fitz.open()
    try:
        prepared.insert_pdf(source)
        _flatten_for_print(prepared)
        sheet_w_pt = sheet_w * _PT_PER_MM
        sheet_h_pt = sheet_h * _PT_PER_MM
        for sheet in sheets:
            if not isinstance(sheet, dict) or not isinstance(sheet.get("cells"), list):
                raise ValueError("인쇄 배치 값이 올바르지 않습니다.")
            page = output.new_page(width=sheet_w_pt, height=sheet_h_pt)
            for cell in sheet["cells"]:
                if not isinstance(cell, dict):
                    raise ValueError("인쇄 배치 값이 올바르지 않습니다.")
                try:
                    slot = int(cell.get("i"))
                except (TypeError, ValueError) as exc:
                    raise ValueError("인쇄할 쪽 번호가 올바르지 않습니다.") from exc
                if slot < 0 or slot >= len(page_indices):
                    raise ValueError("인쇄할 쪽 번호가 올바르지 않습니다.")
                _place_cell(page, prepared, page_indices[slot], cell)
        output.save(str(target), garbage=1, deflate=True)
    finally:
        prepared.close()
        output.close()

    after_annots = sum(1 for page in source for _ in PdfDocument._iter_page_annots(page))
    if after_annots != before_annots:
        raise RuntimeError("인쇄 준비 중 원본 주석이 바뀌었습니다.")
    return {"path": str(target), "sheets": len(sheets), "pages": len(page_indices)}
