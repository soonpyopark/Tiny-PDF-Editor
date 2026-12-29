"""Headless PDF engine for Tiny PDF Editor Neo.

One JSON object per stdin line, one JSON object per stdout line. The Electron
host (``neo-app``) owns the UI, the virtual printer and the print-spool watcher;
this process only does document work.
"""

from __future__ import annotations

import base64
import json
import queue
import re
import sys
import threading
import uuid
from pathlib import Path

import fitz

from pdf_editor.image_stamp import (
    apply_patch,
    natural_aspect,
    normalize_params,
    normalize_source,
    preview_png,
    transformed_size,
)
from pdf_editor.document import (
    OptimizeSizeOptions,
    PdfDocument,
    PdfPasswordRejected,
    PdfPasswordRequired,
    configure_mupdf_messages,
)
from pdf_editor.page_numbers import PageNumberOptions
from pdf_editor.print_compose import write_print_pdf
from pdf_editor.signature_stamp import (
    SignatureStampHit,
    StampPlacementMemory,
    crop_alpha_bbox,
    knockout_white_rgba,
    reinforce_signature_ink,
    remember_stamp_placement,
    stamp_rect_from_memory,
)

_MAX_ZOOM = 5.0
_MIN_ZOOM = 0.2
# 인쇄용 렌더링 상한 (600dpi 까지). 화면 렌더링 상한(_MAX_ZOOM)보다 높다.
_PRINT_MAX_ZOOM = 8.4
_PRINT_PNG_LIMIT = 4 * 1024 * 1024
_THUMB_WIDTH = 200

# MuPDF 이미지/렌더 캐시는 기본 상한이 256MB 라서, 이미지가 많은 문서를 넘기면 엔진이 그만큼 커진다.
# PyMuPDF 는 상한 설정도 캐시 크기 조회도 지원하지 않아서(store_size() 는 항상 None),
# 렌더링이 끝났을 때 엔진 프로세스 메모리가 한도를 넘었으면 캐시를 비운다.
_MEMORY_SOFT_LIMIT = 160 * 1024 * 1024
# 프로세스 메모리를 읽을 수 없는 환경(Windows 가 아님)에서는 렌더링 N 회마다 비운다.
_FLUSH_EVERY_RENDERS = 24
_renders_since_flush = 0


def _process_memory() -> int | None:
    """현재 프로세스 작업 집합(바이트). 읽을 수 없으면 None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _Counters()
        counters.cb = ctypes.sizeof(_Counters)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return None
        return int(counters.WorkingSetSize)
    except Exception:
        return None


def _trim_store() -> None:
    global _renders_since_flush
    try:
        _renders_since_flush += 1
        used = _process_memory()
        if used is not None:
            flush = used > _MEMORY_SOFT_LIMIT
        else:
            flush = _renders_since_flush >= _FLUSH_EVERY_RENDERS
        if flush:
            fitz.TOOLS.store_shrink(100)
            _renders_since_flush = 0
    except Exception:  # 캐시 정리는 부가 기능 — 렌더링 결과를 막지 않는다
        pass


def _write(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# 지금 처리 중인 요청 id. 진행 로그(type=log)를 같은 id 로 보내서 UI 터미널에 쌓는다.
_active_request_id = None


def _log(message: str) -> None:
    """Stream one progress line for the running request (does not finish it)."""
    _write({"type": "log", "id": _active_request_id, "message": str(message)})


class _OperationCancelled(BaseException):
    """작업 도중 사용자가 취소했다. 문서는 아직 바뀌지 않은 단계에서만 던진다 (BaseException: 안쪽 `except Exception` 이 삼키지 못하게)."""


# 사용자가 [취소] 를 누르면 stdin 읽기 스레드가 이 표시를 켠다. 긴 작업은 파일·쪽 사이에서 확인하고 멈춘다.
_cancel_event = threading.Event()
# 지금 처리 중인 요청의 종류(op). 진행 알림에 같이 실어 화면이 어떤 작업인지 알 수 있게 한다.
_active_request_op = ""


def _cancelled() -> bool:
    return _cancel_event.is_set()


def _progress(current: int, total: int, label: str = "") -> None:
    """Report progress of the running request: `current` of `total` units done, `label` = what is being processed."""
    _write(
        {
            "type": "progress",
            "id": _active_request_id,
            "op": _active_request_op,
            "current": int(current),
            "total": int(total),
            "label": str(label),
        }
    )


def _image_progress_logger():
    last = {"text": ""}

    def report(current: int, total: int) -> None:
        text = f"  이미지 재압축 중... {current}/{total}"
        if text != last["text"]:
            last["text"] = text
            _log(text)

    return report


def _summary(doc: PdfDocument, opened: bool) -> dict:
    if not opened:
        return {"open": False, "name": "", "path": None, "pageCount": 0, "modified": False}
    return {
        "open": True,
        "name": doc.display_name,
        "path": doc.source_path,
        "pageCount": doc.page_count,
        "modified": doc.modified,
        "passwordProtected": doc.has_password_protection(),
    }


def _pii_preview_rects(doc: PdfDocument, hit) -> list[list[float]]:
    """Hit rectangles as 0..1 ratios of the page, for the review overlay."""
    from pdf_editor.pii_remove import tightened_hit_rects

    page = doc.get_page_rect(hit.page_index)
    width = max(1.0, float(page.width))
    height = max(1.0, float(page.height))
    return [
        [
            (rect.x0 - page.x0) / width,
            (rect.y0 - page.y0) / height,
            (rect.x1 - page.x0) / width,
            (rect.y1 - page.y0) / height,
        ]
        for rect in tightened_hit_rects(hit)
    ]


def _require_open(opened: bool) -> None:
    if not opened:
        raise ValueError("열린 문서가 없습니다.")


# 서명 넣기: 쪽마다 마지막 위치·크기를 기억해 다음 서명을 같은 자리에 놓는다(원본 StampPlacementMemory).
_stamp_memory: dict[str, StampPlacementMemory | None] = {"value": None}
# 기존 서명을 편집하려고 잠시 걷어낸 동안의 상태. 취소하면 이 값으로 되돌린다.
_signature_lift: dict = {"active": False, "modified": False}


def _prepare_signature(data: bytes) -> tuple[bytes, int, int]:
    """서명 이미지를 원본 앱과 같은 규칙으로 다듬는다: 흰 배경 투명화 → 연한 잉크 보강 → 빈 여백 자르기."""
    import io

    import numpy as np
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as src:
            rgba = np.array(src.convert("RGBA"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("이미지를 읽지 못했습니다.") from exc
    if rgba.shape[0] < 2 or rgba.shape[1] < 2:
        raise ValueError("이미지가 너무 작습니다.")
    rgba = reinforce_signature_ink(knockout_white_rgba(rgba))
    cropped = crop_alpha_bbox(rgba)
    if cropped is None:
        raise ValueError("서명으로 쓸 내용이 없는 이미지입니다. (전부 흰색입니다.)")
    height, width = cropped.shape[:2]
    buf = io.BytesIO()
    Image.fromarray(cropped, "RGBA").save(buf, format="PNG")
    return buf.getvalue(), int(width), int(height)


# 이미지 넣기: 확정 전 원본을 잠깐 쥐고 있는 곳 (미리보기를 바꿀 때마다 원본을 다시 주고받지 않도록).
_image_sessions: dict[str, bytes] = {}
_IMAGE_SESSION_LIMIT = 8


def _image_session_put(source: bytes) -> str:
    token = uuid.uuid4().hex
    _image_sessions[token] = source
    while len(_image_sessions) > _IMAGE_SESSION_LIMIT:
        _image_sessions.pop(next(iter(_image_sessions)))
    return token


def _image_session_get(token: str) -> bytes:
    source = _image_sessions.get(token)
    if source is None:
        raise ValueError("이미지 편집 정보가 만료되었습니다. 다시 넣어 주세요.")
    return source


def _prepare_placed_image(data: bytes) -> tuple[bytes, str, int, int]:
    """이미지 넣기용 원본 정리 (image_stamp.normalize_source). 반환: (바이트, mime, 가로 px, 세로 px)"""
    return normalize_source(data)


def _placed_image_rect(page: fitz.Rect, width: int, height: int) -> fitz.Rect:
    """처음 놓을 자리: 쪽 가운데. 쪽 가로의 20~50%, 세로는 60% 이내로 비율을 지킨다."""
    aspect = max(1, width) / max(1, height)
    target_w = min(page.width * 0.5, max(page.width * 0.2, width * 0.75))
    target_h = target_w / aspect
    max_h = page.height * 0.6
    if target_h > max_h:
        target_h = max_h
        target_w = target_h * aspect
    # 아주 가늘어도(예: 1:10) 쪽 밖으로 나가지 않게 최소 가로만 8pt 로 둔다.
    target_w = max(8.0, target_w)
    target_h = target_w / aspect
    cx = (page.x0 + page.x1) / 2
    cy = (page.y0 + page.y1) / 2
    return fitz.Rect(cx - target_w / 2, cy - target_h / 2, cx + target_w / 2, cy + target_h / 2)


def _apply_launcher(req: dict[str, Any]) -> None:
    """파일 연결 대상을 엔진이 아니라 앱(Neo) 실행 파일로 맞춘다."""
    from pdf_editor.windows_file_assoc import set_launcher

    launcher = req.get("launcher")
    if isinstance(launcher, dict):
        set_launcher(launcher.get("exe"), launcher.get("command"))


def _rect_list(rect: fitz.Rect) -> list[float]:
    return [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]


def _page_box(page: fitz.Rect) -> list[float]:
    """쪽 MediaBox [x0, y0, width, height]. 오버레이가 원점 보정에 쓴다."""
    return [float(page.x0), float(page.y0), float(page.width), float(page.height)]


def _rect_from_list(raw) -> fitz.Rect:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise ValueError("서명 위치가 올바르지 않습니다.")
    return fitz.Rect(*(float(value) for value in raw))


def _signature_hit_json(hit: SignatureStampHit) -> dict:
    return {
        "pageIndex": hit.page_index,
        "annotXref": hit.annot_xref,
        "imageId": hit.image_id,
        "rect": _rect_list(hit.rect),
        "width": hit.width,
        "height": hit.height,
        "imageXref": hit.image_xref,
        "png": base64.b64encode(hit.png_bytes).decode("ascii"),
    }


def _signature_hit_from_json(raw) -> SignatureStampHit:
    if not isinstance(raw, dict):
        raise ValueError("서명 정보가 없습니다.")
    xref = raw.get("imageXref")
    return SignatureStampHit(
        page_index=int(raw["pageIndex"]),
        annot_xref=int(raw["annotXref"]),
        image_id=str(raw.get("imageId") or ""),
        rect=_rect_from_list(raw.get("rect")),
        width=int(raw.get("width") or 1),
        height=int(raw.get("height") or 1),
        png_bytes=b"",
        image_xref=int(xref) if xref else None,
    )


def _indices(req: dict, *, fallback: list[int] | None = None) -> list[int]:
    raw = req.get("indices")
    if raw is None:
        return list(fallback or [])
    return [int(value) for value in raw]


def _png(pix) -> dict:
    try:
        data = pix.tobytes("png")
        return {
            "png": base64.b64encode(data).decode("ascii"),
            "width": int(pix.width),
            "height": int(pix.height),
        }
    finally:
        pix = None


def _page_number_options(raw: dict | None) -> PageNumberOptions:
    data = raw if isinstance(raw, dict) else {}
    color = data.get("colorRgb") or data.get("color_rgb") or (0, 0, 0)
    background = data.get("backgroundRgb") or data.get("background_rgb") or (1, 1, 1)
    return PageNumberOptions(
        position=str(data.get("position") or "bottom_center"),
        style=str(data.get("style") or "arabic"),
        add_hyphens=bool(data.get("addHyphens", data.get("add_hyphens", True))),
        prefix=str(data.get("prefix") or ""),
        suffix=str(data.get("suffix") or ""),
        start_page=int(data.get("startPage", data.get("start_page", 1)) or 1),
        end_page=int(data.get("endPage", data.get("end_page", 0)) or 0),
        start_number=int(data.get("startNumber", data.get("start_number", 1)) or 1),
        font_size=float(data.get("fontSize", data.get("font_size", 12)) or 12),
        color_rgb=(float(color[0]), float(color[1]), float(color[2])),
        background_rgb=(float(background[0]), float(background[1]), float(background[2])),
        background_transparent=bool(
            data.get("backgroundTransparent", data.get("background_transparent", False))
        ),
        margin_x_mm=float(data.get("marginXmm", data.get("margin_x_mm", 12)) or 12),
        margin_y_mm=float(data.get("marginYmm", data.get("margin_y_mm", 10)) or 10),
    )


def _export_folder_name(display_name: str) -> str:
    """내보내기 폴더 이름에서 Windows 금지 문자를 치환한다."""
    base = str(display_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    lower = base.lower()
    for ext in (".pdf", ".png", ".jpg", ".jpeg"):
        if lower.endswith(ext):
            base = base[: -len(ext)]
            break
    base = base.strip() or "문서"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).rstrip(" .")
    return cleaned or "문서"


def _page_number_options_payload(options: PageNumberOptions) -> dict:
    """_page_number_options 의 역변환. 대화상자 입력 키(camelCase)와 맞춘다."""
    return {
        "position": options.position,
        "style": options.style,
        "addHyphens": options.add_hyphens,
        "prefix": options.prefix,
        "suffix": options.suffix,
        "startPage": options.start_page,
        "endPage": options.end_page,
        "startNumber": options.start_number,
        "fontSize": options.font_size,
        "colorRgb": list(options.color_rgb),
        "backgroundRgb": list(options.background_rgb),
        "backgroundTransparent": options.background_transparent,
        "marginXmm": options.margin_x_mm,
        "marginYmm": options.margin_y_mm,
    }


_PREVIEW_WIDTH = 240


def _markup_point(raw, page_rect: fitz.Rect) -> fitz.Point:
    """Page point from a {x, y} request field given as 0..1 fractions of the shown page."""
    return fitz.Point(
        page_rect.x0 + float(raw["x"]) * page_rect.width,
        page_rect.y0 + float(raw["y"]) * page_rect.height,
    )


def _search_snippet(doc: PdfDocument, hit) -> str:
    """Text near a search hit (for the result row under the search box).

    Hit rects are kept in on-screen ``page.rect`` space (after rotation_matrix).
    ``Page.get_text(..., clip=)`` expects unrotated space, so derotate the clip
    when the page has ``/Rotate`` — otherwise snippets come back empty on
    PPT→PDF and similar landscape pages.
    """
    rect = hit.rect
    if rect.is_empty or rect.is_infinite:
        return ""
    page = doc._doc[hit.page_index]
    pad = 120.0
    band = fitz.Rect(rect.x0 - pad, rect.y0 - 2.0, rect.x1 + pad, rect.y1 + 2.0)
    rotation = int(page.rotation or 0) % 360
    clip = (
        PdfDocument._normalize_rect(band * page.derotation_matrix)
        if rotation
        else band
    )
    try:
        text = page.get_text("text", clip=clip).strip()
    except Exception:
        return ""
    return " ".join(text.split())[:200]


def _markup_rgb(raw) -> tuple[float, float, float]:
    red, green, blue = raw
    return (float(red), float(green), float(blue))


def _str_map(raw) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items() if value}


def _merge_password_resolver(passwords: dict[str, str]):
    """Feed known passwords to PdfDocument; otherwise stop and tell the UI which file needs one."""

    def resolve(path: str, rejected: bool) -> str | None:
        password = passwords.get(path)
        if password and not rejected:
            return password
        error_type = PdfPasswordRejected if rejected else PdfPasswordRequired
        error = error_type("비밀번호가 올바르지 않습니다." if rejected else "비밀번호가 필요합니다.")
        error.path = path
        raise error

    return resolve


def _merge_files_to_path(paths: list[str], output: str, passwords: dict[str, str]) -> dict:
    """Merge into a separate document so the one open in the editor is not touched."""
    merged = PdfDocument()
    try:
        added = merged.insert_files_at(
            0,
            paths,
            record_undo=False,
            resolve_pdf_password=_merge_password_resolver(passwords),
        )
        if merged.page_count < 1:
            raise ValueError("병합할 페이지가 없습니다.")
        saved = merged.save(output)
        return {"path": saved, "pages": merged.page_count, "added": added}
    finally:
        merged.close()


def _merge_inspect(paths: list[str], passwords: dict[str, str]) -> list[dict]:
    """Page counts for the merge list. Cheap: no rendering."""
    from pdf_editor.document import IMAGE_EXTENSIONS, PDF_EXTENSIONS

    items: list[dict] = []
    for raw in paths:
        ext = Path(raw).suffix.lower()
        entry: dict = {"path": raw, "pages": None}
        try:
            if ext in PDF_EXTENSIONS:
                src = PdfDocument._open_pdf_path(raw, passwords.get(raw))
                try:
                    entry["pages"] = len(src)
                finally:
                    src.close()
            elif ext in IMAGE_EXTENSIONS:
                entry["pages"] = 1
        except PdfPasswordRequired as exc:
            entry["needsPassword"] = True
            entry["rejected"] = isinstance(exc, PdfPasswordRejected)
        except Exception:
            pass
        items.append(entry)
    return items


def _preview_file(raw_path: str, password: str | None) -> dict:
    """First page of a file as PNG for the merge sidebar."""
    from pdf_editor.document import IMAGE_EXTENSIONS, PDF_EXTENSIONS
    from pdf_editor.hwp_convert import HWP_EXTENSIONS
    from pdf_editor.text_convert import TEXT_EXTENSIONS, convert_text_file_to_temp_pdf

    if not raw_path:
        raise ValueError("파일 경로가 없습니다.")
    target = Path(raw_path).expanduser().resolve()
    if not target.is_file():
        raise ValueError("파일을 찾을 수 없습니다.")
    ext = target.suffix.lower()
    if ext in HWP_EXTENSIONS:
        return {"unsupported": True}
    tmp_text: Path | None = None
    src = None
    try:
        if ext in IMAGE_EXTENSIONS:
            src = PdfDocument._open_image_as_document(str(target))
        elif ext in PDF_EXTENSIONS:
            src = PdfDocument._open_pdf_path(str(target), password)
        elif ext in TEXT_EXTENSIONS:
            tmp_text = convert_text_file_to_temp_pdf(str(target))
            src = PdfDocument._open_pdf_path(str(tmp_text), None)
        else:
            return {"unsupported": True}
        if len(src) < 1:
            return {"unsupported": True}
        page = src[0]
        width = max(1.0, float(page.rect.width))
        zoom = _PREVIEW_WIDTH / width
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        return {**_png(pix), "pageCount": len(src)}
    except PdfPasswordRequired as exc:
        return {"needsPassword": True, "rejected": isinstance(exc, PdfPasswordRejected)}
    finally:
        if src is not None:
            src.close()
        if tmp_text is not None:
            try:
                tmp_text.unlink(missing_ok=True)
            except OSError:
                pass


def _handle(doc: PdfDocument, opened: bool, req: dict) -> tuple[bool, dict]:
    op = str(req.get("op") or "")
    if op == "ping":
        return opened, {"pong": True}
    if op == "info":
        return opened, {"doc": _summary(doc, opened)}
    if op == "close":
        doc.close()
        return False, {"doc": _summary(doc, False)}
    if op == "new":
        doc.new_document()
        return True, {"doc": _summary(doc, True)}
    if op == "open":
        raw_path = str(req.get("path") or "").strip()
        if not raw_path:
            raise ValueError("파일 경로가 없습니다.")
        target = Path(raw_path).expanduser().resolve()
        if not target.is_file():
            raise ValueError("파일을 찾을 수 없습니다.")
        password = req.get("password")
        password = str(password) if password else None
        doc.open_file(str(target), password=password)
        # Electron 이 TXT/MD 를 임시 PDF 로 바꿔 열 때: 저장 경로를 임시 파일에 묶지 않는다.
        if bool(req.get("forgetPath")):
            doc._source_path = None
        return True, {"doc": _summary(doc, True)}
    if op == "detachSource":
        _require_open(opened)
        doc._source_path = None
        return opened, {"doc": _summary(doc, opened)}
    if op == "pageSizes":
        # 연속 스크롤에서 아직 그리지 않은 쪽의 자리를 잡는다. 단위는 pt (1/72 inch).
        if not opened:
            return opened, {"sizes": []}
        sizes = []
        for index in range(doc.page_count):
            rect = doc.get_page_rect(index)
            sizes.append([round(float(rect.width), 2), round(float(rect.height), 2)])
        return opened, {"sizes": sizes}
    if op == "render":
        _require_open(opened)
        index = int(req.get("index") or 0)
        if index < 0 or index >= doc.page_count:
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        if req.get("thumb"):
            pix = doc.render_thumbnail_pixmap(index, _THUMB_WIDTH)
        else:
            zoom = float(req.get("zoom") or 1)
            zoom = min(_MAX_ZOOM, max(_MIN_ZOOM, zoom))
            pix = doc.render_page_pixmap(index, zoom)
        result = _png(pix)
        _trim_store()
        return opened, result
    if op == "printPage":
        # 인쇄용으로 한 쪽을 높은 해상도로 그려 파일로 쓴다 (base64 로 IPC 에 싣지 않는다).
        _require_open(opened)
        index = int(req.get("index") or 0)
        if index < 0 or index >= doc.page_count:
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        target = Path(str(req.get("path") or ""))
        if not str(target) or not target.parent.is_dir():
            raise ValueError("인쇄용 그림을 쓸 폴더가 올바르지 않습니다.")
        zoom = min(_PRINT_MAX_ZOOM, max(_MIN_ZOOM, float(req.get("zoom") or 1)))
        pix = doc.render_page_pixmap(index, zoom)
        try:
            gray = bool(req.get("gray"))
            if gray and pix.colorspace is not None and pix.colorspace.n != 1:
                pix = fitz.Pixmap(fitz.csGRAY, pix)
            png_path = target.with_suffix(".png")
            pix.save(str(png_path))
            written = png_path
            # 사진이 많은 쪽은 PNG 가 아주 커지므로 JPEG 로 다시 저장한다 (글자만 있는 쪽은 PNG 유지).
            if not gray and png_path.stat().st_size > _PRINT_PNG_LIMIT:
                jpg_path = target.with_suffix(".jpg")
                pix.save(str(jpg_path), jpg_quality=92)
                png_path.unlink(missing_ok=True)
                written = jpg_path
            result = {"path": str(written), "width": int(pix.width), "height": int(pix.height)}
        finally:
            pix = None
        _trim_store()
        return opened, result
    if op == "printPdf":
        # 미리보기와 같은 배치의 임시 PDF. 원본 문서는 바꾸지 않는다.
        _require_open(opened)
        target = Path(str(req.get("path") or ""))
        if not str(target) or not target.parent.is_dir():
            raise ValueError("인쇄용 PDF 를 쓸 폴더가 올바르지 않습니다.")
        raw_indices = req.get("indices")
        if not isinstance(raw_indices, list) or not raw_indices:
            raise ValueError("인쇄할 쪽이 없습니다.")
        result = write_print_pdf(
            doc._doc,
            target,
            raw_indices,
            req.get("sheetMm"),
            req.get("sheets"),
        )
        return opened, result
    if op == "markups":
        if not opened:
            return opened, {"entries": []}
        entries = []
        for entry in doc.get_text_markup_entries():
            item = {
                "pageIndex": entry.page_index,
                "text": entry.text,
                "kind": entry.kind,
                "rgb": [float(entry.rgb[0]), float(entry.rgb[1]), float(entry.rgb[2])],
            }
            if entry.group_id:
                item["groupId"] = entry.group_id
            if entry.page_rect is not None and not entry.page_rect.is_empty:
                item["pageRect"] = [
                    float(entry.page_rect.x0),
                    float(entry.page_rect.y0),
                    float(entry.page_rect.x1),
                    float(entry.page_rect.y1),
                ]
            entries.append(item)
        return opened, {"entries": entries}
    if op == "exportMarkups":
        _require_open(opened)
        entries = doc.get_text_markup_entries()
        if not entries:
            raise ValueError("저장할 형광펜·밑줄이 없습니다.")
        raw_path = str(req.get("path") or "").strip()
        if not raw_path:
            raise ValueError("저장 경로가 지정되지 않았습니다.")
        target = Path(raw_path).expanduser()
        if target.suffix.lower() != ".xlsx":
            target = target.with_suffix(".xlsx")
        from pdf_editor.markup_export import export_markup_entries_to_xlsx

        export_markup_entries_to_xlsx(entries, target)
        return opened, {"path": str(target)}
    if op == "save":
        _require_open(opened)
        raw_path = str(req.get("path") or "").strip()
        saved = doc.save(raw_path or None)
        return True, {"doc": _summary(doc, True), "path": saved}
    if op == "insert":
        _require_open(opened)
        index = int(req.get("index") if req.get("index") is not None else doc.page_count)
        paths = [str(path) for path in (req.get("paths") or []) if str(path).strip()]
        if not paths:
            raise ValueError("추가할 파일이 없습니다.")
        passwords = _str_map(req.get("passwords"))
        try:
            # 병합과 같이 알려진 비밀번호를 쓰고, 없으면 path 를 담아 화면에서 다시 묻게 한다.
            added = doc.insert_files_at(
                index,
                paths,
                progress=_progress,
                should_cancel=_cancelled,
                resolve_pdf_password=_merge_password_resolver(passwords),
            )
        except PdfPasswordRequired as exc:
            return True, {
                "needsPassword": True,
                "path": getattr(exc, "path", None),
                "rejected": isinstance(exc, PdfPasswordRejected),
                "doc": _summary(doc, True),
            }
        return True, {"doc": _summary(doc, True), "added": added, "stopped": _cancelled()}
    if op == "merge":
        paths = [str(path) for path in (req.get("paths") or []) if str(path).strip()]
        if len(paths) < 1:
            raise ValueError("병합할 파일이 없습니다.")
        doc.new_document()
        added = doc.insert_files_at(0, paths, progress=_progress)
        return True, {"doc": _summary(doc, True), "added": added}
    if op == "mergeInspect":
        paths = [str(path) for path in (req.get("paths") or []) if str(path).strip()]
        return opened, {"items": _merge_inspect(paths, _str_map(req.get("passwords")))}
    if op == "mergeFiles":
        paths = [str(path) for path in (req.get("paths") or []) if str(path).strip()]
        if not paths:
            raise ValueError("병합할 파일이 없습니다.")
        output = str(req.get("output") or "").strip()
        if not output:
            raise ValueError("저장 경로가 지정되지 않았습니다.")
        try:
            result = _merge_files_to_path(paths, output, _str_map(req.get("passwords")))
        except PdfPasswordRequired as exc:
            return opened, {
                "needsPassword": True,
                "path": getattr(exc, "path", None),
                "rejected": isinstance(exc, PdfPasswordRejected),
            }
        return opened, result
    if op == "previewFile":
        return opened, _preview_file(
            str(req.get("path") or "").strip(),
            str(req.get("password")) if req.get("password") else None,
        )
    if op == "deletePages":
        _require_open(opened)
        indices = _indices(req)
        if not indices:
            raise ValueError("삭제할 페이지가 없습니다.")
        doc.delete_pages(indices)
        return True, {"doc": _summary(doc, True)}
    if op == "movePages":
        _require_open(opened)
        indices = _indices(req)
        if not indices:
            raise ValueError("이동할 페이지가 없습니다.")
        target = int(req.get("targetIndex") if req.get("targetIndex") is not None else 0)
        insert_at = doc.move_pages_to_index(indices, target)
        return True, {
            "doc": _summary(doc, True),
            "insertAt": insert_at,
            "count": len(indices),
        }
    if op == "insertBlank":
        _require_open(opened)
        index = int(req.get("index") if req.get("index") is not None else doc.page_count)
        doc.insert_blank_page_at(index)
        return True, {"doc": _summary(doc, True), "index": max(0, min(index, doc.page_count - 1))}
    if op == "rotatePages":
        _require_open(opened)
        indices = _indices(req)
        if not indices:
            indices = list(range(doc.page_count))
        degrees = int(req.get("degrees") or 90)
        doc.rotate_pages(indices, degrees)
        return True, {"doc": _summary(doc, True)}
    if op == "exportPagesPdf":
        _require_open(opened)
        indices = _indices(req)
        path = str(req.get("path") or "").strip()
        if not indices:
            raise ValueError("저장할 페이지를 선택하세요.")
        if not path:
            raise ValueError("저장 경로가 없습니다.")
        doc.export_pages_to_pdf(indices, path)
        return opened, {"path": path}
    if op == "exportPagesImages":
        _require_open(opened)
        indices = _indices(req)
        raw_dir = str(req.get("dir") or "").strip()
        if not indices:
            raise ValueError("저장할 페이지를 선택하세요.")
        if not raw_dir:
            raise ValueError("저장 폴더가 없습니다.")
        saved = doc.export_pages_as_images(
            indices,
            raw_dir,
            dpi=int(req.get("dpi") or 150),
            image_format=str(req.get("format") or "png"),
            jpeg_quality=int(req.get("jpegQuality") or 92),
            include_annotations=req.get("includeAnnotations") is not False,
            progress=lambda done, total: _progress(done - 1, total, f"{done}/{total}쪽"),
            should_cancel=_cancelled,
        )
        return opened, {"dir": raw_dir, "files": [str(item) for item in saved], "stopped": _cancelled()}
    if op == "textSelect":
        # 드래그 선택: 원본 PageCanvas 와 같은 단어 단위 선택 (줄 단위로 이어짐).
        _require_open(opened)
        index = int(req.get("index") or 0)
        shown = doc.get_page_rect(index)
        page_rect, rects, text, _selected = doc.get_text_block_selection(
            index,
            _markup_point(req["anchor"], shown),
            _markup_point(req["cursor"], shown),
            1.0,
        )
        if page_rect is None or not text.strip():
            return True, {"text": "", "rects": []}
        # 결과 사각형도 0..1 비율로 돌려줘서 화면 이미지 크기에 그대로 맞춘다.
        return True, {
            "text": text,
            "rects": [
                [
                    (x - shown.x0) / shown.width,
                    (y - shown.y0) / shown.height,
                    (x + w - shown.x0) / shown.width,
                    (y + h - shown.y0) / shown.height,
                ]
                for x, y, w, h in rects
            ],
        }
    if op == "markupAdd":
        # 선택 영역에 형광펜(highlight) 또는 밑줄(underline) 추가.
        _require_open(opened)
        index = int(req.get("index") or 0)
        kind = str(req.get("kind") or "highlight")
        color = _markup_rgb(req["color"])
        shown = doc.get_page_rect(index)
        page_rect, _rects, _text, selected = doc.get_text_block_selection(
            index,
            _markup_point(req["anchor"], shown),
            _markup_point(req["cursor"], shown),
            1.0,
        )
        applied = False
        if page_rect is not None and selected:
            if kind == "underline":
                applied = doc.add_text_underline(index, page_rect, color, selected_words=selected)
            else:
                applied = doc.add_text_highlight(index, page_rect, color, selected_words=selected)
        return True, {"doc": _summary(doc, True), "applied": bool(applied)}
    if op == "markupRemove":
        # 클릭한 위치의 형광펜 또는 밑줄 삭제 (형광펜 우선, 원본 _remove_*_selection 순서와 같다).
        _require_open(opened)
        index = int(req.get("index") or 0)
        point = _markup_point(req["point"], doc.get_page_rect(index))
        removed = False
        highlight_rect = doc.find_text_highlight_at_point(index, point)
        if highlight_rect is not None:
            removed = doc.remove_text_highlights_in_rect(index, highlight_rect)
        if not removed:
            underline_sel = doc.get_text_underline_selection_at_point(index, point)
            if underline_sel is not None:
                removed = doc.remove_text_underlines_in_rect(index, underline_sel[0])
        return True, {"doc": _summary(doc, True), "removed": bool(removed)}
    if op == "markupRemoveEntry":
        # 형광펜 & 밑줄 목록에서 고른 항목 삭제 (원본 HighlightPanel.try_remove_selected).
        from pdf_editor.document import TextMarkupEntry

        _require_open(opened)
        kind = "underline" if req.get("kind") == "underline" else "highlight"
        group_id = str(req.get("groupId") or "").strip() or None
        page_index = int(req.get("pageIndex") or 0)
        page_rect = None
        raw_rect = req.get("pageRect")
        if isinstance(raw_rect, (list, tuple)) and len(raw_rect) >= 4:
            page_rect = fitz.Rect(
                float(raw_rect[0]),
                float(raw_rect[1]),
                float(raw_rect[2]),
                float(raw_rect[3]),
            )
        entry = TextMarkupEntry(
            page_index=page_index,
            text=str(req.get("text") or ""),
            kind=kind,
            rgb=(1.0, 1.0, 0.0),
            page_rect=page_rect,
            group_id=group_id,
        )
        removed = doc.remove_text_markup_entry(entry)
        return True, {"doc": _summary(doc, True), "removed": bool(removed)}
    if op == "undo":
        _require_open(opened)
        changed = doc.undo()
        return True, {"doc": _summary(doc, True), "changed": changed}
    if op == "redo":
        _require_open(opened)
        changed = doc.redo()
        return True, {"doc": _summary(doc, True), "changed": changed}
    if op == "exportImagesTarget":
        # 원본 ExportImagesDialog 와 같이 "선택한 상위 폴더/문서명" 을 저장 폴더로 쓴다.
        # 이미 파일이 있는 폴더면 exists=True 로 알려서 덮어쓰기 확인을 하게 한다.
        _require_open(opened)
        parent = str(req.get("dir") or "").strip()
        if not parent:
            raise ValueError("저장 폴더가 없습니다.")
        target = Path(parent) / _export_folder_name(doc.display_name)
        exists = target.is_dir() and any(target.iterdir())
        return opened, {"dir": str(target), "exists": exists}
    if op == "exportImages":
        _require_open(opened)
        raw_dir = str(req.get("dir") or "").strip()
        if not raw_dir:
            raise ValueError("저장 폴더가 없습니다.")
        out = doc.export_document_as_images(
            raw_dir,
            dpi=int(req.get("dpi") or 150),
            image_format=str(req.get("format") or "png"),
            jpeg_quality=int(req.get("jpegQuality") or 92),
            page_from=int(req.get("pageFrom") or 1),
            page_to=int(req["pageTo"]) if req.get("pageTo") is not None else None,
            include_annotations=req.get("includeAnnotations") is not False,
            progress=lambda done, total: _progress(done - 1, total, f"{done}/{total}쪽"),
            should_cancel=_cancelled,
        )
        return opened, {"dir": str(out), "stopped": _cancelled()}
    if op == "search":
        _require_open(opened)
        query = str(req.get("query") or "")
        hits = []
        for hit in doc.search_text(query):
            # UI overlays treat the page as origin (0,0); CropBox etc. can shift
            # page.rect, so export page-relative coords (same as PII preview).
            page = doc.get_page_rect(hit.page_index)
            ox = float(page.x0)
            oy = float(page.y0)
            hits.append(
                {
                    "pageIndex": hit.page_index,
                    "x0": float(hit.rect.x0) - ox,
                    "y0": float(hit.rect.y0) - oy,
                    "x1": float(hit.rect.x1) - ox,
                    "y1": float(hit.rect.y1) - oy,
                    "snippet": _search_snippet(doc, hit),
                }
            )
        return opened, {"hits": hits}
    if op == "extractPages":
        _require_open(opened)
        indices = _indices(req)
        if not indices:
            raise ValueError("복사할 페이지가 없습니다.")
        payload = doc.extract_pages_to_bytes(indices)
        return opened, {"pdf": base64.b64encode(payload).decode("ascii"), "count": len(indices)}
    if op == "insertPages":
        _require_open(opened)
        raw = str(req.get("pdf") or "").strip()
        if not raw:
            raise ValueError("붙여넣을 페이지가 없습니다.")
        index = int(req.get("index") if req.get("index") is not None else doc.page_count)
        added = doc.insert_pages_from_bytes(index, base64.b64decode(raw))
        return True, {"doc": _summary(doc, True), "added": added}
    if op == "cutPages":
        _require_open(opened)
        indices = _indices(req)
        if not indices:
            raise ValueError("잘라낼 페이지가 없습니다.")
        payload = doc.extract_pages_to_bytes(indices)
        doc.delete_pages(indices)
        return True, {
            "doc": _summary(doc, True),
            "pdf": base64.b64encode(payload).decode("ascii"),
            "count": len(indices),
        }
    if op == "imageDpi":
        # 용량 줄이기 창이 "원본: 150dpi" 를 보여 주도록, 문서에 든 그림의 실제 해상도를 알려 준다.
        _require_open(opened)
        return True, {"dpi": doc.get_document_image_dpi()}
    if op == "reduceSize":
        _require_open(opened)
        options = OptimizeSizeOptions(
            image_dpi=int(req.get("dpi") or 150),
            image_quality_percent=int(req.get("quality") or 100),
            image_size_percent=int(req.get("sizePercent") or 100),
        )
        source = doc.save_to_bytes()
        log_images = _image_progress_logger()

        def on_image(index: int, total: int) -> None:
            log_images(index, total)
            _progress(index - 1, total, f"이미지 {index}/{total}")
            if _cancelled():
                raise _OperationCancelled()

        # 새 PDF 가 다 만들어진 뒤에야 문서에 반영하므로, 중간에 취소해도 문서는 그대로다.
        payload = PdfDocument.build_optimized_payload(
            source,
            options,
            status_callback=_log,
            image_progress=on_image,
        )
        before, after = doc.apply_reduced_payload(payload)
        return True, {"doc": _summary(doc, True), "before": before, "after": after}
    if op == "pageNumberOptions":
        # 원본 PageNumberDialog 처럼, 이미 넣어 둔 쪽 번호 설정이 있으면 대화상자에 되살린다.
        _require_open(opened)
        applied = doc.load_applied_page_number_options()
        return True, {"options": _page_number_options_payload(applied) if applied is not None else None}
    if op == "pageNumbers":
        _require_open(opened)
        changed = doc.apply_page_numbers(_page_number_options(req.get("options")))
        return True, {"doc": _summary(doc, True), "changed": changed}
    if op == "ocr":
        _require_open(opened)
        from pdf_editor.ocr import ocr_ready, run_ocr_on_document

        if not ocr_ready():
            raise ValueError(
                "OCR 모델이 없습니다. 최신 배포본을 다시 설치하거나, "
                "개발 중이라면 ocr/models 에 공식 ONNX 파일을 두세요."
            )
        indices = _indices(req)
        if not indices:
            mode = str(req.get("mode") or "current")
            if mode == "all":
                indices = list(range(doc.page_count))
            else:
                indices = [int(req.get("index") or 0)]
        result = run_ocr_on_document(
            doc,
            indices,
            status_callback=_log,
            progress=lambda done, total: _progress(done, total, f"{done + 1}/{total}쪽"),
            should_cancel=_cancelled,
        )
        return True, {
            "stopped": _cancelled(),
            "doc": _summary(doc, True),
            "applied": result.applied,
            "skipped": result.skipped,
            "failed": result.failed,
            "lines": result.lines,
        }
    if op == "setPassword":
        _require_open(opened)
        password = str(req.get("password") or "")
        owner = req.get("ownerPassword")
        doc.set_password_protection(password, str(owner) if owner else None)
        return True, {"doc": _summary(doc, True)}
    if op == "clearPassword":
        _require_open(opened)
        doc.clear_password_protection()
        return True, {"doc": _summary(doc, True)}
    if op == "piiScan":
        _require_open(opened)
        from pdf_editor.pii_remove import scan_document_bytes

        raw_pages = req.get("pageIndices")
        page_indices = (
            [int(index) for index in raw_pages] if isinstance(raw_pages, list) else None
        )
        scanned = scan_document_bytes(
            doc.save_to_bytes(),
            page_indices=page_indices,
            status_callback=_log,
        )
        hits = [
            {
                "pageIndex": hit.page_index,
                "label": hit.label,
                "labelDisplay": hit.label_display,
                "text": hit.text,
                "rects": [[float(r.x0), float(r.y0), float(r.x1), float(r.y1)] for r in hit.rects],
                "hasGeometry": hit.has_geometry,
                "previewRects": _pii_preview_rects(doc, hit) if hit.has_geometry else [],
            }
            for hit in scanned.hits
        ]
        return opened, {
            "hits": hits,
            "pagesScanned": scanned.pages_scanned,
            "pagesWithoutText": scanned.pages_without_text,
            "locatableCount": scanned.locatable_count,
            "areaCount": scanned.area_count,
        }
    if op == "piiRedact":
        _require_open(opened)
        from pdf_editor.pii_remove import (
            DEFAULT_REDACT_STYLE,
            PiiHit,
            RedactStyle,
            redact_document_bytes,
        )

        try:
            style = RedactStyle(str(req.get("style") or ""))
        except ValueError:
            style = DEFAULT_REDACT_STYLE
        raw_hits = req.get("hits") or []
        hits = []
        for item in raw_hits:
            rects = tuple(fitz.Rect(*rect) for rect in (item.get("rects") or []))
            hits.append(
                PiiHit(
                    page_index=int(item.get("pageIndex") or 0),
                    label=str(item.get("label") or ""),
                    text=str(item.get("text") or ""),
                    rects=rects,
                )
            )
        def on_redact_page(done: int, total: int) -> None:
            _progress(done, total, f"{done + 1}/{total}쪽")
            if _cancelled():
                raise _OperationCancelled()

        # 복사본(bytes)에서 작업하고 끝난 뒤에 반영하므로, 중간에 취소해도 문서는 그대로다.
        payload, hit_count, area_count = redact_document_bytes(
            doc.save_to_bytes(), hits, style=style, status_callback=_log, progress=on_redact_page
        )
        doc.apply_reduced_payload(payload)
        return True, {
            "doc": _summary(doc, True),
            "hitCount": hit_count,
            "areaCount": area_count,
        }
    if op == "signaturePrepare":
        # 새 서명: 이미지를 다듬고 처음 놓을 위치를 정한다. PDF 는 아직 바꾸지 않는다(Enter 로 확정할 때 넣는다).
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        raw = str(req.get("image") or "").strip()
        if not raw:
            raise ValueError("서명 이미지가 없습니다.")
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        png, width, height = _prepare_signature(base64.b64decode(raw))
        page = doc.get_page_rect(page_index)
        rect = stamp_rect_from_memory(page, width, height, _stamp_memory["value"])
        return True, {
            "png": base64.b64encode(png).decode("ascii"),
            "width": width,
            "height": height,
            "rect": _rect_list(rect),
            "page": _page_box(page),
        }
    if op == "signatureFind":
        # 이미 넣은 서명 찾기. point 는 쪽 이미지 안의 0..1 비율 좌표.
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        if not (0 <= page_index < doc.page_count):
            return True, {"hit": None}
        page = doc.get_page_rect(page_index)
        point = _markup_point(req["point"], page)
        hit = doc.find_signature_stamp_at(page_index, point)
        payload = _signature_hit_json(hit) if hit is not None else None
        if payload is not None:
            payload["page"] = _page_box(page)
        return True, {"hit": payload}
    if op == "signatureLift":
        # 기존 서명을 편집하려고 쪽에서 잠시 걷어낸다. 한 번의 실행 취소 단계가 생기고,
        # 취소(signatureCancel)하면 그 단계째로 되돌려 수정됨 표시도 남기지 않는다.
        _require_open(opened)
        hit = _signature_hit_from_json(req.get("hit"))
        before = doc.modified
        doc.delete_signature_stamp(hit, record_undo=True)
        _signature_lift["active"] = True
        _signature_lift["modified"] = before
        return True, {"doc": _summary(doc, True)}
    if op == "signatureCommit":
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        raw = str(req.get("png") or "").strip()
        if not raw:
            raise ValueError("서명 이미지가 없습니다.")
        rect = _rect_from_list(req.get("rect"))
        lifted = bool(req.get("lifted")) and _signature_lift["active"]
        # 걷어낼 때 이미 실행 취소 단계를 만들었으니, 다시 놓을 때는 새로 만들지 않는다.
        doc.stamp_image(page_index, base64.b64decode(raw), rect, record_undo=not lifted)
        _signature_lift["active"] = False
        _stamp_memory["value"] = remember_stamp_placement(doc.get_page_rect(page_index), rect)
        return True, {"doc": _summary(doc, True)}
    if op == "signatureCancel":
        _require_open(opened)
        if _signature_lift["active"]:
            doc.revert_last_checkpoint(modified=bool(_signature_lift["modified"]))
            _signature_lift["active"] = False
        return True, {"doc": _summary(doc, True)}
    if op == "signatureDiscard":
        # 기존 서명을 걷어낸 뒤 삭제 확정(Esc 복원이 아니라 Delete). 이미 쪽에서 지워진 상태를 유지한다.
        _require_open(opened)
        _signature_lift["active"] = False
        return True, {"doc": _summary(doc, True)}
    if op == "imagePrepare":
        # 이미지 넣기 1단계: 원본을 정리해 임시로 쥐고(token), 미리보기와 처음 놓을 위치를 돌려준다.
        # PDF 는 확정(imageCommit)할 때 바뀐다. 복사한 이미지를 붙여 넣을 때도 같은 길을 쓴다
        # (params 로 보이는 모양을, sizePt/rect 로 크기·위치를 지정할 수 있다).
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        if not (0 <= page_index < doc.page_count):
            raise ValueError("쪽 번호가 올바르지 않습니다.")
        raw = str(req.get("image") or "").strip()
        if not raw:
            raise ValueError("넣을 이미지가 없습니다.")
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        source, _mime, width, height = _prepare_placed_image(base64.b64decode(raw))
        params = normalize_params(req.get("params"), (width, height))
        params["ow"], params["oh"] = int(width), int(height)
        aspect = natural_aspect(params)
        page = doc.get_page_rect(page_index)
        if isinstance(req.get("rect"), (list, tuple)) and len(req["rect"]) == 4:
            rect = _rect_from_list(req["rect"])
        elif isinstance(req.get("sizePt"), (list, tuple)) and len(req["sizePt"]) == 2:
            size_w = max(8.0, min(float(req["sizePt"][0]), page.width))
            size_h = max(8.0, min(float(req["sizePt"][1]), page.height))
            cx, cy = (page.x0 + page.x1) / 2, (page.y0 + page.y1) / 2
            rect = fitz.Rect(cx - size_w / 2, cy - size_h / 2, cx + size_w / 2, cy + size_h / 2)
        else:
            tw, th = transformed_size(params)
            crop_l, crop_t, crop_r, crop_b = params["crop"]
            rect = _placed_image_rect(page, int(tw * (1 - crop_l - crop_r)), int(th * (1 - crop_t - crop_b)))
        token = _image_session_put(source)
        preview, full_w, full_h = preview_png(source, params)
        return True, {
            "token": token,
            "preview": base64.b64encode(preview).decode("ascii"),
            "previewWidth": full_w,
            "previewHeight": full_h,
            "params": params,
            "aspect": aspect,
            "rect": _rect_list(rect),
            "page": _page_box(page),
        }
    if op == "imagePreview":
        # 보이는 모양을 바꾼(patch) 미리보기. 새 이미지는 token, 이미 넣은 이미지는 pageIndex+id 로 원본을 찾는다.
        _require_open(opened)
        if req.get("token"):
            source = _image_session_get(str(req["token"]))
            base_params = normalize_params(req.get("params"))
        else:
            source, stored = doc.image_stamp_source(int(req.get("pageIndex") or 0), int(req.get("stampId")))
            base_params = normalize_params(req.get("params") or stored)
        params = apply_patch(base_params, req.get("patch"))
        preview, full_w, full_h = preview_png(source, params)
        return True, {
            "preview": base64.b64encode(preview).decode("ascii"),
            "previewWidth": full_w,
            "previewHeight": full_h,
            "params": params,
            "aspect": natural_aspect(params),
        }
    if op == "imageList":
        _require_open(opened)
        page_index = req.get("pageIndex")
        items = doc.image_stamp_items(None if page_index is None else int(page_index))
        return True, {"items": items}
    if op == "imageLift":
        _require_open(opened)
        doc.lift_image_stamps(list(req.get("targets") or []), bool(req.get("lifted")))
        return True, {}
    if op == "imageCommit":
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        source = _image_session_get(str(req.get("token") or ""))
        xref = doc.add_image_stamp(page_index, source, _rect_from_list(req.get("rect")), req.get("params"))
        return True, {"doc": _summary(doc, True), "stampId": xref}  # "id" 는 요청 번호가 쓰는 키라 피한다
    if op == "imageUpdate":
        _require_open(opened)
        results = doc.update_image_stamps(list(req.get("updates") or []))
        return True, {"doc": _summary(doc, True), "results": results}
    if op == "imageDelete":
        _require_open(opened)
        removed = doc.delete_image_stamps(list(req.get("targets") or []))
        return True, {"doc": _summary(doc, True), "removed": removed}
    if op == "imageSource":
        # 복사용: 원본 이미지와 모양, 쪽에서의 크기(pt)
        _require_open(opened)
        page_index = int(req.get("pageIndex") or 0)
        if req.get("token"):
            # 아직 확정하지 않은 새 이미지(복사·잘라내기)
            source = _image_session_get(str(req["token"]))
            params = normalize_params(req.get("params"))
            rect = _rect_list(_rect_from_list(req.get("rect")))
        else:
            xref = int(req.get("stampId"))
            source, params = doc.image_stamp_source(page_index, xref)
            item = [it for it in doc.image_stamp_items(page_index) if it["id"] == xref]
            rect = item[0]["rect"] if item else [0, 0, 100, 100]
        return True, {
            "image": base64.b64encode(source).decode("ascii"),
            "params": params,
            "sizePt": [rect[2] - rect[0], rect[3] - rect[1]],
            "rect": rect,
        }
    if op == "imageApplyPages":
        _require_open(opened)
        pages = [int(v) for v in (req.get("pages") or [])]
        done = doc.apply_image_to_pages(int(req.get("pageIndex") or 0), int(req.get("stampId")), pages)
        return True, {"doc": _summary(doc, True), "pages": done}
    if op == "imageFlatten":
        _require_open(opened)
        doc.flatten_image_stamp(int(req.get("pageIndex") or 0), int(req.get("stampId")), below=bool(req.get("below")))
        return True, {"doc": _summary(doc, True)}
    if op == "shapeList":
        _require_open(opened)
        page_index = req.get("pageIndex")
        return True, {"items": doc.shape_items(None if page_index is None else int(page_index))}
    if op == "shapeAdd":
        # 도형 그리기: kind + (points | rect, 화면 좌표 pt) + 모양(params). 반환 shapeId ("id" 는 요청 번호 키라 피한다)
        _require_open(opened)
        kind = str(req.get("kind") or "")
        geom = {"points": req.get("points"), "rect": req.get("rect")}
        shape_id = doc.add_shape(int(req.get("pageIndex") or 0), kind, geom, req.get("params"))
        return True, {"doc": _summary(doc, True), "shapeId": shape_id}
    if op == "shapeUpdate":
        _require_open(opened)
        geom = None
        if req.get("points") is not None or req.get("rect") is not None:
            geom = {"points": req.get("points"), "rect": req.get("rect")}
        result = doc.update_shape(int(req.get("pageIndex") or 0), int(req.get("shapeId")), geom, req.get("params"))
        return True, {"doc": _summary(doc, True), "newId": result["newId"], "changed": result["changed"]}
    if op == "shapeDelete":
        _require_open(opened)
        doc.delete_shape(int(req.get("pageIndex") or 0), int(req.get("shapeId")))
        return True, {"doc": _summary(doc, True)}
    if op == "inkAdd":
        # 그리기: 획마다 잉크 주석 하나. 점은 쪽 화면 좌표(pt, 회전 반영)로 받는다.
        _require_open(opened)
        added = doc.add_ink_strokes(
            int(req.get("pageIndex") or 0),
            req.get("strokes"),
            rgb=req.get("color"),
            width=req.get("width", 2.0),
            opacity=req.get("opacity", 1.0),
            continue_group=bool(req.get("continueGroup")),
        )
        return True, {"doc": _summary(doc, True), "added": added}
    if op == "inkErase":
        _require_open(opened)
        removed = doc.erase_ink_near(
            int(req.get("pageIndex") or 0),
            req.get("path"),
            radius=float(req.get("radius") or 6.0),
            continue_group=bool(req.get("continueGroup")),
        )
        return True, {"doc": _summary(doc, True), "removed": removed}
    if op == "inkList":
        _require_open(opened)
        page_index = req.get("pageIndex")
        return True, {"items": doc.ink_items(None if page_index is None else int(page_index))}
    if op == "inkDelete":
        _require_open(opened)
        doc.delete_ink(int(req.get("pageIndex") or 0), int(req.get("inkId")))
        return True, {"doc": _summary(doc, True)}
    if op == "inkUpdate":
        # 선택 도구: 잉크 획 좌표 바꾸기(이동·크기 조절). 점은 쪽 화면 좌표(pt).
        _require_open(opened)
        result = doc.update_ink(int(req.get("pageIndex") or 0), int(req.get("inkId")), req.get("strokes"))
        return True, {"doc": _summary(doc, True), "newId": result["newId"], "changed": result["changed"]}
    if op == "hwpStatus":
        from pdf_editor.hwp_convert import hancom_installed

        return opened, {"installed": hancom_installed()}
    if op == "hwpConvert":
        from pdf_editor.hwp_convert import convert_hwp_to_pdf

        raw_path = str(req.get("path") or "").strip()
        if not raw_path:
            raise ValueError("HWP 파일 경로가 없습니다.")
        out_raw = str(req.get("output") or "").strip()
        output = Path(out_raw).expanduser() if out_raw else None
        result = convert_hwp_to_pdf(raw_path, output)
        return opened, {"path": str(result)}
    if op == "textConvert":
        from pdf_editor.text_convert import convert_text_file_to_pdf, is_text_file

        raw_path = str(req.get("path") or "").strip()
        if not raw_path:
            raise ValueError("텍스트 파일 경로가 없습니다.")
        if not is_text_file(raw_path):
            raise ValueError("TXT 또는 Markdown 파일만 변환할 수 있습니다.")
        out_raw = str(req.get("output") or "").strip()
        if not out_raw:
            raise ValueError("저장 경로가 없습니다.")
        result = convert_text_file_to_pdf(raw_path, out_raw)
        return opened, {"path": str(result)}
    if op == "assocStatus":
        from pdf_editor.windows_file_assoc import is_pdf_association_registered, is_windows

        _apply_launcher(req)
        return opened, {"windows": is_windows(), "registered": is_pdf_association_registered()}
    if op == "assocRegister":
        from pdf_editor.windows_file_assoc import open_pdf_default_apps_settings, register_pdf_association

        _apply_launcher(req)
        register_pdf_association()
        if req.get("openSettings"):
            open_pdf_default_apps_settings()
        return opened, {"registered": True}
    if op == "assocUnregister":
        from pdf_editor.windows_file_assoc import unregister_pdf_association

        _apply_launcher(req)
        unregister_pdf_association()
        return opened, {"registered": False}
    if op == "pageRect":
        _require_open(opened)
        index = int(req.get("index") or 0)
        rect = doc.get_page_rect(index)
        return opened, {
            "x0": float(rect.x0),
            "y0": float(rect.y0),
            "x1": float(rect.x1),
            "y1": float(rect.y1),
            "width": float(rect.width),
            "height": float(rect.height),
        }
    raise ValueError(f"지원하지 않는 작업입니다: {op}")


def _stdin_reader(requests: "queue.Queue[str | None]") -> None:
    """stdin 을 따로 읽는다. 취소 요청은 처리 중인 작업이 바로 알아채도록 표시만 하고, 나머지는 순서대로 큐에 쌓는다."""
    try:
        for line in sys.stdin:
            text = line.strip()
            if not text:
                continue
            if '"cancel"' in text:
                try:
                    if json.loads(text).get("op") == "cancel":
                        _cancel_event.set()
                        continue
                except json.JSONDecodeError:
                    pass
            requests.put(text)
    finally:
        requests.put(None)


def main() -> int:
    global _active_request_id, _active_request_op
    configure_mupdf_messages()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    doc = PdfDocument()
    opened = False
    requests: "queue.Queue[str | None]" = queue.Queue()
    threading.Thread(target=_stdin_reader, args=(requests,), daemon=True).start()
    while True:
        text = requests.get()
        if text is None:
            break
        try:
            req = json.loads(text)
        except json.JSONDecodeError:
            _write({"id": None, "ok": False, "error": "잘못된 JSON입니다."})
            continue
        request_id = req.get("id")
        _active_request_id = request_id
        _active_request_op = str(req.get("op") or "")
        _cancel_event.clear()
        try:
            opened, result = _handle(doc, opened, req)
            # 결과에 "id" 키가 있어도 요청 번호를 덮어쓰지 못하게 마지막에 둔다(덮이면 응답이 영영 안 맞는다).
            _write({**result, "id": request_id, "ok": True})
        except _OperationCancelled:
            _write({"id": request_id, "ok": True, "stopped": True})
        except PdfPasswordRequired:
            _write(
                {
                    "id": request_id,
                    "ok": False,
                    "code": "password",
                    "error": "비밀번호가 필요합니다.",
                }
            )
        except PdfPasswordRejected:
            _write(
                {
                    "id": request_id,
                    "ok": False,
                    "code": "password_rejected",
                    "error": "비밀번호가 올바르지 않습니다.",
                }
            )
        except Exception as exc:
            _write({"id": request_id, "ok": False, "error": str(exc) or "처리하지 못했습니다."})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
