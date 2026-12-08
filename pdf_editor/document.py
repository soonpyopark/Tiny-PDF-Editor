"""PDF document model backed by PyMuPDF."""

from __future__ import annotations

import errno
import functools
import io
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pymupdf as fitz
from PIL import Image, ImageOps

from pdf_editor.cross_page_selection import PageSelectionSegment
from pdf_editor.hwp_convert import (
    HWP_EXTENSIONS,
    convert_hwp_to_temp_pdf,
)
from pdf_editor.text_convert import (
    TEXT_EXTENSIONS,
    convert_text_file_to_temp_pdf,
)
from pdf_editor.image_stamp import (
    IMAGE_ANNOT_TITLE,
    KEY_ORIG,
    KEY_PARAMS,
    apply_patch,
    dump_params,
    final_image,
    is_image_annot_title,
    load_params,
    natural_aspect,
    normalize_params,
)
from pdf_editor.ink_draw import (
    INK_ANNOT_TITLE,
    clamp_opacity,
    clamp_width,
    clean_rgb,
    clean_strokes,
    is_ink_annot,
    read_annot_opacity,
    stroke_hit_by_path,
)
from pdf_editor.shape_annot import (
    KEY_PARAMS as SHAPE_KEY_PARAMS,
    build_annot as build_shape_annot,
    clean_geom as clean_shape_geom,
    dump_params as dump_shape_params,
    is_shape_annot_title,
    load_params as load_shape_params,
    normalize_params as normalize_shape_params,
    read_geom as read_shape_geom,
    same_geom as _same_geom,
)
from pdf_editor.signature_stamp import (
    SIGNATURE_ANNOT_TITLE,
    SIGNATURE_EMBFILE_PREFIX,
    SignatureStampHit,
    is_signature_annot,
    parse_signature_annot,
    serialize_signature_annot,
    signature_embfile_name,
    signature_image_id,
)
from pdf_editor.page_numbers import (
    DEFAULT_PAGE_NUMBER_RGB,
    DEFAULT_PAGE_NUMBER_SIZE,
    PAGE_NUMBER_ANNOT_TITLE,
    PageNumberOptions,
    format_page_number_text,
    infer_page_number_style,
    infer_position_from_rect,
    is_page_number_annot,
    page_number_for_index,
    page_number_background_rect,
    page_number_insert_geometry,
    parse_page_number_options,
    parse_wipe_rects,
    serialize_page_number_options,
)

_IMAGE_DRAW_RE = re.compile(
    rb"q\s+"
    rb"([0-9.+-eE]+)\s+([0-9.+-eE]+)\s+([0-9.+-eE]+)\s+"
    rb"([0-9.+-eE]+)\s+([0-9.+-eE]+)\s+([0-9.+-eE]+)\s+"
    rb"cm\s+/([^\s/]+)\s+Do\s+Q"
)
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tiff", ".tif", ".webp"}
PDF_EXTENSIONS = {".pdf"}
SUPPORTED_FILE_FILTER = (
    "지원 파일 (*.pdf *.png *.jpg *.jpeg *.bmp *.gif *.tiff *.tif *.webp *.hwp *.hwpx *.txt *.md *.json *.html *.htm);;"
    "PDF (*.pdf);;"
    "이미지 (*.png *.jpg *.jpeg *.bmp *.gif *.tiff *.tif *.webp);;"
    "한글 문서 (*.hwp *.hwpx);;"
    "텍스트·HTML (*.txt *.md *.json *.html *.htm);;"
    "모든 파일 (*.*)"
)


def _same_ink_strokes(a, b, eps: float = 0.05) -> bool:
    """화면 좌표 획 목록이 (거의) 같은지 본다."""
    if len(a) != len(b):
        return False
    for sa, sb in zip(a, b):
        if len(sa) != len(sb):
            return False
        for (ax, ay), (bx, by) in zip(sa, sb):
            if abs(float(ax) - float(bx)) > eps or abs(float(ay) - float(by)) > eps:
                return False
    return True


@dataclass(frozen=True)
class PdfPasswordOptions:
    user_password: str
    owner_password: str | None = None


@dataclass(frozen=True)
class SearchHit:
    page_index: int
    rect: fitz.Rect


@dataclass(frozen=True)
class TextMarkupEntry:
    """One highlight or underline annotation with extracted text."""

    page_index: int
    text: str
    kind: str  # "highlight" | "underline"
    rgb: tuple[float, float, float]
    sort_y: float = 0.0
    sort_x: float = 0.0
    page_rect: fitz.Rect | None = None
    group_id: str | None = None

@dataclass(frozen=True)
class ReduceSizeOptions:
    """Internal image recompress settings used by optimize."""

    jpeg_quality: int = 50
    max_dpi: int = 150
    image_size_percent: int = 100


OPTIMIZE_DPI_CHOICES = (36, 48, 72, 96, 120, 150, 200, 300, 400, 600)
OPTIMIZE_DEFAULT_JPEG_QUALITY = 25
# Distiller PDFs use tiny FlateDecode tiles; JPEG is ~30x larger — preserve them.
OPTIMIZE_PRESERVE_FLATE_MAX_BYTES = 4096


@dataclass(frozen=True)
class OptimizeSizeOptions:
    """Image recompress settings for 용량 줄이기."""

    image_dpi: int = 150
    image_quality_percent: int = 100
    image_size_percent: int = 100


_MICRO_IMAGE_MAX_PT = 12.0
# Downsampling a 1–2px edge makes stamps/lines vanish; keep the original instead.
_MIN_RESAMPLE_EDGE_PX = 3
_SMASK_GROUP_RE = re.compile(r"/\s*G\s+(\d+)\s+\d+\s+R")
_MAX_UNDO_LEVELS = 50
_EMPTY_SNAPSHOT = b""
_MARKUP_GROUP_TITLE_PREFIX = "tpe:g="


MIN_IMAGE_DPI = 24

PDF_SAVE_KWARGS: dict[str, object] = {
    "garbage": 4,
    "deflate": True,
    "use_objstms": True,
}


class PdfPasswordRequired(ValueError):
    """PDF needs a password before it can be read."""


class PdfPasswordRejected(PdfPasswordRequired):
    """Provided PDF password was incorrect."""


def configure_mupdf_messages() -> None:
    """Hide raw MuPDF stderr messages; callers handle failures in the UI."""
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)


def format_file_size(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    if mb >= 0.1:
        return f"{mb:.1f} MB"
    return f"{num_bytes / 1024:.0f} KB"


class PdfDocument:
    """In-memory PDF with page insert, delete, rotate, and export operations."""

    def __init__(self) -> None:
        self._doc = fitz.open()
        self._source_path: str | None = None
        self._modified = False
        # 문서를 바꿀 때마다 올라간다. 그리기에서 "바로 이어진 획인지" 알아보는 데 쓴다.
        self._revision = 0
        self._ink_group_token: tuple[int, int] | None = None
        # 편집하려고 잠시 숨겨 둔 이미지 스탬프 주석의 xref. 저장·되돌리기 기록 전에는 다시 보이게 한다.
        self._lifted_images: set[int] = set()
        self._render_pause_depth = 0
        self._undo_stack: list[bytes] = []
        self._redo_stack: list[bytes] = []
        self._restoring_history = False
        self._password_options: PdfPasswordOptions | None = None
        self._source_had_encryption = False

    @property
    def rendering_paused(self) -> bool:
        return self._render_pause_depth > 0

    def pause_rendering(self) -> None:
        self._render_pause_depth += 1

    def resume_rendering(self) -> None:
        self._render_pause_depth = max(0, self._render_pause_depth - 1)

    def close(self) -> None:
        """Release the native MuPDF handle. Safe to call more than once."""
        doc = self._doc
        self._doc = fitz.open()
        self._source_path = None
        self._modified = False
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._password_options = None
        self._source_had_encryption = False
        self._render_pause_depth = 0
        try:
            doc.close()
        except Exception:
            pass

    @property
    def page_count(self) -> int:
        return len(self._doc)

    @property
    def source_path(self) -> str | None:
        return self._source_path

    @property
    def modified(self) -> bool:
        return self._modified

    @property
    def display_name(self) -> str:
        if self._source_path:
            return os.path.basename(self._source_path)
        return "새 문서"

    @staticmethod
    def _metadata_shows_encryption(doc: fitz.Document) -> bool:
        try:
            metadata = doc.metadata
        except (ValueError, AttributeError):
            return False
        if not metadata:
            return False
        encryption = metadata.get("encryption")
        return bool(encryption and str(encryption) not in ("None", ""))

    @staticmethod
    def _doc_reports_encryption(doc: fitz.Document) -> bool:
        if doc.needs_pass:
            return True
        if getattr(doc, "is_encrypted", False):
            return True
        return PdfDocument._metadata_shows_encryption(doc)

    @staticmethod
    def _pdf_bytes_encrypted(pdf_bytes: bytes) -> bool:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            return PdfDocument._doc_reports_encryption(doc)
        finally:
            doc.close()

    @staticmethod
    def _open_pdf_bytes(pdf_bytes: bytes, password: str | None = None) -> fitz.Document:
        fitz.TOOLS.mupdf_warnings(reset=True)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if doc.needs_pass:
            if password is None:
                doc.close()
                raise PdfPasswordRequired("비밀번호가 필요합니다.")
            if not doc.authenticate(password):
                doc.close()
                raise PdfPasswordRejected("비밀번호가 올바르지 않습니다.")
        if doc.is_pdf:
            try:
                doc.repair()
            except Exception:
                pass
            if doc.is_repaired:
                try:
                    repaired = fitz.open(
                        stream=PdfDocument._raw_doc_bytes(doc),
                        filetype="pdf",
                    )
                    doc.close()
                    return repaired
                except Exception:
                    pass
        return doc

    @staticmethod
    def _read_path_bytes(path: str) -> bytes:
        """Read a file fully, with retries for flaky network mounts (NAS / SMB on macOS).

        Finder drop from a mounted share can surface ``[Errno 9] Bad file descriptor``
        if the SMB handle goes stale between the drop and the engine open. A fresh
        open (and, if needed, a local temp copy) avoids that.
        """
        target = str(path)
        retry_errnos = {
            errno.EBADF,
            errno.EIO,
            errno.EBUSY,
            getattr(errno, "ESTALE", errno.EIO),
        }
        last_error: OSError | None = None
        for attempt in range(4):
            try:
                with open(target, "rb") as handle:
                    return handle.read()
            except OSError as exc:
                last_error = exc
                if exc.errno not in retry_errnos:
                    raise
                time.sleep(0.05 * (attempt + 1))
        suffix = Path(target).suffix or ".bin"
        fd, tmp_name = tempfile.mkstemp(prefix="tiny-read-", suffix=suffix)
        os.close(fd)
        try:
            shutil.copyfile(target, tmp_name)
            with open(tmp_name, "rb") as handle:
                return handle.read()
        except OSError:
            if last_error is not None:
                raise last_error
            raise
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    @staticmethod
    def _open_pdf_path(path: str, password: str | None = None) -> fitz.Document:
        return PdfDocument._open_pdf_bytes(PdfDocument._read_path_bytes(path), password=password)

    @staticmethod
    def _blank_page_pixmap(width: float, height: float, zoom: float) -> fitz.Pixmap:
        tmp = fitz.open()
        try:
            page = tmp.new_page(width=width, height=height)
            shape = page.new_shape()
            shape.draw_rect(page.rect)
            shape.finish(color=(0.93, 0.93, 0.93), fill=(0.93, 0.93, 0.93))
            shape.commit()
            return page.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom),
                alpha=False,
                annots=False,
            )
        finally:
            tmp.close()

    def open_file(self, path: str, *, password: str | None = None) -> None:
        path = str(Path(path))
        ext = Path(path).suffix.lower()
        if ext in PDF_EXTENSIONS:
            pdf_bytes = PdfDocument._read_path_bytes(path)
            had_encryption = PdfDocument._pdf_bytes_encrypted(pdf_bytes)
            new_doc = PdfDocument._open_pdf_bytes(pdf_bytes, password=password)
            if password is not None:
                had_encryption = True
            if PdfDocument._metadata_shows_encryption(new_doc):
                had_encryption = True
            self._source_path = str(Path(path).resolve())
            self._source_had_encryption = had_encryption
            self._password_options = (
                PdfPasswordOptions(user_password=password)
                if password is not None
                else None
            )
        elif ext in IMAGE_EXTENSIONS:
            new_doc = PdfDocument._open_image_as_document(path)
            self._source_path = None
            self._source_had_encryption = False
            self._password_options = None
        elif ext in HWP_EXTENSIONS:
            tmp_pdf: Path | None = None
            try:
                tmp_pdf = convert_hwp_to_temp_pdf(path)
                pdf_bytes = tmp_pdf.read_bytes()
            finally:
                if tmp_pdf is not None:
                    try:
                        tmp_pdf.unlink(missing_ok=True)
                    except OSError:
                        pass
            new_doc = PdfDocument._open_pdf_bytes(pdf_bytes, password=password)
            self._source_path = None
            self._source_had_encryption = False
            self._password_options = None
        elif ext in TEXT_EXTENSIONS:
            tmp_pdf = None
            try:
                tmp_pdf = convert_text_file_to_temp_pdf(path)
                pdf_bytes = tmp_pdf.read_bytes()
            finally:
                if tmp_pdf is not None:
                    try:
                        tmp_pdf.unlink(missing_ok=True)
                    except OSError:
                        pass
            new_doc = PdfDocument._open_pdf_bytes(pdf_bytes, password=password)
            self._source_path = None
            self._source_had_encryption = False
            self._password_options = None
        else:
            raise ValueError(f"지원하지 않는 파일 형식입니다: {ext}")
        self._doc.close()
        self._doc = new_doc
        self._modified = False
        self.clear_history()

    def has_password_protection(self) -> bool:
        return self._password_options is not None or self._source_had_encryption

    def set_password_protection(
        self,
        user_password: str,
        owner_password: str | None = None,
    ) -> None:
        if not user_password:
            raise ValueError("비밀번호를 입력하세요.")
        if len(user_password) > 40:
            raise ValueError("비밀번호는 40자 이하여야 합니다.")
        if owner_password and len(owner_password) > 40:
            raise ValueError("소유자 비밀번호는 40자 이하여야 합니다.")
        self._password_options = PdfPasswordOptions(
            user_password=user_password,
            owner_password=owner_password,
        )
        self._source_had_encryption = True
        self._touch()

    def clear_password_protection(self) -> None:
        self._password_options = None
        self._source_had_encryption = False
        self._touch()

    def _save_kwargs(self) -> dict[str, object]:
        kwargs = dict(PDF_SAVE_KWARGS)
        if self._password_options is None:
            kwargs["encryption"] = fitz.mupdf.PDF_ENCRYPT_NONE
            return kwargs
        kwargs["encryption"] = fitz.mupdf.PDF_ENCRYPT_AES_256
        kwargs["user_pw"] = self._password_options.user_password
        owner = self._password_options.owner_password
        kwargs["owner_pw"] = owner if owner else self._password_options.user_password
        return kwargs

    @staticmethod
    def _open_image_as_document(path: str) -> fitz.Document:
        # 경로를 바로 열지 않고 바이트로 읽는다 (NAS 드롭의 EBADF 방지).
        raw = PdfDocument._read_path_bytes(path)
        ext = Path(path).suffix.lower().lstrip(".") or "png"
        try:
            img_doc = fitz.open(stream=raw, filetype=ext)
            try:
                pdf_bytes = img_doc.convert_to_pdf()
            finally:
                img_doc.close()
        except Exception:
            # MuPDF 가 열지 못하는 형식(예: WebP)은 Pillow 로 읽어 PNG 로 바꾼 뒤 PDF 로 만든다.
            pdf_bytes = PdfDocument._image_to_pdf_bytes_via_pillow(path, raw=raw)
        return fitz.open(stream=pdf_bytes, filetype="pdf")

    @staticmethod
    def _image_to_pdf_bytes_via_pillow(path: str, *, raw: bytes | None = None) -> bytes:
        try:
            payload = raw if raw is not None else PdfDocument._read_path_bytes(path)
            with Image.open(io.BytesIO(payload)) as source:
                source.load()
                image = ImageOps.exif_transpose(source)
                if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                    image = image.convert("RGBA")
                elif image.mode != "RGB":
                    image = image.convert("RGB")
                buffer = io.BytesIO()
                image.save(buffer, format="PNG")
        except Exception as exc:
            raise ValueError(f"이미지를 열 수 없습니다: {Path(path).name}") from exc
        png_doc = fitz.open(stream=buffer.getvalue(), filetype="png")
        try:
            return png_doc.convert_to_pdf()
        finally:
            png_doc.close()

    def new_document(self) -> None:
        self._doc.close()
        self._doc = fitz.open()
        self._source_path = None
        self._password_options = None
        self._source_had_encryption = False
        self._modified = False
        self.clear_history()

    def clear_history(self) -> None:
        self._undo_stack.clear()
        self._redo_stack.clear()

    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    def _record_undo_checkpoint(self) -> None:
        if self._restoring_history:
            return
        self._unlift_all_image_stamps()
        self._undo_stack.append(self._snapshot_bytes())
        if len(self._undo_stack) > _MAX_UNDO_LEVELS:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _restore_from_snapshot(self, payload: bytes) -> None:
        self._restoring_history = True
        self._lifted_images.clear()
        try:
            self._doc.close()
            if not payload:
                self._doc = fitz.open()
            else:
                self._doc = PdfDocument._open_pdf_bytes(payload)
            self._touch()
        finally:
            self._restoring_history = False

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        self._redo_stack.append(self._snapshot_bytes())
        payload = self._undo_stack.pop()
        self._restore_from_snapshot(payload)
        return True

    def revert_last_checkpoint(self, *, modified: bool) -> bool:
        """Go back to the last checkpoint as if the change never happened.

        Unlike undo() this leaves no redo entry and restores the dirty flag, so a
        cancelled edit does not mark the document as modified.
        """
        if not self._undo_stack:
            return False
        payload = self._undo_stack.pop()
        self._restore_from_snapshot(payload)
        self._modified = bool(modified)
        return True

    def redo(self) -> bool:
        if not self._redo_stack:
            return False
        self._undo_stack.append(self._snapshot_bytes())
        payload = self._redo_stack.pop()
        self._restore_from_snapshot(payload)
        return True

    def _saving_in_place(self, target: str) -> bool:
        if not self._source_path:
            return False
        return Path(target).resolve() == Path(self._source_path).resolve()

    def _staging_path(self, target: Path) -> Path:
        """원본과 같은 폴더에 쓸 중간 저장 경로 (예: report (1).pdf)."""
        parent = target.parent
        stem = target.stem
        suffix = target.suffix
        n = 1
        while True:
            candidate = parent / f"{stem} ({n}){suffix}"
            if not candidate.exists():
                return candidate
            n += 1

    def save(self, path: str | None = None) -> str:
        target = path or self._source_path
        if not target:
            raise ValueError("저장 경로가 지정되지 않았습니다.")
        target = str(Path(target))
        self._unlift_all_image_stamps()

        if self._saving_in_place(target):
            target_path = Path(target)
            staging = self._staging_path(target_path)
            try:
                self._doc.save(str(staging), **self._save_kwargs())
                os.replace(str(staging), target)
            except Exception:
                staging.unlink(missing_ok=True)
                raise
        else:
            self._doc.save(target, **self._save_kwargs())

        self._source_path = target
        self._modified = False
        return target

    def save_to_bytes(self) -> bytes:
        self._unlift_all_image_stamps()
        if len(self._doc) == 0:
            return _EMPTY_SNAPSHOT
        buffer = io.BytesIO()
        self._doc.save(buffer, **self._save_kwargs())
        return buffer.getvalue()

    def _snapshot_bytes(self) -> bytes:
        """Serialize document for undo/redo without garbage-collecting live xrefs."""
        self._unlift_all_image_stamps()
        if len(self._doc) == 0:
            return _EMPTY_SNAPSHOT
        buffer = io.BytesIO()
        self._doc.save(
            buffer,
            garbage=0,
            deflate=True,
            use_objstms=False,
            encryption=fitz.mupdf.PDF_ENCRYPT_NONE,
        )
        return buffer.getvalue()

    @staticmethod
    def _raw_doc_bytes(doc: fitz.Document) -> bytes:
        buffer = io.BytesIO()
        doc.save(buffer, **PDF_SAVE_KWARGS, encryption=fitz.mupdf.PDF_ENCRYPT_NONE)
        return buffer.getvalue()

    def _serialize_doc_bytes(self, doc: fitz.Document | None = None) -> bytes:
        target = doc if doc is not None else self._doc
        buffer = io.BytesIO()
        target.save(buffer, **self._save_kwargs())
        return buffer.getvalue()

    def current_file_size(self) -> int:
        if len(self._doc) == 0:
            return 0
        payload = self.save_to_bytes()
        return 0 if not payload else len(payload)

    def _clone_document(self) -> fitz.Document:
        payload = self.save_to_bytes()
        if not payload:
            return fitz.open()
        return PdfDocument._open_pdf_bytes(payload)

    @staticmethod
    def _safe_pixmap_from_xref(doc: fitz.Document, xref: int) -> fitz.Pixmap | None:
        """Decode an embedded image; return None when MuPDF cannot read it (e.g. JBIG2)."""
        try:
            pix = fitz.Pixmap(doc, xref)
        except Exception:
            return None
        if pix.colorspace is None:
            return None
        return pix

    @staticmethod
    def _xref_from_pdf_value(value: str) -> int:
        try:
            return int(str(value).split()[0])
        except (TypeError, ValueError, IndexError):
            return 0

    @staticmethod
    def _parse_smask_group_xref(value: str) -> int:
        match = _SMASK_GROUP_RE.search(str(value).replace("\n", " "))
        return int(match.group(1)) if match else 0

    @staticmethod
    def _pdf_bool_true(value: str) -> bool:
        normalized = str(value).strip().lower().lstrip("/")
        return normalized in {"true", "1"}

    @staticmethod
    def _read_image_mask_info(
        doc: fitz.Document, xref: int
    ) -> tuple[str, int] | None:
        """Return ('smask'|'mask_image'|'smask_dict'|'mask_colors', mask_xref)."""
        kind, value = doc.xref_get_key(xref, "SMask")
        if kind == "xref":
            mask_xref = PdfDocument._xref_from_pdf_value(value)
            if mask_xref > 0:
                return ("smask", mask_xref)
        elif kind not in {"", "null"}:
            mask_xref = PdfDocument._parse_smask_group_xref(value)
            if mask_xref > 0:
                return ("smask_dict", mask_xref)
        kind, value = doc.xref_get_key(xref, "Mask")
        if kind == "xref":
            mask_xref = PdfDocument._xref_from_pdf_value(value)
            if mask_xref > 0:
                return ("mask_image", mask_xref)
        if kind == "array":
            return ("mask_colors", 0)
        return None

    @staticmethod
    def _collect_mask_image_xrefs(doc: fitz.Document) -> set[int]:
        """Xrefs used as /SMask or /Mask images — must not be recompressed as photos."""
        found: set[int] = set()
        for xref in range(1, doc.xref_length()):
            try:
                if not doc.xref_is_image(xref):
                    continue
            except Exception:
                continue
            info = PdfDocument._read_image_mask_info(doc, xref)
            if info is None or info[0] == "mask_colors":
                continue
            if info[1] > 0:
                found.add(info[1])
        for page in doc:
            try:
                images = page.get_images(full=True)
            except Exception:
                continue
            for img in images:
                if len(img) > 1 and int(img[1]) > 0:
                    found.add(int(img[1]))
        return found

    @staticmethod
    def _load_mask_pixmap(doc: fitz.Document, xref: int) -> fitz.Pixmap | None:
        try:
            pix = fitz.Pixmap(doc, xref)
        except Exception:
            return None
        try:
            if pix.colorspace is not None:
                if pix.alpha or pix.colorspace.n != 1:
                    return fitz.Pixmap(fitz.csGRAY, pix)
                return pix
            # ImageMask stencil: colorspace is None; samples are 8-bit coverage.
            width, height = pix.width, pix.height
            raw = bytes(pix.samples)
            expected = width * height
            if pix.stride == width and len(raw) >= expected:
                samples = raw[:expected]
            elif pix.stride > 0:
                packed = bytearray()
                for row in range(height):
                    start = row * pix.stride
                    packed.extend(raw[start : start + width])
                samples = bytes(packed)
            else:
                return None
            return fitz.Pixmap(fitz.csGRAY, width, height, samples, 0)
        except Exception:
            return None

    @staticmethod
    def _soft_mask_needs_rewrite(
        doc: fitz.Document, mask_xref: int, width: int, height: int
    ) -> bool:
        try:
            if not doc.xref_is_image(mask_xref):
                return True
        except Exception:
            return True
        _, image_mask = doc.xref_get_key(mask_xref, "ImageMask")
        if PdfDocument._pdf_bool_true(image_mask):
            return True
        _, colorspace = doc.xref_get_key(mask_xref, "ColorSpace")
        if "DeviceGray" not in str(colorspace) and "Gray" not in str(colorspace):
            return True
        try:
            _, width_value = doc.xref_get_key(mask_xref, "Width")
            _, height_value = doc.xref_get_key(mask_xref, "Height")
            return int(width_value) != width or int(height_value) != height
        except (TypeError, ValueError):
            return True

    @staticmethod
    def _device_gray_samples(pix: fitz.Pixmap) -> bytes:
        gray = pix
        if gray.colorspace is None or gray.colorspace.n != 1 or gray.alpha:
            gray = fitz.Pixmap(fitz.csGRAY, pix)
        if gray.stride == gray.width:
            return bytes(gray.samples)
        packed = bytearray()
        raw = bytes(gray.samples)
        for row in range(gray.height):
            start = row * gray.stride
            packed.extend(raw[start : start + gray.width])
        return bytes(packed)

    @staticmethod
    def _write_device_gray_mask(
        doc: fitz.Document, mask_xref: int, pix: fitz.Pixmap
    ) -> None:
        gray = pix
        if gray.colorspace is None or gray.colorspace.n != 1 or gray.alpha:
            gray = fitz.Pixmap(fitz.csGRAY, pix)
        samples = PdfDocument._device_gray_samples(gray)
        pdf_object = (
            f"<< /Type /XObject /Subtype /Image"
            f" /Width {int(gray.width)} /Height {int(gray.height)}"
            f" /ColorSpace /DeviceGray /BitsPerComponent 8"
            f" /Length {len(samples)} >>"
        )
        doc.update_object(mask_xref, pdf_object)
        doc.update_stream(mask_xref, samples, new=True, compress=True)

    @staticmethod
    def _sync_soft_mask_size(
        doc: fitz.Document, mask_xref: int, width: int, height: int
    ) -> bool:
        """Make a mask a DeviceGray image matching the parent Width/Height."""
        if width <= 0 or height <= 0:
            return False
        if not PdfDocument._soft_mask_needs_rewrite(doc, mask_xref, width, height):
            return True
        pix = PdfDocument._load_mask_pixmap(doc, mask_xref)
        if pix is None:
            return False
        try:
            if pix.width != width or pix.height != height:
                pix = fitz.Pixmap(pix, width, height)
            PdfDocument._write_device_gray_mask(doc, mask_xref, pix)
            return True
        except Exception:
            return False

    @staticmethod
    def _pixmap_colorspace_name(pix: fitz.Pixmap) -> str:
        if pix.colorspace is None:
            return "DeviceRGB"
        if pix.colorspace.n == 1:
            return "DeviceGray"
        return "DeviceRGB"

    @staticmethod
    def _replace_image_jpeg_stream(
        doc: fitz.Document,
        xref: int,
        *,
        stream: bytes,
        width: int,
        height: int,
        colorspace: str,
        mask_xref: int = 0,
        mask_key: str | None = None,
    ) -> None:
        """Replace image samples with JPEG without dropping unrelated dict keys.

        ``update_stream(..., compress=True)`` relabels DCT bytes as FlateDecode
        and renders black. Keep ``compress=False`` and ``/DCTDecode``. Do not
        rebuild the whole dict: wiping ``/Mask`` colour-key arrays or rewriting
        a stencil ``/Mask`` as ``/SMask`` makes some images vanish.
        """
        _, old_colorspace = doc.xref_get_key(xref, "ColorSpace")
        doc.update_stream(xref, stream, new=True, compress=False)
        doc.xref_set_key(xref, "Filter", "/DCTDecode")
        doc.xref_set_key(xref, "Width", str(int(width)))
        doc.xref_set_key(xref, "Height", str(int(height)))
        doc.xref_set_key(xref, "ColorSpace", f"/{colorspace}")
        doc.xref_set_key(xref, "BitsPerComponent", "8")
        doc.xref_set_key(xref, "Length", str(len(stream)))
        doc.xref_set_key(xref, "DecodeParms", "null")
        old_cs = str(old_colorspace)
        color_changed = (
            "Indexed" in old_cs
            or "ICCBased" in old_cs
            or "DeviceCMYK" in old_cs
            or "Separation" in old_cs
            or "DeviceN" in old_cs
            or (
                colorspace == "DeviceGray"
                and "DeviceGray" not in old_cs
                and "Gray" not in old_cs
            )
            or (
                colorspace == "DeviceRGB"
                and "Indexed" not in old_cs
                and "DeviceRGB" not in old_cs
            )
        )
        if color_changed:
            doc.xref_set_key(xref, "Decode", "null")
        if mask_key == "SMask" and mask_xref > 0:
            doc.xref_set_key(xref, "SMask", f"{int(mask_xref)} 0 R")
            mask_kind, _mask_value = doc.xref_get_key(xref, "Mask")
            if mask_kind == "xref":
                doc.xref_set_key(xref, "Mask", "null")
        elif mask_key == "Mask" and mask_xref > 0:
            doc.xref_set_key(xref, "Mask", f"{int(mask_xref)} 0 R")

    @staticmethod
    def _is_micro_image_rect(display_rect: fitz.Rect) -> bool:
        if display_rect.is_empty:
            return True
        return max(display_rect.width, display_rect.height) < _MICRO_IMAGE_MAX_PT

    @staticmethod
    def _pixmap_for_jpeg_export(pix: fitz.Pixmap) -> fitz.Pixmap:
        """Prepare a pixmap for JPEG export (CMYK/alpha JPEG often renders as black)."""
        if pix.colorspace is None:
            return pix
        if pix.alpha or pix.colorspace.n not in (1, 3):
            return fitz.Pixmap(fitz.csRGB, pix)
        return pix

    @staticmethod
    def _jpeg_smaller_than(
        pix: fitz.Pixmap,
        old_size: int,
        jpeg_quality: int,
    ) -> bytes | None:
        """Return JPEG bytes smaller than old_size, trying lower qualities if needed."""
        if old_size <= 0:
            return pix.tobytes("jpeg", jpg_quality=jpeg_quality)
        qualities: list[int] = []
        for q in range(max(5, jpeg_quality), 4, -5):
            if q not in qualities:
                qualities.append(q)
        if 5 not in qualities:
            qualities.append(5)
        for q in qualities:
            stream = pix.tobytes("jpeg", jpg_quality=q)
            if len(stream) < old_size:
                return stream
        return None

    @staticmethod
    def _resample_single_image(
        doc: fitz.Document,
        xref: int,
        display_rect: fitz.Rect,
        page_index: int,
        *,
        target_dpi: int,
        jpeg_quality: int,
        min_effective_dpi: float | None = None,
        skip_if_display_dpi_met: bool = True,
        include_micro: bool = False,
        preserve_small_flate_max_bytes: int | None = None,
        require_smaller_stream: bool = False,
        smask_xref: int = 0,
        image_size_percent: int = 100,
    ) -> bool:
        """Downsample one embedded image to its on-page display size; return True if updated."""
        if display_rect.is_empty:
            return False
        if not include_micro and PdfDocument._is_micro_image_rect(display_rect):
            return False

        old_stream = doc.xref_stream_raw(xref) or b""
        old_size = len(old_stream)
        if preserve_small_flate_max_bytes is not None and old_size > 0:
            _, flt = doc.xref_get_key(xref, "Filter")
            if (
                "FlateDecode" in str(flt)
                and old_size <= preserve_small_flate_max_bytes
            ):
                return False

        target_w = max(1, int(display_rect.width * target_dpi / 72))
        target_h = max(1, int(display_rect.height * target_dpi / 72))
        size_scale = max(1, min(100, image_size_percent)) / 100.0
        if size_scale < 1.0:
            target_w = max(1, int(target_w * size_scale))
            target_h = max(1, int(target_h * size_scale))
        if min(target_w, target_h) < _MIN_RESAMPLE_EDGE_PX:
            return False
        effective_target_dpi = target_dpi * size_scale

        mask_info = PdfDocument._read_image_mask_info(doc, xref)
        if mask_info is None and smask_xref > 0:
            mask_info = ("smask", smask_xref)
        mask_kind, mask_object = mask_info if mask_info is not None else (None, 0)

        pix = PdfDocument._safe_pixmap_from_xref(doc, xref)
        if pix is None:
            return False

        scaled: fitz.Pixmap | None = None
        try:
            effective_dpi = PdfDocument._image_effective_dpi(pix, display_rect)
            if (
                min_effective_dpi is not None
                and effective_dpi > 0
                and effective_dpi < min_effective_dpi
            ):
                return False
            scaled = PdfDocument._downsample_pixmap(pix, target_w, target_h)
            resized = scaled.width < pix.width or scaled.height < pix.height
            if (
                skip_if_display_dpi_met
                and not resized
                and effective_dpi <= effective_target_dpi
            ):
                return False
            jpeg_pix = PdfDocument._pixmap_for_jpeg_export(scaled)
            if require_smaller_stream:
                stream = PdfDocument._jpeg_smaller_than(
                    jpeg_pix,
                    old_size,
                    jpeg_quality,
                )
                if stream is None:
                    return False
            else:
                stream = jpeg_pix.tobytes("jpeg", jpg_quality=jpeg_quality)

            parent_w, parent_h = jpeg_pix.width, jpeg_pix.height
            jpeg_mask_key: str | None = None
            jpeg_mask_xref = 0
            if mask_kind in {"smask", "smask_dict", "mask_image"} and mask_object > 0:
                if not PdfDocument._sync_soft_mask_size(
                    doc, mask_object, parent_w, parent_h
                ):
                    return False
                if mask_kind == "mask_image":
                    jpeg_mask_key = "SMask"
                    jpeg_mask_xref = mask_object
            PdfDocument._replace_image_jpeg_stream(
                doc,
                xref,
                stream=stream,
                width=parent_w,
                height=parent_h,
                colorspace=PdfDocument._pixmap_colorspace_name(jpeg_pix),
                mask_xref=jpeg_mask_xref,
                mask_key=jpeg_mask_key,
            )
            return True
        except Exception:
            return False
        finally:
            scaled = None
            pix = None

    @staticmethod
    def _recompress_images_individually(
        doc: fitz.Document,
        options: ReduceSizeOptions,
        *,
        target_dpi: int,
        dpi_threshold: int | None,
        image_progress: Callable[[int, int], None] | None = None,
        preserve_small_flate_max_bytes: int | None = None,
        require_smaller_stream: bool = False,
        skip_if_display_dpi_met: bool = False,
    ) -> None:
        """Recompress each embedded image; skip images that cannot be decoded."""
        quality = max(1, min(100, options.jpeg_quality))
        targets = PdfDocument._collect_image_resize_targets(doc)
        mask_xrefs = PdfDocument._collect_mask_image_xrefs(doc)
        total = len(targets)
        progress_stride = max(1, total // 50) if total else 1

        for index, (xref, (display_rect, page_index, smask)) in enumerate(
            targets.items(), start=1
        ):
            if image_progress is not None and (
                index == 1 or index == total or index % progress_stride == 0
            ):
                image_progress(index, total)
            if xref in mask_xrefs:
                continue
            PdfDocument._resample_single_image(
                doc,
                xref,
                display_rect,
                page_index,
                target_dpi=target_dpi,
                jpeg_quality=quality,
                min_effective_dpi=float(dpi_threshold)
                if dpi_threshold is not None
                else None,
                skip_if_display_dpi_met=skip_if_display_dpi_met,
                include_micro=False,
                preserve_small_flate_max_bytes=preserve_small_flate_max_bytes,
                require_smaller_stream=require_smaller_stream,
                smask_xref=smask,
                image_size_percent=options.image_size_percent,
            )

    @staticmethod
    def _rewrite_images_preserve_text(
        doc: fitz.Document,
        options: ReduceSizeOptions,
        *,
        target_dpi: int,
        dpi_threshold: int | None,
        image_progress: Callable[[int, int], None] | None = None,
        preserve_small_flate_max_bytes: int | None = None,
        require_smaller_stream: bool = False,
        skip_if_display_dpi_met: bool = False,
    ) -> None:
        """Recompress embedded images only; do not recolor or outline text."""
        PdfDocument._recompress_images_individually(
            doc,
            options,
            target_dpi=target_dpi,
            dpi_threshold=dpi_threshold,
            image_progress=image_progress,
            preserve_small_flate_max_bytes=preserve_small_flate_max_bytes,
            require_smaller_stream=require_smaller_stream,
            skip_if_display_dpi_met=skip_if_display_dpi_met,
        )

    @staticmethod
    def _optimize_jpeg_quality(quality_percent: int) -> int:
        """Map UI quality % (100 = default optimize baseline) to JPEG quality."""
        pct = max(1, min(100, quality_percent))
        return max(
            5,
            min(95, round(OPTIMIZE_DEFAULT_JPEG_QUALITY * pct / 100)),
        )

    @staticmethod
    def build_optimized_payload(
        source_bytes: bytes,
        options: OptimizeSizeOptions,
        *,
        status_callback: Callable[[str], None] | None = None,
        image_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Recompress embedded images at the chosen DPI. Leave streams and fonts as they are."""
        source = fitz.open(stream=source_bytes, filetype="pdf")
        try:
            return PdfDocument._optimize_document(
                source,
                options,
                status_callback=status_callback,
                image_progress=image_progress,
            )
        finally:
            source.close()

    @staticmethod
    def _optimize_document(
        source: fitz.Document,
        options: OptimizeSizeOptions,
        *,
        status_callback: Callable[[str], None] | None = None,
        image_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        working = fitz.open(stream=source.tobytes(), filetype="pdf")
        try:
            if status_callback is not None:
                status_callback(
                    f"이미지를 {options.image_dpi}dpi로 재압축하는 중... "
                    "(레이아웃·검색 유지)"
                )
            reduce_opts = ReduceSizeOptions(
                max_dpi=max(MIN_IMAGE_DPI, options.image_dpi),
                jpeg_quality=PdfDocument._optimize_jpeg_quality(
                    options.image_quality_percent
                ),
                image_size_percent=max(1, min(100, options.image_size_percent)),
            )
            target_dpi = max(MIN_IMAGE_DPI, options.image_dpi)
            dpi_threshold = target_dpi + 1
            try:
                PdfDocument._rewrite_images_preserve_text(
                    working,
                    reduce_opts,
                    target_dpi=target_dpi,
                    dpi_threshold=dpi_threshold,
                    image_progress=image_progress,
                    preserve_small_flate_max_bytes=OPTIMIZE_PRESERVE_FLATE_MAX_BYTES,
                    require_smaller_stream=True,
                    skip_if_display_dpi_met=True,
                )
            except Exception:
                if status_callback is not None:
                    status_callback("일부 이미지 재압축을 건너뛰고 계속합니다...")

            if status_callback is not None:
                status_callback("문서를 저장하는 중...")
            return working.tobytes(garbage=4, deflate=False, use_objstms=False)
        finally:
            working.close()

    @staticmethod
    def _collect_image_resize_targets(
        doc: fitz.Document,
    ) -> dict[int, tuple[fitz.Rect, int, int]]:
        """Map each image xref to its largest display rect, page index, and smask."""
        targets: dict[int, tuple[fitz.Rect, int, int]] = {}
        largest_area: dict[int, float] = {}
        for page_index in range(len(doc)):
            try:
                page = doc[page_index]
                images = page.get_images(full=True)
            except Exception:
                continue
            for img in images:
                xref = img[0]
                smask = int(img[1]) if len(img) > 1 else 0
                try:
                    rects = page.get_image_rects(xref)
                except Exception:
                    continue
                for rect in rects:
                    area = rect.width * rect.height
                    if area > largest_area.get(xref, 0.0):
                        largest_area[xref] = area
                        targets[xref] = (rect, page_index, smask)
        return targets

    @staticmethod
    def _image_effective_dpi(pix: fitz.Pixmap, display_rect: fitz.Rect) -> float:
        if display_rect.width <= 0 or display_rect.height <= 0:
            return 0.0
        return min(
            pix.width / display_rect.width * 72,
            pix.height / display_rect.height * 72,
        )

    @staticmethod
    def _embedded_image_effective_dpi(
        width: int,
        height: int,
        display_rect: fitz.Rect,
    ) -> float:
        if width <= 0 or height <= 0 or display_rect.width <= 0 or display_rect.height <= 0:
            return 0.0
        return min(
            width / display_rect.width * 72,
            height / display_rect.height * 72,
        )

    def get_document_image_dpi(self) -> int | None:
        """Area-weighted effective DPI of every raster image in the document (None if no images)."""
        weighted_dpi = 0.0
        total_area = 0.0
        for index in range(len(self._doc)):
            weighted, area = self._page_image_dpi_sums(index)
            weighted_dpi += weighted
            total_area += area
        if total_area <= 0:
            return None
        return int(round(weighted_dpi / total_area))

    def get_page_creation_dpi(self, index: int) -> int | None:
        """Area-weighted effective DPI of raster images embedded on one page."""
        weighted_dpi, total_area = self._page_image_dpi_sums(index)
        if total_area <= 0:
            return None
        return int(round(weighted_dpi / total_area))

    def _page_image_dpi_sums(self, index: int) -> tuple[float, float]:
        """(sum of dpi*area, sum of area) for the raster images placed on one page."""
        page = self._doc[index]
        try:
            images = page.get_images(full=True)
        except Exception:
            return 0.0, 0.0

        weighted_dpi = 0.0
        total_area = 0.0
        for img in images:
            xref = int(img[0])
            width = int(img[2]) if len(img) > 2 else 0
            height = int(img[3]) if len(img) > 3 else 0
            if width <= 0 or height <= 0:
                continue
            try:
                rects = page.get_image_rects(xref)
            except Exception:
                continue
            for rect in rects:
                if self._is_micro_image_rect(rect):
                    continue
                dpi = self._embedded_image_effective_dpi(width, height, rect)
                if dpi <= 0:
                    continue
                area = rect.width * rect.height
                weighted_dpi += dpi * area
                total_area += area

        return weighted_dpi, total_area

    @staticmethod
    def _downsample_pixmap(pix: fitz.Pixmap, target_w: int, target_h: int) -> fitz.Pixmap:
        scale = min(target_w / pix.width, target_h / pix.height, 1.0)
        if scale >= 1.0:
            return pix
        new_w = max(1, int(pix.width * scale))
        new_h = max(1, int(pix.height * scale))
        if pix.alpha:
            rgb = fitz.Pixmap(fitz.csRGB, pix)
            return fitz.Pixmap(rgb, new_w, new_h)
        return fitz.Pixmap(pix, new_w, new_h)

    def apply_reduced_payload(self, payload: bytes) -> tuple[int, int]:
        """Replace the open document with a pre-built optimized PDF payload."""
        if len(self._doc) == 0:
            raise ValueError("페이지가 없습니다.")
        before = len(self.save_to_bytes())
        self._record_undo_checkpoint()
        self._doc.close()
        self._doc = fitz.open(stream=payload, filetype="pdf")
        after = len(payload)
        self._touch()
        return before, after

    def mark_saved(self) -> None:
        self._modified = False

    def _touch(self) -> None:
        self._modified = True
        self._revision += 1

    def get_page_rect(self, index: int) -> fitz.Rect:
        return self._doc[index].rect

    def get_text_in_rect(self, index: int, rect: fitz.Rect) -> str:
        if rect.is_empty or rect.is_infinite:
            return ""
        page = self._doc[index]
        return page.get_text("text", clip=rect).strip()

    @staticmethod
    def _srgb_int_to_rgb(color: int) -> tuple[float, float, float]:
        return (
            ((color >> 16) & 0xFF) / 255.0,
            ((color >> 8) & 0xFF) / 255.0,
            (color & 0xFF) / 255.0,
        )

    @staticmethod
    def _needs_cjk_font(text: str) -> bool:
        return any(ord(ch) > 0x2000 for ch in text)

    @staticmethod
    def _insert_fontname_for_text(text: str) -> str:
        """Reserved PDF font name for insert_text — no TTF embed (korea/helv)."""
        return "korea" if PdfDocument._needs_cjk_font(text) else "helv"

    @staticmethod
    def _cjk_font_candidates() -> tuple[tuple[str, Path], ...]:
        home = Path.home()
        if sys.platform == "win32":
            system = Path(os.environ.get("WINDIR") or r"C:\Windows") / "Fonts"
            user = Path(os.environ.get("LOCALAPPDATA") or "") / "Microsoft" / "Windows" / "Fonts"
            names = (
                ("malgun", "malgun.ttf"),
                ("gulim", "gulim.ttc"),
                ("batang", "batang.ttc"),
            )
            return tuple(
                (name, folder / filename)
                for name, filename in names
                for folder in (system, user)
                if folder.name
            )
        if sys.platform == "darwin":
            return (
                ("apple-sd", Path("/System/Library/Fonts/AppleSDGothicNeo.ttc")),
                ("apple-sd", Path("/System/Library/Fonts/Supplemental/AppleSDGothicNeo.ttc")),
                ("apple-sd", Path("/Library/Fonts/AppleSDGothicNeo.ttc")),
                ("apple-sd", home / "Library/Fonts/AppleSDGothicNeo.ttc"),
                ("applegothic", Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf")),
                ("applegothic", Path("/Library/Fonts/AppleGothic.ttf")),
                ("applegothic", home / "Library/Fonts/AppleGothic.ttf"),
            )
        return (
            ("nanum", Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf")),
            ("noto", Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")),
            ("noto", Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc")),
        )

    @staticmethod
    @functools.lru_cache(maxsize=1)
    def _find_installed_cjk_font() -> tuple[str, str] | None:
        for name, path in PdfDocument._cjk_font_candidates():
            if path.is_file():
                return name, str(path)
        return None

    @staticmethod
    def _resolve_edit_font(text: str) -> tuple[str, str | None]:
        """Return (fontname, fontfile). Uses an installed Korean font for CJK text."""
        if not PdfDocument._needs_cjk_font(text):
            return "helv", None
        found = PdfDocument._find_installed_cjk_font()
        if found is None:
            return "", None
        return found[0], found[1]

    @staticmethod
    def _require_page_number_font(text: str) -> tuple[str, str | None]:
        fontname, fontfile = PdfDocument._resolve_edit_font(text)
        if PdfDocument._needs_cjk_font(text) and not fontfile:
            raise RuntimeError(
                "이 컴퓨터에 한글 폰트가 없습니다.\n"
                "Windows는 맑은 고딕, macOS는 Apple SD Gothic Neo가 있어야 "
                "한글 쪽 번호를 넣을 수 있습니다."
            )
        if fontfile:
            try:
                fitz.Font(fontfile=fontfile)
            except Exception as exc:
                raise RuntimeError(
                    "한글 폰트는 찾았지만 열 수 없습니다.\n"
                    f"{fontfile}"
                ) from exc
        return fontname, fontfile

    # Hit-test padding / nearest-line limit (PDF points) for inline text edit.
    _TEXT_LINE_HIT_PAD_X = 2.0
    _TEXT_LINE_HIT_PAD_Y = 3.0
    _TEXT_LINE_HIT_MAX_DIST = 8.0

    @staticmethod
    def _inflate_text_line_rect(bbox: fitz.Rect) -> fitz.Rect:
        pad_x = PdfDocument._TEXT_LINE_HIT_PAD_X
        pad_y = max(
            PdfDocument._TEXT_LINE_HIT_PAD_Y,
            float(bbox.height) * 0.25,
        )
        return fitz.Rect(
            bbox.x0 - pad_x,
            bbox.y0 - pad_y,
            bbox.x1 + pad_x,
            bbox.y1 + pad_y,
        )

    @staticmethod
    def _distance_to_rect(point: fitz.Point, rect: fitz.Rect) -> float:
        if rect.contains(point):
            return 0.0
        dx = 0.0
        if point.x < rect.x0:
            dx = rect.x0 - point.x
        elif point.x > rect.x1:
            dx = point.x - rect.x1
        dy = 0.0
        if point.y < rect.y0:
            dy = rect.y0 - point.y
        elif point.y > rect.y1:
            dy = point.y - rect.y1
        return (dx * dx + dy * dy) ** 0.5

    @staticmethod
    def _text_line_info_from_spans(
        bbox: fitz.Rect,
        spans: list,
    ) -> dict | None:
        text = "".join(span["text"] for span in spans)
        if not text.strip():
            return None
        first = spans[0]
        origin = first.get("origin", (bbox.x0, bbox.y1))
        return {
            "rect": (bbox.x0, bbox.y0, bbox.x1, bbox.y1),
            "text": text,
            "size": float(first.get("size", bbox.height)),
            "color": int(first.get("color", 0)),
            "origin": (float(origin[0]), float(origin[1])),
        }

    def find_text_line_at(
        self, page_index: int, x: float, y: float
    ) -> dict | None:
        """Return the text line under page-space point (x, y), or None.

        Uses a padded hit box first, then the nearest line within a small
        distance — so thin OCR lines and slightly off clicks still work.
        """
        if not (0 <= page_index < len(self._doc)):
            return None
        page = self._doc[page_index]
        point = fitz.Point(x, y)
        try:
            data = page.get_text("dict")
        except Exception:
            return None

        candidates: list[tuple[float, float, dict]] = []
        for block in data.get("blocks", []):
            if block.get("type", 0) != 0:
                continue
            for line in block.get("lines", []):
                spans = [s for s in line.get("spans", []) if s.get("text")]
                if not spans:
                    continue
                bbox = fitz.Rect(line["bbox"])
                if bbox.is_empty or bbox.is_infinite:
                    continue
                if self._rect_hits_page_number(page, bbox):
                    continue
                info = self._text_line_info_from_spans(bbox, spans)
                if info is None:
                    continue
                hit = self._inflate_text_line_rect(bbox)
                dist = self._distance_to_rect(point, hit)
                max_dist = max(
                    self._TEXT_LINE_HIT_MAX_DIST,
                    float(bbox.height) * 0.6,
                )
                if dist > max_dist:
                    continue
                # Prefer closer hits; on a tie prefer the tighter (smaller) line.
                area = abs(float(bbox.width) * float(bbox.height))
                candidates.append((dist, area, info))

        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2]

    def _sample_background_color(
        self, page, rect: fitz.Rect
    ) -> tuple[float, float, float]:
        """Sample a pixel just outside the text line to reuse as redaction fill."""
        candidates = [
            (rect.x0, rect.y0 - 1.5),
            (rect.x1 + 1.5, (rect.y0 + rect.y1) / 2),
            (rect.x0 - 1.5, (rect.y0 + rect.y1) / 2),
        ]
        page_rect = page.rect
        for cx, cy in candidates:
            if not (page_rect.x0 <= cx <= page_rect.x1 and page_rect.y0 <= cy <= page_rect.y1):
                continue
            clip = fitz.Rect(cx, cy, cx + 1, cy + 1)
            try:
                pix = page.get_pixmap(clip=clip, alpha=False)
            except Exception:
                continue
            if pix.width and pix.height:
                px = pix.pixel(0, 0)
                return (px[0] / 255.0, px[1] / 255.0, px[2] / 255.0)
        return (1.0, 1.0, 1.0)

    def overwrite_text_line(
        self,
        page_index: int,
        rect: tuple[float, float, float, float],
        origin: tuple[float, float],
        new_text: str,
        size: float,
        color: int,
        *,
        record_undo: bool = True,
    ) -> bool:
        """Replace a single text line: redact the original, insert *new_text*."""
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        line_rect = fitz.Rect(rect)
        if line_rect.is_empty or line_rect.is_infinite:
            return False

        if record_undo:
            self._record_undo_checkpoint()

        if self._rect_hits_page_number(page, line_rect):
            return False
        fill = self._sample_background_color(page, line_rect)
        redact_rect = fitz.Rect(line_rect)
        redact_rect.y0 -= 1
        redact_rect.y1 += 1
        for marker in self._page_number_rects(page):
            if redact_rect.intersects(marker):
                redact_rect = self._rect_minus_overlap(redact_rect, marker)
                if redact_rect is None:
                    return False
        page.add_redact_annot(redact_rect, fill=fill)
        try:
            page.apply_redactions(images=getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0))
        except TypeError:
            page.apply_redactions()

        text = new_text.rstrip("\n")
        if text.strip():
            rgb = self._srgb_int_to_rgb(color)
            point = fitz.Point(origin)
            self._write_line_text(page, point, text, size, rgb)

        self._touch()
        return True

    def _write_line_text(
        self,
        page,
        origin: fitz.Point,
        text: str,
        size: float,
        rgb: tuple[float, float, float],
    ) -> None:
        """Draw *text* at baseline *origin* without embedding a system TTF.

        Uses PyMuPDF reserved names (``korea`` / ``helv``) so short typo fixes
        do not inflate the PDF with Malgun Gothic (or similar) subsets.
        """
        fontname = self._insert_fontname_for_text(text)
        try:
            page.insert_text(
                origin,
                text,
                fontsize=size,
                color=rgb,
                fontname=fontname,
                overlay=True,
            )
            return
        except Exception:
            pass
        if fontname != "helv":
            try:
                page.insert_text(
                    origin,
                    text,
                    fontsize=size,
                    color=rgb,
                    fontname="helv",
                    overlay=True,
                )
            except Exception:
                pass

    def apply_page_numbers(
        self,
        options: PageNumberOptions,
        *,
        record_undo: bool = True,
    ) -> int:
        """Insert or remove page numbers. Returns the number of pages changed."""
        if len(self._doc) == 0:
            return 0
        if not options.remove_only:
            sample = format_page_number_text(
                options.start_number,
                options.style,
                options.add_hyphens,
                options.prefix,
                options.suffix,
            )
            self._require_page_number_font(sample)
        if record_undo:
            self._record_undo_checkpoint()
        wipe_history = [
            self._collect_page_number_wipe_rects(self._doc[page_index])
            for page_index in range(len(self._doc))
        ]
        removed = self._remove_page_numbers_impl()
        if options.remove_only:
            if removed:
                self._touch()
            return removed

        applied = 0
        for page_index in range(len(self._doc)):
            number = page_number_for_index(page_index, options)
            if number is None:
                continue
            text = format_page_number_text(
                number,
                options.style,
                options.add_hyphens,
                options.prefix,
                options.suffix,
            )
            if self._insert_page_number(
                page_index,
                text,
                options,
                extra_wipe_rects=wipe_history[page_index],
            ):
                applied += 1
        if applied or removed:
            self._touch()
        return applied

    def _insert_page_number(
        self,
        page_index: int,
        text: str,
        options: PageNumberOptions,
        extra_wipe_rects: list[fitz.Rect] | None = None,
    ) -> bool:
        if not text.strip() or not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        fontname, fontfile = self._require_page_number_font(text)
        try:
            font = fitz.Font(fontfile=fontfile) if fontfile else fitz.Font("helv")
        except Exception:
            if self._needs_cjk_font(text):
                return False
            font = fitz.Font("helv")
            fontname, fontfile = "helv", None
        text_width = float(font.text_length(text, fontsize=options.font_size))
        _insert_origin, marker = page_number_insert_geometry(
            page,
            text_width,
            options.font_size,
            options.position,
            options.margin_x_mm,
            options.margin_y_mm,
        )
        marker = page_number_background_rect(marker, options.font_size)
        if not options.background_transparent:
            try:
                page.draw_rect(
                    marker,
                    color=None,
                    fill=options.background_rgb,
                    width=0,
                    overlay=True,
                )
            except Exception:
                page.draw_rect(marker, fill=options.background_rgb, overlay=True)
        written = self._write_page_number_text(
            page,
            _insert_origin,
            text,
            options.font_size,
            options.color_rgb,
            fontname,
            fontfile,
            rotate=page.rotation,
        )
        if not written:
            return False
        self._add_page_number_marker(
            page,
            marker,
            options,
            extra_wipe_rects=extra_wipe_rects,
        )
        return True

    def load_applied_page_number_options(self) -> PageNumberOptions | None:
        """Return settings stored on existing page-number markers, if any."""
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            for annot in PdfDocument._iter_page_annots(page):
                if not is_page_number_annot(annot):
                    continue
                content = ((annot.info or {}).get("content") or "").strip()
                parsed = parse_page_number_options(content)
                if parsed is not None:
                    return parsed
                return self._infer_page_number_options(page_index, page, annot, content)
        return None

    def _infer_page_number_options(
        self,
        page_index: int,
        page,
        annot,
        content: str,
    ) -> PageNumberOptions:
        style, add_hyphens, displayed = infer_page_number_style(content)
        start_page = page_index + 1
        font_size = DEFAULT_PAGE_NUMBER_SIZE
        color_rgb = DEFAULT_PAGE_NUMBER_RGB
        clip = fitz.Rect(annot.rect)
        try:
            data = page.get_text("dict", clip=clip)
        except Exception:
            data = {}
        for block in data.get("blocks", []):
            if block.get("type", 0) != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = (span.get("text") or "").strip()
                    if not text:
                        continue
                    font_size = float(span.get("size") or font_size)
                    color_rgb = self._srgb_int_to_rgb(int(span.get("color", 0)))
                    if not content:
                        style, add_hyphens, displayed = infer_page_number_style(text)
                    break
        return PageNumberOptions(
            position=infer_position_from_rect(page, clip),
            style=style,
            add_hyphens=add_hyphens,
            start_page=start_page,
            end_page=0,
            start_number=displayed,
            font_size=font_size,
            color_rgb=color_rgb,
            background_transparent=False,
        )

    @staticmethod
    def _write_page_number_text(
        page,
        origin: fitz.Point,
        text: str,
        size: float,
        rgb: tuple[float, float, float],
        fontname: str,
        fontfile: str | None,
        *,
        rotate: int = 0,
    ) -> bool:
        if PdfDocument._needs_cjk_font(text) and not fontfile:
            return False
        kwargs: dict[str, object] = {
            "fontsize": size,
            "color": rgb,
            "fontname": fontname if fontname else "helv",
            "rotate": rotate,
            "overlay": True,
        }
        if fontfile:
            kwargs["fontfile"] = fontfile
        try:
            page.insert_text(origin, text, **kwargs)
            return True
        except Exception:
            if PdfDocument._needs_cjk_font(text):
                return False
        try:
            page.insert_text(
                origin,
                text,
                fontsize=size,
                color=rgb,
                fontname="helv",
                rotate=rotate,
                overlay=True,
            )
            return True
        except Exception:
            return False

    def _page_number_rects(self, page) -> list[fitz.Rect]:
        return [
            fitz.Rect(annot.rect)
            for annot in PdfDocument._iter_page_annots(page)
            if is_page_number_annot(annot)
        ]

    def _rect_hits_page_number(self, page, rect: fitz.Rect) -> bool:
        probe = fitz.Rect(rect)
        if probe.is_empty or probe.is_infinite:
            return False
        for marker in self._page_number_rects(page):
            inter = probe & marker
            if inter.is_empty:
                continue
            probe_area = max(probe.get_area(), 1.0)
            marker_area = max(marker.get_area(), 1.0)
            if inter.get_area() >= 0.35 * min(probe_area, marker_area):
                return True
        return False

    @staticmethod
    def _rect_minus_overlap(rect: fitz.Rect, other: fitz.Rect) -> fitz.Rect | None:
        clipped = fitz.Rect(rect)
        inter = clipped & other
        if inter.is_empty:
            return clipped
        candidates = [
            fitz.Rect(clipped.x0, clipped.y0, clipped.x1, inter.y0),
            fitz.Rect(clipped.x0, inter.y1, clipped.x1, clipped.y1),
            fitz.Rect(clipped.x0, clipped.y0, inter.x0, clipped.y1),
            fitz.Rect(inter.x1, clipped.y0, clipped.x1, clipped.y1),
        ]
        leftovers = [
            piece
            for piece in candidates
            if not piece.is_empty and piece.width >= 2 and piece.height >= 2
        ]
        if not leftovers:
            return None
        return max(leftovers, key=lambda piece: piece.get_area())

    @staticmethod
    def _add_page_number_marker(
        page,
        rect: fitz.Rect,
        options: PageNumberOptions,
        extra_wipe_rects: list[fitz.Rect] | None = None,
    ) -> None:
        annot = page.add_rect_annot(rect)
        annot.set_colors(stroke=None, fill=None)
        annot.set_border(width=0)
        annot.set_opacity(0)
        wipe_rects = [
            (float(item.x0), float(item.y0), float(item.x1), float(item.y1))
            for item in (extra_wipe_rects or [])
            if not item.is_empty
        ]
        wipe_rects.append((float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)))
        annot.set_info(
            title=PAGE_NUMBER_ANNOT_TITLE,
            content=serialize_page_number_options(options, wipe_rects=wipe_rects[-12:]),
        )
        annot.set_flags(2 | 32)  # Hidden | NoView
        annot.update()

    @staticmethod
    def _inflate_rect(rect: fitz.Rect, pad: float) -> fitz.Rect:
        grown = fitz.Rect(rect)
        grown.x0 -= pad
        grown.y0 -= pad
        grown.x1 += pad
        grown.y1 += pad
        grown.normalize()
        return grown

    def _collect_page_number_wipe_rects(self, page) -> list[fitz.Rect]:
        rects: list[fitz.Rect] = []
        for annot in PdfDocument._iter_page_annots(page):
            if not is_page_number_annot(annot):
                continue
            rects.append(fitz.Rect(annot.rect))
            content = ((annot.info or {}).get("content") or "")
            rects.extend(parse_wipe_rects(content))
        unique: list[fitz.Rect] = []
        for rect in rects:
            if rect.is_empty or rect.is_infinite:
                continue
            rect.normalize()
            if any(abs(existing.x0 - rect.x0) < 0.4 and abs(existing.y0 - rect.y0) < 0.4
                   and abs(existing.x1 - rect.x1) < 0.4 and abs(existing.y1 - rect.y1) < 0.4
                   for existing in unique):
                continue
            unique.append(rect)
        return unique

    def _remove_page_numbers_impl(self) -> int:
        changed = 0
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            rects = self._collect_page_number_wipe_rects(page)
            markers = [
                annot
                for annot in PdfDocument._iter_page_annots(page)
                if is_page_number_annot(annot)
            ]
            if not markers and not rects:
                continue
            for annot in markers:
                page.delete_annot(annot)
            for rect in rects:
                wipe = self._inflate_rect(rect, 3.0)
                page.add_redact_annot(wipe, fill=None)
            try:
                page.apply_redactions(images=getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0))
            except TypeError:
                page.apply_redactions()
            changed += 1
        return changed

    @staticmethod
    def _word_visual_y(word) -> float:
        return 0.5 * (float(word[1]) + float(word[3]))

    @staticmethod
    def _word_line_id(word) -> tuple[int, int]:
        """Group words by on-page row, not PDF insertion block order."""
        return (int(round(PdfDocument._word_visual_y(word) / 6.0)), 0)

    @staticmethod
    def _row_word_clusters(row: list) -> list[list]:
        """Split one visual row into horizontal clusters separated by a wide gap."""
        if not row:
            return []
        ordered = sorted(row, key=lambda item: float(item[0]))
        if len(ordered) == 1:
            return [ordered]
        heights = sorted(float(item[3] - item[1]) for item in ordered)
        threshold = max(heights[len(heights) // 2] * 2.0, 1.0)
        clusters: list[list] = [[ordered[0]]]
        for prev, cur in zip(ordered, ordered[1:]):
            if float(cur[0]) - float(prev[2]) > threshold:
                clusters.append([cur])
            else:
                clusters[-1].append(cur)
        return clusters

    @staticmethod
    def _main_cluster(clusters: list[list]) -> list:
        if not clusters:
            return []
        return max(clusters, key=lambda c: sum(len(str(item[4])) for item in c))

    @staticmethod
    def _cluster_containing(clusters: list[list], word) -> list:
        """Cluster that owns *word*, or the main cluster if it is somehow missing."""
        wid = id(word)
        for cluster in clusters:
            if any(id(item) == wid for item in cluster):
                return cluster
        return PdfDocument._main_cluster(clusters)

    @staticmethod
    def _drop_detached_words(words: list) -> list:
        """Remove words split off from their line by a wide horizontal gap.

        OCR layers often carry stray marks or margin noise on the same visual row
        as body text. Line selection would stretch over them, so a word cluster
        separated by more than about two word heights from the line's main text
        is treated as not part of the selectable text.
        """
        if len(words) < 2:
            return list(words)
        rows: dict[tuple[int, int], list] = {}
        for word in words:
            rows.setdefault(PdfDocument._word_line_id(word), []).append(word)
        detached: set[int] = set()
        for row in rows.values():
            clusters = PdfDocument._row_word_clusters(row)
            if len(clusters) < 2:
                continue
            main = PdfDocument._main_cluster(clusters)
            for cluster in clusters:
                if cluster is not main:
                    detached.update(id(item) for item in cluster)
        return [word for word in words if id(word) not in detached]

    @staticmethod
    def _word_sort_key(word) -> tuple[int, float, int]:
        return (
            int(round(PdfDocument._word_visual_y(word) / 6.0)),
            float(word[0]),
            int(word[7]),
        )

    @staticmethod
    def _word_index_at_point(words: list, point: fitz.Point) -> int:
        """Index of the word under *point*, or -1 when nothing is nearby.

        Unlimited nearest-word snap made empty-area and OCR-margin drags
        select distant text. Keep a small pad (same idea as inline text hit)
        so slightly off clicks still work without leaping across the page.
        """
        if not words:
            return -1
        containing = [
            index
            for index, word in enumerate(words)
            if fitz.Rect(word[:4]).contains(point)
        ]
        if containing:
            return containing[0]
        best_index = -1
        best_distance = float("inf")
        for index, word in enumerate(words):
            rect = fitz.Rect(word[:4])
            if rect.is_empty or rect.is_infinite:
                continue
            hit = PdfDocument._inflate_text_line_rect(rect)
            dist = PdfDocument._distance_to_rect(point, hit)
            max_dist = max(
                PdfDocument._TEXT_LINE_HIT_MAX_DIST,
                float(rect.height) * 0.6,
            )
            if dist > max_dist:
                continue
            if dist < best_distance:
                best_distance = dist
                best_index = index
        return best_index

    @staticmethod
    def _selection_text_from_words(words: list) -> str:
        if not words:
            return ""
        lines: list[str] = []
        parts: list[str] = []
        previous = None
        for word in words:
            token = str(word[4]).strip()
            if not token:
                continue
            if previous is not None:
                if PdfDocument._word_line_id(word) != PdfDocument._word_line_id(previous):
                    lines.append("".join(parts))
                    parts = []
                elif not (
                    len(word) > 8 and len(previous) > 8
                    and word[5:7] == previous[5:7]
                    and word[7] == previous[7] + 1 and not word[8]
                ):
                    parts.append(" ")
            parts.append(token)
            previous = word
        if parts:
            lines.append("".join(parts))
        return "\n".join(lines)

    @staticmethod
    def _plain_text_to_markup_text(text: str) -> str:
        """Apply markup line-join rules to plain extracted text."""
        if not text:
            return ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return text.strip()
        result: list[str] = []
        for line_text in lines:
            if result and result[-1].rstrip().endswith("."):
                result.append(" ")
            result.append(line_text)
        return "".join(result)

    @staticmethod
    def _words_from_highlight_quads(words: list, quad_rects: list[fitz.Rect]) -> list:
        if not quad_rects:
            return []
        matched: list = []
        seen: set[tuple[int, int, int]] = set()
        for word in words:
            word_rect = fitz.Rect(word[:4])
            word_key = PdfDocument._word_sort_key(word)
            if word_key in seen:
                continue
            for quad_rect in quad_rects:
                # Rectangles written to PDF may round at a shared character
                # edge; an intersection alone would pick up its neighbor.
                hit = (
                    quad_rect.contains(PdfDocument._rect_center(word_rect))
                    if len(word) > 8 else word_rect.intersects(quad_rect)
                )
                if hit:
                    seen.add(word_key)
                    matched.append(word)
                    break
        return sorted(matched, key=PdfDocument._word_sort_key)

    @staticmethod
    def _join_continued_text_parts(parts: list[str]) -> str:
        """Join cross-page segments with spaces instead of line breaks."""
        return " ".join(part.strip() for part in parts if part.strip())

    @staticmethod
    def _words_in_reading_order(page, page_rect: fitz.Rect) -> list:
        words = page.get_text("words", clip=page_rect)
        if not words:
            return []
        return sorted(words, key=PdfDocument._word_sort_key)

    @staticmethod
    def _rect_center(rect: fitz.Rect) -> fitz.Point:
        return fitz.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)

    @staticmethod
    def _word_center_in_rect(word, page_rect: fitz.Rect) -> bool:
        return page_rect.contains(PdfDocument._rect_center(fitz.Rect(word[:4])))

    @staticmethod
    def _words_for_markup_in_rect(
        page,
        page_rect: fitz.Rect,
        selected_words: list | tuple | None = None,
    ) -> list:
        if selected_words:
            return sorted(selected_words, key=PdfDocument._word_sort_key)
        words = page.get_text("words")
        matched = [
            word
            for word in words
            if PdfDocument._word_center_in_rect(word, page_rect)
        ]
        if not matched:
            matched = [
                word
                for word in words
                if page_rect.contains(fitz.Rect(word[:4]))
            ]
        return sorted(matched, key=PdfDocument._word_sort_key)

    @staticmethod
    def _quad_from_rect(rect: fitz.Rect) -> fitz.Quad:
        return fitz.Quad(
            fitz.Point(rect.x0, rect.y1),
            fitz.Point(rect.x1, rect.y1),
            fitz.Point(rect.x0, rect.y0),
            fitz.Point(rect.x1, rect.y0),
        )

    @staticmethod
    def _body_column_right(words: list) -> float | None:
        """Right edge of the body text column, from line ends of the page's words.

        Uses the 90th percentile of the line-end x of lines with 3+ words, so one
        short or stray line does not decide the edge. Returns None if too few lines.
        """
        rows: dict[tuple[int, int], list] = {}
        for word in words:
            rows.setdefault(PdfDocument._word_line_id(word), []).append(word)
        ends = sorted(
            max(float(item[2]) for item in row)
            for row in rows.values()
            if len(row) >= 3
        )
        if len(ends) < 3:
            return None
        return ends[int(0.9 * (len(ends) - 1))]

    @staticmethod
    def _page_body_right(page) -> float | None:
        return PdfDocument._body_column_right(PdfDocument._drop_detached_words(page.get_text("words")))

    # Keep in sync with pdf_editor.ocr.OCR_ANNOT_TITLE (avoid import cycle).
    _OCR_ANNOT_TITLE = "tpe:ocr"

    @staticmethod
    def _ocr_annot_rects(page) -> list[fitz.Rect]:
        """Invisible OCR detection boxes — they track visible glyphs better than font metrics."""
        rects: list[fitz.Rect] = []
        for annot in PdfDocument._iter_page_annots(page):
            try:
                if (annot.info.get("title") or "") != PdfDocument._OCR_ANNOT_TITLE:
                    continue
            except Exception:
                continue
            rect = fitz.Rect(annot.rect)
            if rect.is_empty or rect.is_infinite:
                continue
            rects.append(rect)
        return rects

    @staticmethod
    def _text_selection_units(page, ocr_rects: list[fitz.Rect]) -> list:
        """Use character boxes for marked OCR lines; leave native words intact."""
        if not ocr_rects:
            return page.get_text("words")
        # A shared TextPage keeps the block/line IDs identical in both views.
        text_page = page.get_textpage(flags=fitz.TEXTFLAGS_WORDS)
        words = page.get_text("words", textpage=text_page)
        if not words:
            return words

        replacements = {}
        claimed_boxes: dict[int, tuple[int, int]] = {}
        ambiguous_boxes: set[int] = set()
        for block in page.get_text("rawdict", textpage=text_page)["blocks"]:
            for line_index, line in enumerate(block.get("lines", [])):
                spans = line["spans"]
                if (
                    not spans or line["wmode"] != 0 or line["dir"][0] < 0.99
                    or any(span.get("alpha") != 0 or span.get("bidi") for span in spans)
                ):
                    continue
                chars = [char for span in spans for char in span["chars"]]
                x0, baseline = spans[0]["origin"]
                matches = [
                    (abs(rect.x0 - x0), abs(PdfDocument._rect_center(rect).y - baseline), index)
                    for index, rect in enumerate(ocr_rects)
                    if abs(rect.x0 - x0) <= 2 and rect.y0 <= baseline <= rect.y1
                ]
                if not chars or not matches:
                    continue
                _, _, box_index = min(matches)
                box = ocr_rects[box_index]
                raw_right = max(char["bbox"][2] for char in chars)
                if raw_right <= x0 or box.x1 <= x0:
                    continue
                key = (block["number"], line_index)
                if box_index in claimed_boxes:
                    ambiguous_boxes.add(box_index)
                    replacements.pop(claimed_boxes[box_index], None)
                if box_index in ambiguous_boxes:
                    continue
                claimed_boxes[box_index] = key
                scale = (box.x1 - x0) / (raw_right - x0)
                _, top, _, bottom = line["bbox"]
                units = []
                space_before = False
                for char in chars:
                    value = char["c"]
                    if value.isspace():
                        space_before = True
                        continue
                    left, _, right, _ = char["bbox"]
                    if left >= right or top >= bottom:
                        # Keep the original extraction for unsupported geometry.
                        units = []
                        break
                    units.append((
                        x0 + (left - x0) * scale, top,
                        x0 + (right - x0) * scale, bottom,
                        value, *key, len(units), space_before,
                    ))
                    space_before = False
                if units:
                    replacements[key] = units

        if not replacements:
            return words
        return [
            word for word in words if word[5:7] not in replacements
        ] + [unit for units in replacements.values() for unit in units]

    @staticmethod
    def _ocr_clip_right_for_words(
        ocr_rects: list[fitz.Rect], words: list
    ) -> float | None:
        """Right edge of the OCR box covering this line's words.

        Invisible OCR text often uses a substitute font whose advance is wider
        than the scan glyphs. The tpe:ocr annot still marks the detector box, so
        highlight bands should stop there instead of following font metrics.
        """
        if not ocr_rects or not words:
            return None
        y0 = min(float(word[1]) for word in words)
        y1 = max(float(word[3]) for word in words)
        x0 = min(float(word[0]) for word in words)
        x1 = max(float(word[2]) for word in words)
        hits: list[float] = []
        for rect in ocr_rects:
            if rect.y1 < y0 or rect.y0 > y1:
                continue
            # Word metrics may already spill past the detector box on the right.
            if rect.x1 < x0 or rect.x0 > x1:
                continue
            hits.append(float(rect.x1))
        return min(hits) if hits else None

    @staticmethod
    def _clip_quad_right(x0: float, x1: float, clip_right: float | None) -> float:
        """Trim a highlight band's right edge to the body/cluster bound.

        OCR word boxes often run past the visible glyphs. Always clamp when a
        bound is known so the selection band does not spill into the margin.
        """
        if clip_right is None or x1 <= clip_right:
            return x1
        return max(x0, clip_right)

    @staticmethod
    def _markup_quads_from_words(
        words: list,
        clip_right: float | None = None,
        ocr_rects: list[fitz.Rect] | None = None,
    ) -> list[fitz.Quad]:
        """Build highlight quads as one continuous band per text line.

        Per-word boxes leave vertical gaps and jagged top/bottom edges; merging
        each line into a single rect keeps selection and markup visually smooth.
        """
        if not words:
            return []
        ordered = sorted(words, key=PdfDocument._word_sort_key)
        quads: list[fitz.Quad] = []
        line_words: list = [ordered[0]]
        current_line = PdfDocument._word_line_id(ordered[0])

        def flush_line(words_on_line: list) -> None:
            if not words_on_line:
                return
            x0 = min(word[0] for word in words_on_line)
            y0 = min(word[1] for word in words_on_line)
            # Character units already fit their own detector boxes. A page-wide
            # bound would cut legitimate characters in longer or side columns.
            fitted_ocr = all(len(word) > 8 for word in words_on_line)
            bound = None if fitted_ocr else clip_right
            if ocr_rects and not fitted_ocr:
                ocr_bound = PdfDocument._ocr_clip_right_for_words(ocr_rects, words_on_line)
                if ocr_bound is not None:
                    bound = ocr_bound if bound is None else min(bound, ocr_bound)
            x1 = PdfDocument._clip_quad_right(
                x0, max(word[2] for word in words_on_line), bound
            )
            y1 = max(word[3] for word in words_on_line)
            quads.append(PdfDocument._quad_from_rect(fitz.Rect(x0, y0, x1, y1)))

        for word in ordered[1:]:
            if PdfDocument._word_line_id(word) != current_line:
                flush_line(line_words)
                line_words = [word]
                current_line = PdfDocument._word_line_id(word)
            else:
                line_words.append(word)
        flush_line(line_words)
        return quads

    @staticmethod
    def _markup_highlight_rects_from_words(
        words: list,
        zoom: float,
        clip_right: float | None = None,
        ocr_rects: list[fitz.Rect] | None = None,
    ) -> list[tuple[float, float, float, float]]:
        rects: list[tuple[float, float, float, float]] = []
        for quad in PdfDocument._markup_quads_from_words(words, clip_right, ocr_rects):
            rect = quad.rect
            rects.append(
                (
                    rect.x0 * zoom,
                    rect.y0 * zoom,
                    (rect.x1 - rect.x0) * zoom,
                    (rect.y1 - rect.y0) * zoom,
                )
            )
        return rects

    @staticmethod
    def _word_quads_from_words(
        words: list,
        clip_right: float | None = None,
        ocr_rects: list[fitz.Rect] | None = None,
    ) -> list[fitz.Quad]:
        return PdfDocument._markup_quads_from_words(words, clip_right, ocr_rects)

    def get_text_block_selection(
        self,
        page_index: int,
        anchor: fitz.Point,
        cursor: fitz.Point,
        zoom: float,
    ) -> tuple[fitz.Rect | None, list[tuple[float, float, float, float]], str, list]:
        """Select words line-wise: dragging down/up includes full intermediate lines.

        Hit-testing still sees every extractable word (so OCR side clusters stay
        selectable). Once a hit cluster is known, selection on that line stays
        inside that cluster — same-row margin noise no longer stretches the band.
        Intermediate full lines use each row's main (body) cluster only.
        """
        if not (0 <= page_index < len(self._doc)):
            return None, [], "", []
        page = self._doc[page_index]
        ocr_rects = self._ocr_annot_rects(page)
        words = self._text_selection_units(page, ocr_rects)
        if not words:
            return None, [], "", []

        rows: dict[tuple[int, int], list] = {}
        for word in words:
            rows.setdefault(self._word_line_id(word), []).append(word)
        row_clusters = {
            line: self._row_word_clusters(row) for line, row in rows.items()
        }

        anchor_idx = self._word_index_at_point(words, anchor)
        cursor_idx = self._word_index_at_point(words, cursor)
        # One end may land in empty space while the other hits text (drag onto
        # a word). Treat the miss as the hit so a single nearby word selects;
        # both missing means a true empty-area drag.
        if anchor_idx < 0 and cursor_idx < 0:
            return None, [], "", []
        if anchor_idx < 0:
            anchor_idx = cursor_idx
        if cursor_idx < 0:
            cursor_idx = anchor_idx
        anchor_word = words[anchor_idx]
        cursor_word = words[cursor_idx]

        line_id = self._word_line_id
        word_key = self._word_sort_key
        anchor_line = line_id(anchor_word)
        cursor_line = line_id(cursor_word)
        anchor_cluster = self._cluster_containing(
            row_clusters.get(anchor_line, []), anchor_word
        )
        cursor_cluster = self._cluster_containing(
            row_clusters.get(cursor_line, []), cursor_word
        )
        selected: list = []

        def allow_on_line(line, word, *, end_cluster: list | None = None) -> bool:
            clusters = row_clusters.get(line, [])
            if end_cluster is not None:
                allowed = end_cluster
            else:
                allowed = self._main_cluster(clusters) if clusters else []
            if not allowed:
                return True
            allowed_ids = {id(item) for item in allowed}
            return id(word) in allowed_ids

        if anchor_line == cursor_line:
            # Same visual row: stay inside the cluster the drag started on so a
            # drag into the margin does not pull in detached OCR noise.
            cluster = anchor_cluster or cursor_cluster
            lo_key, hi_key = sorted((word_key(anchor_word), word_key(cursor_word)))
            if cluster:
                cluster_keys = [word_key(item) for item in cluster]
                lo_key = max(lo_key, min(cluster_keys))
                hi_key = min(hi_key, max(cluster_keys))
            for word in words:
                if line_id(word) != anchor_line:
                    continue
                if not allow_on_line(anchor_line, word, end_cluster=cluster):
                    continue
                current_key = word_key(word)
                if lo_key <= current_key <= hi_key:
                    selected.append(word)
        elif anchor_line < cursor_line:
            anchor_key = word_key(anchor_word)
            cursor_key = word_key(cursor_word)
            for word in words:
                current_line = line_id(word)
                current_key = word_key(word)
                if current_line == anchor_line:
                    if current_key >= anchor_key and allow_on_line(
                        current_line, word, end_cluster=anchor_cluster
                    ):
                        selected.append(word)
                elif current_line == cursor_line:
                    if current_key <= cursor_key and allow_on_line(
                        current_line, word, end_cluster=cursor_cluster
                    ):
                        selected.append(word)
                elif anchor_line < current_line < cursor_line:
                    if allow_on_line(current_line, word):
                        selected.append(word)
        else:
            anchor_key = word_key(anchor_word)
            cursor_key = word_key(cursor_word)
            for word in words:
                current_line = line_id(word)
                current_key = word_key(word)
                if current_line == cursor_line:
                    if current_key >= cursor_key and allow_on_line(
                        current_line, word, end_cluster=cursor_cluster
                    ):
                        selected.append(word)
                elif current_line == anchor_line:
                    if current_key <= anchor_key and allow_on_line(
                        current_line, word, end_cluster=anchor_cluster
                    ):
                        selected.append(word)
                elif cursor_line < current_line < anchor_line:
                    if allow_on_line(current_line, word):
                        selected.append(word)

        if not selected:
            return None, [], "", []

        selected.sort(key=word_key)
        page_rect = fitz.Rect(selected[0][:4])
        # Extra safety: page body column right from non-detached words.
        clip_right = self._body_column_right(self._drop_detached_words(words))
        # Per-line cluster right edges keep OCR glyph boxes from spilling out.
        line_clip: dict[tuple[int, int], float] = {}
        for line, clusters in row_clusters.items():
            main = self._main_cluster(clusters)
            if not main:
                continue
            line_clip[line] = max(float(item[2]) for item in main)
        highlight_rects: list[tuple[float, float, float, float]] = []
        for line, group in self._group_words_by_line(selected).items():
            bound = line_clip.get(line)
            if clip_right is not None:
                bound = clip_right if bound is None else min(bound, clip_right)
            highlight_rects.extend(
                self._markup_highlight_rects_from_words(
                    group, zoom, bound, ocr_rects
                )
            )
        for x, y, w, h in highlight_rects:
            page_rect |= fitz.Rect(x / zoom, y / zoom, (x + w) / zoom, (y + h) / zoom)
        return page_rect, highlight_rects, self._selection_text_from_words(selected), selected

    @staticmethod
    def _group_words_by_line(words: list) -> dict[tuple[int, int], list]:
        groups: dict[tuple[int, int], list] = {}
        for word in words:
            groups.setdefault(PdfDocument._word_line_id(word), []).append(word)
        return groups

    def get_word_highlight_rects(
        self, index: int, rect: fitz.Rect, zoom: float
    ) -> list[tuple[float, float, float, float]]:
        if rect.is_empty or rect.is_infinite:
            return []
        page = self._doc[index]
        highlights: list[tuple[float, float, float, float]] = []
        for word in page.get_text("words", clip=rect):
            x0, y0, x1, y1 = word[:4]
            highlights.append((x0 * zoom, y0 * zoom, (x1 - x0) * zoom, (y1 - y0) * zoom))
        return highlights

    def add_text_highlight(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
        *,
        selected_words: list | tuple | None = None,
        markup_group_id: str | None = None,
        origin_page_index: int | None = None,
        record_undo: bool = True,
    ) -> bool:
        """Add PDF highlight annotation for the words intersecting *page_rect*."""
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False

        page = self._doc[page_index]
        words = self._words_for_markup_in_rect(page, page_rect, selected_words)
        if not words:
            return False

        quads = self._word_quads_from_words(
            words,
            self._page_body_right(page),
            self._ocr_annot_rects(page),
        )

        if record_undo:
            self._record_undo_checkpoint()
        self._delete_markup_type_in_rect(page, page_rect, fitz.PDF_ANNOT_UNDERLINE)
        annot = page.add_highlight_annot(quads)
        annot.set_colors(stroke=color_rgb)
        annot.set_opacity(0.45)
        if markup_group_id is not None and origin_page_index is not None:
            annot.set_info(
                title=PdfDocument._markup_group_title(markup_group_id, origin_page_index)
            )
        annot.update()
        if record_undo:
            self._touch()
        return True

    def recolor_text_highlights_in_rect(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
    ) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        if not any(
            annot.type[0] == fitz.PDF_ANNOT_HIGHLIGHT
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
            for annot in PdfDocument._iter_page_annots(page)
        ):
            return False
        if not self._restoring_history:
            self._undo_stack.append(self._snapshot_bytes())
            if len(self._undo_stack) > _MAX_UNDO_LEVELS:
                self._undo_stack.pop(0)
            self._redo_stack.clear()
        page = self._doc[page_index]
        self._delete_markup_type_in_rect(page, page_rect, fitz.PDF_ANNOT_UNDERLINE)
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_HIGHLIGHT:
                continue
            if not self._highlight_annot_page_rect(annot).intersects(page_rect):
                continue
            annot.set_colors(stroke=color_rgb)
            annot.set_opacity(0.45)
            annot.update()
        self._touch()
        return True

    def set_text_highlight_color(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
        *,
        selected_words: list | tuple | None = None,
    ) -> bool:
        """Recolor intersecting highlights, or add a new highlight when none exist."""
        if self.has_text_highlight_in_rect(page_index, page_rect):
            return self.recolor_text_highlights_in_rect(page_index, page_rect, color_rgb)
        return self.add_text_highlight(
            page_index,
            page_rect,
            color_rgb,
            selected_words=selected_words,
        )

    def get_page_text_highlight_overlays(
        self,
        page_index: int,
        zoom: float,
    ) -> list[tuple[fitz.Rect, tuple[float, float, float]]]:
        """Return highlight annotation bounds and RGB (0..1) for overlay drawing."""
        if not (0 <= page_index < len(self._doc)):
            return []
        page = self._doc[page_index]
        overlays: list[tuple[fitz.Rect, tuple[float, float, float]]] = []
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_HIGHLIGHT:
                continue
            colors = annot.colors or {}
            stroke = colors.get("stroke") or colors.get("fill") or (1.0, 1.0, 0.0)
            rgb = tuple(float(value) for value in stroke[:3])
            vertices = annot.vertices
            if not vertices:
                rect = annot.rect
                if not rect.is_empty:
                    overlays.append(
                        (
                            fitz.Rect(
                                rect.x0 * zoom,
                                rect.y0 * zoom,
                                rect.x1 * zoom,
                                rect.y1 * zoom,
                            ),
                            rgb,
                        )
                    )
                continue
            for index in range(0, len(vertices), 4):
                quad_points = vertices[index : index + 4]
                if len(quad_points) < 4:
                    continue
                xs = [point[0] for point in quad_points]
                ys = [point[1] for point in quad_points]
                page_rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
                overlays.append(
                    (
                        fitz.Rect(
                            page_rect.x0 * zoom,
                            page_rect.y0 * zoom,
                            page_rect.x1 * zoom,
                            page_rect.y1 * zoom,
                        ),
                        rgb,
                    )
                )
        return overlays

    @staticmethod
    def _iter_page_annots(page):
        """Yield each page annotation once; some PDFs expose the same xref twice."""
        seen_xrefs: set[int] = set()
        for annot in page.annots() or []:
            try:
                xref = annot.xref
            except (RuntimeError, ValueError):
                continue
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            yield annot

    @staticmethod
    def _highlight_annot_page_rect(annot) -> fitz.Rect:
        vertices = annot.vertices
        if vertices:
            xs = [point[0] for point in vertices]
            ys = [point[1] for point in vertices]
            return fitz.Rect(min(xs), min(ys), max(xs), max(ys))
        return annot.rect

    @staticmethod
    def _highlight_annot_contains_point(annot, point: fitz.Point) -> bool:
        if annot.type[0] != fitz.PDF_ANNOT_HIGHLIGHT:
            return False
        vertices = annot.vertices
        if vertices:
            for index in range(0, len(vertices), 4):
                quad_points = vertices[index : index + 4]
                if len(quad_points) < 4:
                    continue
                xs = [point_tuple[0] for point_tuple in quad_points]
                ys = [point_tuple[1] for point_tuple in quad_points]
                quad_rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
                if quad_rect.contains(point):
                    return True
            return False
        return annot.rect.contains(point)

    @staticmethod
    def _highlight_annot_quad_rects(annot) -> list[fitz.Rect]:
        vertices = annot.vertices
        if not vertices:
            if annot.rect.is_empty:
                return []
            return [annot.rect]
        quad_rects: list[fitz.Rect] = []
        for index in range(0, len(vertices), 4):
            quad_points = vertices[index : index + 4]
            if len(quad_points) < 4:
                continue
            xs = [point[0] for point in quad_points]
            ys = [point[1] for point in quad_points]
            quad_rects.append(fitz.Rect(min(xs), min(ys), max(xs), max(ys)))
        return quad_rects

    @staticmethod
    def _markup_group_title(group_id: str, origin_page_index: int) -> str:
        return f"{_MARKUP_GROUP_TITLE_PREFIX}{group_id};o={origin_page_index}"

    @staticmethod
    def _parse_markup_group_title(title: str) -> tuple[str | None, int | None]:
        if not title.startswith(_MARKUP_GROUP_TITLE_PREFIX):
            return None, None
        group_id: str | None = None
        origin_page: int | None = None
        for token in title.split(";"):
            if token.startswith(_MARKUP_GROUP_TITLE_PREFIX):
                group_id = token[len(_MARKUP_GROUP_TITLE_PREFIX) :]
            elif token.startswith("o="):
                try:
                    origin_page = int(token[2:])
                except ValueError:
                    origin_page = None
        return group_id, origin_page

    def apply_text_markup_to_pages(
        self,
        page_targets: list[tuple[int, fitz.Rect, tuple[tuple, ...] | None]],
        *,
        kind: str,
        color_rgb: tuple[float, float, float],
        origin_page_index: int,
    ) -> bool:
        """Apply highlight/underline to multiple pages as one grouped markup."""
        if not page_targets:
            return False
        group_id = uuid.uuid4().hex[:12]
        self._record_undo_checkpoint()
        applied = False
        for page_index, page_rect, selected_words in page_targets:
            if kind == "underline":
                ok = self.add_text_underline(
                    page_index,
                    page_rect,
                    color_rgb,
                    selected_words=selected_words,
                    markup_group_id=group_id,
                    origin_page_index=origin_page_index,
                    record_undo=False,
                )
            else:
                ok = self.add_text_highlight(
                    page_index,
                    page_rect,
                    color_rgb,
                    selected_words=selected_words,
                    markup_group_id=group_id,
                    origin_page_index=origin_page_index,
                    record_undo=False,
                )
            applied = applied or ok
        if applied:
            self._touch()
        return applied

    @staticmethod
    def _markup_text_from_annot(page, annot, selection_units: list | None = None) -> str:
        page_rect = PdfDocument._highlight_annot_page_rect(annot)
        quad_rects = PdfDocument._highlight_annot_quad_rects(annot)
        if selection_units is None:
            selection_units = PdfDocument._text_selection_units(page, PdfDocument._ocr_annot_rects(page))
        words = PdfDocument._words_from_highlight_quads(selection_units, quad_rects)
        if not words:
            words = PdfDocument._words_in_reading_order(page, page_rect)
            centered = [
                word
                for word in words
                if PdfDocument._word_center_in_rect(word, page_rect)
            ]
            if centered:
                words = centered
        if words:
            text = PdfDocument._selection_text_from_words(words).strip()
            if text:
                return text
        if quad_rects:
            text_parts: list[str] = []
            for quad_rect in quad_rects:
                part = page.get_text("text", clip=quad_rect).strip()
                if part:
                    text_parts.append(part)
            if text_parts:
                return PdfDocument._plain_text_to_markup_text("\n".join(text_parts))
        text = page.get_text("text", clip=page_rect).strip()
        if text:
            return PdfDocument._plain_text_to_markup_text(text)
        return PdfDocument._plain_text_to_markup_text((annot.get_text() or "").strip())

    @staticmethod
    def _markup_rgb_from_annot(annot, *, default: tuple[float, float, float]) -> tuple[float, float, float]:
        colors = annot.colors or {}
        stroke = colors.get("stroke") or colors.get("fill") or default
        return tuple(float(value) for value in stroke[:3])

    def get_text_markup_entries(self) -> list[TextMarkupEntry]:
        """Return highlight/underline annotations sorted by page and position."""
        grouped: dict[
            tuple[str, str],
            list[tuple[int, int, str, tuple[float, float, float], float, float, fitz.Rect]],
        ] = {}
        singles: list[TextMarkupEntry] = []

        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            selection_units = None
            for annot in PdfDocument._iter_page_annots(page):
                annot_type = annot.type[0]
                if annot_type == fitz.PDF_ANNOT_HIGHLIGHT:
                    kind = "highlight"
                    default_rgb = (1.0, 1.0, 0.0)
                elif annot_type == fitz.PDF_ANNOT_UNDERLINE:
                    kind = "underline"
                    default_rgb = (1.0, 0.0, 0.0)
                else:
                    continue
                if selection_units is None:
                    selection_units = self._text_selection_units(page, self._ocr_annot_rects(page))
                text = self._markup_text_from_annot(page, annot, selection_units).strip()
                if not text:
                    continue
                page_rect = self._highlight_annot_page_rect(annot)
                rgb = self._markup_rgb_from_annot(annot, default=default_rgb)
                title = (annot.info or {}).get("title") or ""
                group_id, origin_page = self._parse_markup_group_title(title)
                if group_id is not None and origin_page is not None:
                    grouped.setdefault((group_id, kind), []).append(
                        (
                            origin_page,
                            page_index,
                            text,
                            rgb,
                            page_rect.y0,
                            page_rect.x0,
                            page_rect,
                        )
                    )
                else:
                    singles.append(
                        TextMarkupEntry(
                            page_index=page_index,
                            text=text,
                            kind=kind,
                            rgb=rgb,
                            sort_y=page_rect.y0,
                            sort_x=page_rect.x0,
                            page_rect=page_rect,
                        )
                    )

        entries: list[TextMarkupEntry] = list(singles)
        for (_group_id, kind), items in grouped.items():
            items.sort(key=lambda item: (item[1], item[4], item[5]))
            origin_page = items[0][0]
            first_page = items[0][1]
            merged_text = PdfDocument._join_continued_text_parts(
                [item[2] for item in items]
            )
            rgb = items[0][3]
            # Keep the first segment rect so the sidebar can scroll the body to it.
            first_rect = items[0][6]
            entries.append(
                TextMarkupEntry(
                    # List + scroll target: first visible segment (not only origin metadata).
                    page_index=first_page if first_page >= 0 else origin_page,
                    text=merged_text,
                    kind=kind,
                    rgb=rgb,
                    sort_y=items[0][4],
                    sort_x=items[0][5],
                    page_rect=first_rect,
                    group_id=_group_id,
                )
            )
        entries.sort(key=lambda entry: (entry.page_index, entry.sort_y, entry.sort_x))
        return entries

    def _markup_metadata_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> tuple[str, fitz.Rect, str | None] | None:
        if not (0 <= page_index < len(self._doc)):
            return None
        page = self._doc[page_index]
        hit = fitz.Rect(point.x - 2, point.y - 2, point.x + 2, point.y + 2)
        for preferred_type in (fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE):
            for annot in PdfDocument._iter_page_annots(page):
                try:
                    annot_type = annot.type[0]
                except (RuntimeError, ValueError):
                    continue
                if annot_type != preferred_type:
                    continue
                page_rect = self._highlight_annot_page_rect(annot)
                if not page_rect.intersects(hit):
                    continue
                kind = "underline" if annot_type == fitz.PDF_ANNOT_UNDERLINE else "highlight"
                title = (annot.info or {}).get("title") or ""
                group_id, _ = self._parse_markup_group_title(title)
                return kind, page_rect, group_id
        return None

    @staticmethod
    def _text_markup_entries_match(
        left: TextMarkupEntry,
        right: TextMarkupEntry,
    ) -> bool:
        if left.kind != right.kind:
            return False
        if left.group_id or right.group_id:
            return left.group_id == right.group_id
        if left.page_index != right.page_index:
            return False
        if left.page_rect is None or right.page_rect is None:
            return False
        return left.page_rect.intersects(right.page_rect)

    def find_text_markup_entry_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> TextMarkupEntry | None:
        """Return the sidebar list entry for the markup annotation at *point*."""
        metadata = self._markup_metadata_at_point(page_index, point)
        if metadata is None:
            return None
        kind, page_rect, group_id = metadata
        for entry in self.get_text_markup_entries():
            if entry.kind != kind:
                continue
            if group_id is not None and entry.group_id == group_id:
                return entry
            if (
                group_id is None
                and entry.group_id is None
                and entry.page_index == page_index
                and entry.page_rect is not None
                and entry.page_rect.intersects(page_rect)
            ):
                return entry
        return None

    def get_text_markup_selection_for_rect(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        kind: str,
    ) -> tuple[fitz.Rect, list[fitz.Rect], str] | None:
        if page_rect.is_empty or page_rect.is_infinite:
            return None
        if not (0 <= page_index < len(self._doc)):
            return None
        annot_type = (
            fitz.PDF_ANNOT_UNDERLINE if kind == "underline" else fitz.PDF_ANNOT_HIGHLIGHT
        )
        page = self._doc[page_index]
        best: tuple[fitz.Rect, list[fitz.Rect], str] | None = None
        best_area = -1.0
        for annot in PdfDocument._iter_page_annots(page):
            try:
                if annot.type[0] != annot_type:
                    continue
            except (RuntimeError, ValueError):
                continue
            rect = self._highlight_annot_page_rect(annot)
            if not rect.intersects(page_rect):
                continue
            area = rect.get_area()
            if area <= best_area:
                continue
            quad_rects = self._highlight_annot_quad_rects(annot)
            if not quad_rects:
                continue
            text = self._markup_text_from_annot(page, annot)
            best = (rect, quad_rects, text)
            best_area = area
        return best

    def collect_text_markup_group_segments(
        self,
        group_id: str,
        kind: str,
    ) -> list[PageSelectionSegment]:
        annot_type = (
            fitz.PDF_ANNOT_UNDERLINE if kind == "underline" else fitz.PDF_ANNOT_HIGHLIGHT
        )
        segments: list[PageSelectionSegment] = []
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            for annot in PdfDocument._iter_page_annots(page):
                try:
                    if annot.type[0] != annot_type:
                        continue
                except (RuntimeError, ValueError):
                    continue
                title = (annot.info or {}).get("title") or ""
                parsed_group_id, _ = self._parse_markup_group_title(title)
                if parsed_group_id != group_id:
                    continue
                page_rect = self._highlight_annot_page_rect(annot)
                text = self._markup_text_from_annot(page, annot)
                segments.append(
                    PageSelectionSegment(page_index, page_rect, text)
                )
        segments.sort(key=lambda segment: segment.page_index)
        return segments

    @staticmethod
    def _delete_page_annots_by_xrefs(page, xrefs: set[int]) -> int:
        """Delete annotations by xref, re-resolving each annot from the page."""
        remaining = set(xrefs)
        deleted = 0
        while remaining:
            deleted_one = False
            for annot in PdfDocument._iter_page_annots(page):
                if annot.xref not in remaining:
                    continue
                page.delete_annot(annot)
                remaining.discard(annot.xref)
                deleted += 1
                deleted_one = True
                break
            if not deleted_one:
                break
        return deleted

    @staticmethod
    def _delete_markup_type_in_rect(page, page_rect: fitz.Rect, annot_type: int) -> bool:
        """Delete annots of *annot_type* intersecting *page_rect* (no undo checkpoint)."""
        xrefs = {
            annot.xref
            for annot in PdfDocument._iter_page_annots(page)
            if annot.type[0] == annot_type
            and PdfDocument._highlight_annot_page_rect(annot).intersects(page_rect)
        }
        if not xrefs:
            return False
        PdfDocument._delete_page_annots_by_xrefs(page, xrefs)
        return True

    def remove_text_markup_entry(self, entry: TextMarkupEntry) -> bool:
        """Remove the highlight or underline represented by a panel list entry."""
        if entry.group_id:
            return self._remove_text_markup_group(entry.group_id, entry.kind)
        if entry.page_rect is None or entry.page_rect.is_empty:
            return False
        if entry.kind == "underline":
            return self.remove_text_underlines_in_rect(entry.page_index, entry.page_rect)
        return self.remove_text_highlights_in_rect(entry.page_index, entry.page_rect)

    def _remove_text_markup_group(self, group_id: str, kind: str) -> bool:
        if kind == "underline":
            annot_type = fitz.PDF_ANNOT_UNDERLINE
        else:
            annot_type = fitz.PDF_ANNOT_HIGHLIGHT
        to_delete: dict[int, set[int]] = {}
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            for annot in PdfDocument._iter_page_annots(page):
                try:
                    if annot.type[0] != annot_type:
                        continue
                except (RuntimeError, ValueError):
                    continue
                title = (annot.info or {}).get("title") or ""
                parsed_group_id, _ = self._parse_markup_group_title(title)
                if parsed_group_id != group_id:
                    continue
                to_delete.setdefault(page_index, set()).add(annot.xref)
        if not to_delete:
            return False
        self._record_undo_checkpoint()
        for page_index, xrefs in to_delete.items():
            page = self._doc[page_index]
            self._delete_page_annots_by_xrefs(page, xrefs)
        self._touch()
        return True

    def _find_highlight_selection_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> tuple[fitz.Rect, list[fitz.Rect], str] | None:
        """Return page rect, per-quad rects, and text for the highlight at *point*."""
        if not (0 <= page_index < len(self._doc)):
            return None
        page = self._doc[page_index]
        hit = fitz.Rect(point.x - 2, point.y - 2, point.x + 2, point.y + 2)
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_HIGHLIGHT:
                continue
            page_rect = self._highlight_annot_page_rect(annot)
            if not page_rect.intersects(hit):
                continue
            quad_rects = self._highlight_annot_quad_rects(annot)
            if not quad_rects:
                continue
            selected_text = self._markup_text_from_annot(page, annot)
            return page_rect, quad_rects, selected_text
        return None

    def get_text_highlight_selection_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> tuple[fitz.Rect, list[fitz.Rect], str] | None:
        return self._find_highlight_selection_at_point(page_index, point)

    def find_text_highlight_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> fitz.Rect | None:
        selection = self._find_highlight_selection_at_point(page_index, point)
        if selection is None:
            return None
        return selection[0]

    def has_text_highlight_in_rect(self, page_index: int, page_rect: fitz.Rect) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_HIGHLIGHT:
                continue
            if self._highlight_annot_page_rect(annot).intersects(page_rect):
                return True
        return False

    def remove_text_highlights_in_rect(self, page_index: int, page_rect: fitz.Rect) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        if not any(
            annot.type[0] == fitz.PDF_ANNOT_HIGHLIGHT
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
            for annot in PdfDocument._iter_page_annots(page)
        ):
            return False
        if not self._restoring_history:
            self._record_undo_checkpoint()
        page = self._doc[page_index]
        xrefs = {
            annot.xref
            for annot in PdfDocument._iter_page_annots(page)
            if annot.type[0] == fitz.PDF_ANNOT_HIGHLIGHT
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
        }
        self._delete_page_annots_by_xrefs(page, xrefs)
        self._touch()
        return True

    def _word_quads_in_rect(
        self,
        page,
        page_rect: fitz.Rect,
        selected_words: list | tuple | None = None,
    ) -> list[fitz.Quad]:
        words = self._words_for_markup_in_rect(page, page_rect, selected_words)
        return self._word_quads_from_words(
            words,
            self._page_body_right(page),
            self._ocr_annot_rects(page),
        )

    def add_text_underline(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
        *,
        selected_words: list | tuple | None = None,
        markup_group_id: str | None = None,
        origin_page_index: int | None = None,
        record_undo: bool = True,
    ) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        quads = self._word_quads_in_rect(page, page_rect, selected_words)
        if not quads:
            return False
        if record_undo:
            self._record_undo_checkpoint()
        self._delete_markup_type_in_rect(page, page_rect, fitz.PDF_ANNOT_HIGHLIGHT)
        annot = page.add_underline_annot(quads)
        annot.set_colors(stroke=color_rgb)
        if markup_group_id is not None and origin_page_index is not None:
            annot.set_info(
                title=PdfDocument._markup_group_title(markup_group_id, origin_page_index)
            )
        annot.update()
        if record_undo:
            self._touch()
        return True

    def recolor_text_underlines_in_rect(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
    ) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        if not any(
            annot.type[0] == fitz.PDF_ANNOT_UNDERLINE
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
            for annot in PdfDocument._iter_page_annots(page)
        ):
            return False
        if not self._restoring_history:
            self._undo_stack.append(self._snapshot_bytes())
            if len(self._undo_stack) > _MAX_UNDO_LEVELS:
                self._undo_stack.pop(0)
            self._redo_stack.clear()
        page = self._doc[page_index]
        self._delete_markup_type_in_rect(page, page_rect, fitz.PDF_ANNOT_HIGHLIGHT)
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_UNDERLINE:
                continue
            if not self._highlight_annot_page_rect(annot).intersects(page_rect):
                continue
            annot.set_colors(stroke=color_rgb)
            annot.update()
        self._touch()
        return True

    def set_text_underline_color(
        self,
        page_index: int,
        page_rect: fitz.Rect,
        color_rgb: tuple[float, float, float],
        *,
        selected_words: list | tuple | None = None,
    ) -> bool:
        if self.has_text_underline_in_rect(page_index, page_rect):
            return self.recolor_text_underlines_in_rect(page_index, page_rect, color_rgb)
        return self.add_text_underline(
            page_index,
            page_rect,
            color_rgb,
            selected_words=selected_words,
        )

    def get_page_text_underline_overlays(
        self,
        page_index: int,
        zoom: float,
    ) -> list[tuple[tuple[float, float, float, float], tuple[float, float, float]]]:
        if not (0 <= page_index < len(self._doc)):
            return []
        page = self._doc[page_index]
        overlays: list[
            tuple[tuple[float, float, float, float], tuple[float, float, float]]
        ] = []
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_UNDERLINE:
                continue
            colors = annot.colors or {}
            stroke = colors.get("stroke") or colors.get("fill") or (1.0, 0.0, 0.0)
            rgb = tuple(float(value) for value in stroke[:3])
            for quad_rect in self._highlight_annot_quad_rects(annot):
                y_bottom = quad_rect.y1 * zoom
                overlays.append(
                    (
                        (
                            quad_rect.x0 * zoom,
                            y_bottom,
                            quad_rect.x1 * zoom,
                            y_bottom,
                        ),
                        rgb,
                    )
                )
        return overlays

    def _find_underline_selection_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> tuple[fitz.Rect, list[fitz.Rect], str] | None:
        if not (0 <= page_index < len(self._doc)):
            return None
        page = self._doc[page_index]
        hit = fitz.Rect(point.x - 2, point.y - 2, point.x + 2, point.y + 2)
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_UNDERLINE:
                continue
            page_rect = self._highlight_annot_page_rect(annot)
            if not page_rect.intersects(hit):
                continue
            quad_rects = self._highlight_annot_quad_rects(annot)
            if not quad_rects:
                continue
            selected_text = self._markup_text_from_annot(page, annot)
            return page_rect, quad_rects, selected_text
        return None

    def get_text_underline_selection_at_point(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> tuple[fitz.Rect, list[fitz.Rect], str] | None:
        return self._find_underline_selection_at_point(page_index, point)

    def has_text_underline_in_rect(self, page_index: int, page_rect: fitz.Rect) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        for annot in PdfDocument._iter_page_annots(page):
            if annot.type[0] != fitz.PDF_ANNOT_UNDERLINE:
                continue
            if self._highlight_annot_page_rect(annot).intersects(page_rect):
                return True
        return False

    def remove_text_underlines_in_rect(self, page_index: int, page_rect: fitz.Rect) -> bool:
        if page_rect.is_empty or page_rect.is_infinite:
            return False
        if not (0 <= page_index < len(self._doc)):
            return False
        page = self._doc[page_index]
        if not any(
            annot.type[0] == fitz.PDF_ANNOT_UNDERLINE
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
            for annot in PdfDocument._iter_page_annots(page)
        ):
            return False
        if not self._restoring_history:
            self._record_undo_checkpoint()
        page = self._doc[page_index]
        xrefs = {
            annot.xref
            for annot in PdfDocument._iter_page_annots(page)
            if annot.type[0] == fitz.PDF_ANNOT_UNDERLINE
            and self._highlight_annot_page_rect(annot).intersects(page_rect)
        }
        self._delete_page_annots_by_xrefs(page, xrefs)
        self._touch()
        return True

    @staticmethod
    def _search_hit_display_rect(page, hit: fitz.Quad | fitz.Rect) -> fitz.Rect:
        """Map search geometry into page.rect (on-screen) space.

        PPT→PDF pages often keep content in unrotated mediabox space while
        ``/Rotate`` makes ``page.rect`` landscape. Hits then need
        ``page.rotation_matrix`` to match the rendered page.
        """
        rotation = int(page.rotation or 0) % 360
        if isinstance(hit, fitz.Quad):
            mapped = hit * page.rotation_matrix if rotation else hit
            rect = mapped.rect
        else:
            rect = fitz.Rect(hit)
            if rotation:
                rect = rect * page.rotation_matrix
        return PdfDocument._normalize_rect(rect)

    @staticmethod
    def _search_needle_rects_from_chars(page, needle: str) -> list[fitz.Rect] | None:
        """Locate *needle* by walking visible char bboxes.

        Returns ``None`` when the page has no char boxes (caller should fall
        back to ``search_for``). Prefer this over ``Page.search_for``: some
        Korean CID fonts report wrong hit geometry (e.g. 샘플.pdf 「일반」 on
        page 6 lands on the next table row), while char bboxes match glyphs.
        """
        rects: list[fitz.Rect] = []
        saw_chars = False
        pattern = re.compile(re.escape(needle), re.IGNORECASE)
        raw = page.get_text("rawdict")
        for block in raw.get("blocks") or []:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                chars: list = []
                for span in line.get("spans") or []:
                    span_chars = span.get("chars") or []
                    if span_chars:
                        saw_chars = True
                        chars.extend(span_chars)
                if not chars:
                    continue
                buf = "".join((c.get("c") or "") for c in chars)
                for match in pattern.finditer(buf):
                    matched = chars[match.start() : match.end()]
                    if not matched:
                        continue
                    rect = fitz.Rect(matched[0]["bbox"])
                    for char in matched[1:]:
                        rect |= fitz.Rect(char["bbox"])
                    if not rect.is_empty and not rect.is_infinite:
                        rects.append(rect)
        if not saw_chars:
            return None
        return rects

    def search_text(self, query: str) -> list[SearchHit]:
        needle = query.strip()
        if not needle:
            return []
        hits: list[SearchHit] = []
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            found = self._search_needle_rects_from_chars(page, needle)
            if found is None:
                # Image-only / no char boxes: last resort (may mis-place on bad fonts).
                found = [
                    fitz.Rect(quad.rect)
                    for quad in page.search_for(needle, quads=True)
                ]
            for rect in found:
                hits.append(
                    SearchHit(
                        page_index,
                        self._search_hit_display_rect(page, rect),
                    )
                )
        return hits

    @staticmethod
    def _insert_pdf_pages(
        target: fitz.Document,
        source: fitz.Document,
        *,
        from_page: int,
        to_page: int,
        start_at: int,
    ) -> None:
        """Copy PDF pages without rasterizing so text/image page types are preserved."""
        target.insert_pdf(
            source,
            from_page=from_page,
            to_page=to_page,
            start_at=start_at,
            links=True,
            annots=True,
        )

    def get_page_size_cm(self, index: int) -> tuple[float, float]:
        rect = self.get_page_rect(index)
        width_cm = rect.width * 2.54 / 72
        height_cm = rect.height * 2.54 / 72
        return round(width_cm, 2), round(height_cm, 2)

    @staticmethod
    def _render_failed_after_mupdf() -> bool:
        warnings = fitz.TOOLS.mupdf_warnings(reset=True).lower()
        return any(token in warnings for token in ("corrupt", "format error", "cannot read"))

    # Match Qt highlight overlay (pdf_editor.highlight_colors.HIGHLIGHT_OVERLAY_ALPHA).
    _MARKUP_HIGHLIGHT_ALPHA = 115.0 / 255.0
    # Skip Invisible | Hidden | NoView — same as Tiny's metadata annots.
    _ANNOT_SKIP_FLAGS = 1 | 2 | 32
    # Drawn with Tiny geometry (underline under the line); never MuPDF AP.
    _MARKUP_ANNOT_TYPES = {fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE}

    @staticmethod
    def _blend_rgba_onto_rgb_pixmap(base: fitz.Pixmap, overlay: fitz.Pixmap) -> None:
        """Alpha-composite *overlay* (RGBA, positioned via x/y) onto RGB *base*."""
        if base.n < 3 or overlay.n < 4:
            return
        ox, oy = int(overlay.x), int(overlay.y)
        ow, oh = overlay.width, overlay.height
        bw, bh = base.width, base.height
        # 겹치는 영역만 numpy 로 한 번에 합성한다 (큰 이미지 주석도 파이썬 픽셀 반복 없이 빠르게).
        x0, y0 = max(0, ox), max(0, oy)
        x1, y1 = min(bw, ox + ow), min(bh, oy + oh)
        if x1 <= x0 or y1 <= y0:
            return
        over = np.frombuffer(overlay.samples, dtype=np.uint8)
        over = over.reshape(oh, overlay.stride)[:, : ow * overlay.n].reshape(oh, ow, overlay.n)
        over = over[y0 - oy : y1 - oy, x0 - ox : x1 - ox]
        base_arr = np.frombuffer(base.samples_mv, dtype=np.uint8)
        base_arr = base_arr.reshape(bh, base.stride)[:, : bw * base.n].reshape(bh, bw, base.n)
        region = base_arr[y0:y1, x0:x1, :3]
        # MuPDF 의 알파 픽스맵은 색이 알파에 이미 곱해져 있다(premultiplied).
        # 그래서 over + base*(1-alpha) 로 합성한다. 곱을 한 번 더 하면 반투명
        # 픽셀(형광펜·획 가장자리)이 의도보다 훨씬 연하게 나온다.
        inv = 255 - over[:, :, 3:4].astype(np.uint16)
        blended = over[:, :, :3].astype(np.uint16) + (region.astype(np.uint16) * inv) // 255
        region[...] = np.minimum(blended, 255).astype(np.uint8)

    @staticmethod
    def _fill_rect_blend(
        base: fitz.Pixmap,
        rect: fitz.Rect,
        rgb: tuple[float, float, float],
        alpha: float,
    ) -> None:
        if base.n < 3 or alpha <= 0:
            return
        x0 = max(0, int(rect.x0))
        y0 = max(0, int(rect.y0))
        x1 = min(base.width, int(rect.x1 + 0.999))
        y1 = min(base.height, int(rect.y1 + 0.999))
        if x1 <= x0 or y1 <= y0:
            return
        a = max(0.0, min(1.0, float(alpha)))
        inv = 1.0 - a
        cr = max(0, min(255, int(rgb[0] * 255)))
        cg = max(0, min(255, int(rgb[1] * 255)))
        cb = max(0, min(255, int(rgb[2] * 255)))
        n = base.n
        stride = base.stride
        buf = base.samples_mv
        for y in range(y0, y1):
            row = y * stride
            for x in range(x0, x1):
                i = row + x * n
                buf[i] = int(cr * a + buf[i] * inv)
                buf[i + 1] = int(cg * a + buf[i + 1] * inv)
                buf[i + 2] = int(cb * a + buf[i + 2] * inv)

    @staticmethod
    def _stroke_horizontal_line(
        base: fitz.Pixmap,
        x0: float,
        x1: float,
        y: float,
        rgb: tuple[float, float, float],
        *,
        thickness: int,
    ) -> None:
        if base.n < 3 or thickness <= 0:
            return
        yi = int(round(y))
        half = max(0, thickness // 2)
        rect = fitz.Rect(x0, yi - half, x1, yi - half + thickness)
        PdfDocument._fill_rect_blend(base, rect, rgb, alpha=1.0)

    def _composite_page_annotations(
        self,
        page,
        pix: fitz.Pixmap,
        zoom: float,
    ) -> None:
        """Draw annotations onto *pix* without MuPDF underline AP quirks.

        Highlight/Underline use Tiny's geometry (underline under the glyph box).
        Ink and other visible annots are composited from their appearance pixmaps.
        """
        matrix = fitz.Matrix(zoom, zoom)
        for annot in PdfDocument._iter_page_annots(page):
            try:
                annot_type = annot.type[0] if annot.type else -1
                flags = int(annot.flags or 0)
            except (RuntimeError, ValueError, TypeError):
                continue
            if flags & self._ANNOT_SKIP_FLAGS:
                continue
            if annot_type in self._MARKUP_ANNOT_TYPES:
                colors = annot.colors or {}
                stroke = colors.get("stroke") or colors.get("fill")
                if annot_type == fitz.PDF_ANNOT_HIGHLIGHT:
                    rgb = tuple(float(v) for v in (stroke or (1.0, 1.0, 0.0))[:3])
                    for quad in self._highlight_annot_quad_rects(annot):
                        self._fill_rect_blend(
                            pix,
                            fitz.Rect(
                                quad.x0 * zoom,
                                quad.y0 * zoom,
                                quad.x1 * zoom,
                                quad.y1 * zoom,
                            ),
                            rgb,
                            self._MARKUP_HIGHLIGHT_ALPHA,
                        )
                else:
                    rgb = tuple(float(v) for v in (stroke or (1.0, 0.0, 0.0))[:3])
                    thickness = max(1, int(round(2 * zoom)))
                    for quad in self._highlight_annot_quad_rects(annot):
                        y_bottom = quad.y1 * zoom
                        self._stroke_horizontal_line(
                            pix,
                            quad.x0 * zoom,
                            quad.x1 * zoom,
                            y_bottom,
                            rgb,
                            thickness=thickness,
                        )
                continue
            # annot.get_pixmap 은 ICC 변환을 거쳐 색이 흐려진다 (예: 파랑 0,102,255 -> 66,105,178).
            # 주석 하나를 그리는 동안만 ICC 를 끄면 PDF 에 적힌 색 그대로 나온다.
            icc_toggled = False
            try:
                try:
                    fitz.TOOLS.set_icc(False)
                    icc_toggled = True
                except Exception:
                    icc_toggled = False
                appearance = annot.get_pixmap(matrix=matrix, alpha=True)
            except Exception:
                continue
            finally:
                if icc_toggled:
                    try:
                        fitz.TOOLS.set_icc(True)
                    except Exception:
                        pass
            if appearance is None or appearance.width < 1 or appearance.height < 1:
                continue
            try:
                self._blend_rgba_onto_rgb_pixmap(pix, appearance)
            finally:
                appearance = None

    def render_page_pixmap(
        self,
        index: int,
        zoom: float = 1.0,
        *,
        annots: bool = True,
        ignore_pause: bool = False,
    ) -> fitz.Pixmap:
        """Rasterize a page for preview/print.

        Annotations default on so Ink signatures, stamps, and form widgets stay
        visible. Callers that need a clean page (OCR) pass annots=False.
        Highlight/underline use Tiny geometry (not MuPDF's AP), so underlines
        stay under the text.
        """
        if self.rendering_paused and not ignore_pause:
            raise RuntimeError("rendering paused")
        page = self._doc[index]
        matrix = fitz.Matrix(zoom, zoom)
        try:
            fitz.TOOLS.mupdf_warnings(reset=True)
            # Never ask MuPDF to paint Highlight/Underline AP (underline often
            # lands above glyphs). Composite annots ourselves when requested.
            pix = page.get_pixmap(matrix=matrix, alpha=False, annots=False)
            if pix is not None and pix.width > 1 and pix.height > 1:
                if annots:
                    self._composite_page_annotations(page, pix, zoom)
                fitz.TOOLS.mupdf_warnings(reset=True)
                return pix
            if self._render_failed_after_mupdf():
                return self._blank_page_pixmap(page.rect.width, page.rect.height, zoom)
            return pix
        except Exception:
            fitz.TOOLS.mupdf_warnings(reset=True)
            return self._blank_page_pixmap(page.rect.width, page.rect.height, zoom)

    def export_document_as_images(
        self,
        output_dir: str | Path,
        *,
        dpi: int = 150,
        image_format: str = "png",
        jpeg_quality: int = 92,
        page_from: int = 1,
        page_to: int | None = None,
        include_annotations: bool = True,
        progress: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Path:
        """Render pages into *output_dir* as zero-padded image files.

        Filenames use the document page-count width (e.g. 01.png … 12.png).
        Returns the output directory path.
        """
        if self.page_count <= 0:
            raise ValueError("저장할 페이지가 없습니다.")
        start = max(1, page_from)
        end = self.page_count if page_to is None else min(self.page_count, page_to)
        if start > end:
            raise ValueError("페이지 범위가 올바르지 않습니다.")

        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        zoom = max(0.1, float(dpi) / 72.0)
        width = max(1, len(str(self.page_count)))
        ext = "jpg" if image_format.lower() in ("jpg", "jpeg") else "png"
        total = end - start + 1

        for offset, page_number in enumerate(range(start, end + 1), start=1):
            if should_cancel is not None and should_cancel():
                break
            if progress is not None:
                progress(offset, total)
            pix = self.render_page_pixmap(
                page_number - 1,
                zoom,
                annots=include_annotations,
            )
            filename = f"{page_number:0{width}d}.{ext}"
            target = out / filename
            try:
                if ext == "jpg":
                    pix.save(str(target), jpg_quality=max(1, min(100, jpeg_quality)))
                else:
                    pix.save(str(target))
            finally:
                pix = None
        return out

    def render_thumbnail_pixmap(self, index: int, max_width: int = 120) -> fitz.Pixmap:
        if self.rendering_paused:
            raise RuntimeError("rendering paused")
        page = self._doc[index]
        scale = max_width / page.rect.width
        matrix = fitz.Matrix(scale, scale)
        try:
            fitz.TOOLS.mupdf_warnings(reset=True)
            pix = page.get_pixmap(matrix=matrix, alpha=False, annots=False)
            if self._render_failed_after_mupdf():
                return self._blank_page_pixmap(page.rect.width, page.rect.height, scale)
            if pix is not None and pix.width > 1 and pix.height > 1:
                self._composite_page_annotations(page, pix, scale)
            return pix
        except Exception:
            fitz.TOOLS.mupdf_warnings(reset=True)
            return self._blank_page_pixmap(page.rect.width, page.rect.height, scale)

    def delete_pages(self, indices: list[int], *, record_undo: bool = True) -> None:
        if not indices:
            return
        if record_undo:
            self._record_undo_checkpoint()
        for index in sorted(set(indices), reverse=True):
            if 0 <= index < len(self._doc):
                self._doc.delete_page(index)
        self._touch()

    def move_pages_to_index(self, indices: list[int], target_index: int) -> int | None:
        """Move *indices* (document order) to insert before *target_index*.

        Returns the new start index, or None if nothing changed.
        """
        indices = sorted({index for index in indices if 0 <= index < len(self._doc)})
        page_count = len(self._doc)
        if not indices or len(indices) >= page_count:
            return None

        target_index = max(0, min(target_index, page_count))
        insert_at = target_index
        for index in indices:
            if index < target_index:
                insert_at -= 1
        insert_at = max(0, min(insert_at, page_count - len(indices)))

        if (
            insert_at == indices[0]
            and indices == list(range(indices[0], indices[0] + len(indices)))
        ):
            return None

        self._record_undo_checkpoint()
        temp = fitz.open()
        try:
            for index in indices:
                self._insert_pdf_pages(
                    temp,
                    self._doc,
                    from_page=index,
                    to_page=index,
                    start_at=temp.page_count,
                )
            for index in reversed(indices):
                self._doc.delete_page(index)
            self._insert_pdf_pages(
                self._doc,
                temp,
                from_page=0,
                to_page=temp.page_count - 1,
                start_at=insert_at,
            )
        finally:
            temp.close()

        self._touch()
        return insert_at

    def rotate_pages(self, indices: list[int], degrees: int) -> None:
        if not indices:
            return
        self._record_undo_checkpoint()
        for index in indices:
            if 0 <= index < len(self._doc):
                page = self._doc[index]
                page.set_rotation((page.rotation + degrees) % 360)
        self._touch()

    def insert_files_at(
        self,
        index: int,
        file_paths: list[str],
        *,
        record_undo: bool = True,
        resolve_pdf_password: Callable[[str, bool], str | None] | None = None,
        progress: Callable[[int, int, str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> int:
        """Insert PDF pages or images at *index*. Returns number of pages added.

        progress(done, total, name): called before each file (done = files finished so far).
        should_cancel(): checked between files; True stops with what was added so far.
        """
        index = max(0, min(index, len(self._doc)))
        if not file_paths:
            return 0
        was_empty = len(self._doc) == 0
        added = 0
        files_total = sum(
            1
            for file_path in file_paths
            if Path(file_path).suffix.lower() in PDF_EXTENSIONS
            or Path(file_path).suffix.lower() in IMAGE_EXTENSIONS
            or Path(file_path).suffix.lower() in HWP_EXTENSIONS
            or Path(file_path).suffix.lower() in TEXT_EXTENSIONS
        )
        files_done = 0
        for file_path in file_paths:
            ext = Path(file_path).suffix.lower()
            if (
                ext not in PDF_EXTENSIONS
                and ext not in IMAGE_EXTENSIONS
                and ext not in HWP_EXTENSIONS
                and ext not in TEXT_EXTENSIONS
            ):
                continue
            if should_cancel is not None and should_cancel():
                break
            if progress is not None:
                progress(files_done, files_total, Path(file_path).name)
            if record_undo and added == 0:
                self._record_undo_checkpoint()
            if ext in PDF_EXTENSIONS:
                added += self._insert_pdf_at(
                    index + added,
                    file_path,
                    resolve_pdf_password=resolve_pdf_password,
                )
            elif ext in IMAGE_EXTENSIONS:
                self._insert_image_at(index + added, file_path)
                added += 1
            elif ext in HWP_EXTENSIONS:
                tmp_pdf: Path | None = None
                try:
                    tmp_pdf = convert_hwp_to_temp_pdf(file_path)
                    added += self._insert_pdf_at(
                        index + added,
                        str(tmp_pdf),
                        resolve_pdf_password=resolve_pdf_password,
                    )
                finally:
                    if tmp_pdf is not None:
                        try:
                            tmp_pdf.unlink(missing_ok=True)
                        except OSError:
                            pass
            elif ext in TEXT_EXTENSIONS:
                tmp_pdf = None
                try:
                    tmp_pdf = convert_text_file_to_temp_pdf(file_path)
                    added += self._insert_pdf_at(
                        index + added,
                        str(tmp_pdf),
                        resolve_pdf_password=resolve_pdf_password,
                    )
                finally:
                    if tmp_pdf is not None:
                        try:
                            tmp_pdf.unlink(missing_ok=True)
                        except OSError:
                            pass
            files_done += 1
        if progress is not None and files_done:
            progress(files_done, files_total, "")
        if added:
            self._touch()
            if was_empty and self._source_path is None:
                pdf_paths = [
                    str(Path(path).resolve())
                    for path in file_paths
                    if Path(path).suffix.lower() in PDF_EXTENSIONS
                ]
                if len(pdf_paths) == 1:
                    self._source_path = pdf_paths[0]
        return added

    def stamp_image(
        self,
        page_index: int,
        image_bytes: bytes,
        rect: fitz.Rect,
        *,
        record_undo: bool = True,
    ) -> None:
        """Overlay a signature image and keep a hidden marker for later edits."""
        dest = self._signature_dest_rect(page_index, rect)
        if dest is None:
            raise ValueError("서명 위치가 페이지 밖입니다.")
        if not image_bytes:
            raise ValueError("넣을 이미지가 없습니다.")
        if record_undo:
            self._record_undo_checkpoint()
        image_id = signature_image_id(image_bytes)
        self._ensure_signature_embfile(image_id, image_bytes)
        page = self._doc[page_index]
        if self._has_signature_annot_near(page, dest):
            self._wipe_signature_cluster(page, dest)
        image_xref = self._insert_signature_image(
            page, dest, image_bytes, image_id
        )
        image_width, image_height = 0, 0
        try:
            pix = fitz.Pixmap(image_bytes)
            image_width = max(1, int(pix.width))
            image_height = max(1, int(pix.height))
        except (RuntimeError, ValueError):
            pass
        self._add_signature_marker(
            page,
            dest,
            image_id,
            image_width=image_width,
            image_height=image_height,
            image_xref=image_xref,
            png_bytes=image_bytes,
        )
        self._touch()

    def place_image(
        self,
        page_index: int,
        image_bytes: bytes,
        rect: fitz.Rect,
    ) -> None:
        """이미지 넣기: 쪽 위(화면 좌표 rect)에 이미지를 그대로 얹는다. 서명 표식은 남기지 않는다."""
        if self._signature_dest_rect(page_index, rect) is None:
            raise ValueError("이미지 위치가 페이지 밖입니다.")
        if not image_bytes:
            raise ValueError("넣을 이미지가 없습니다.")
        # 화면에서 본 상자(rect) 그대로 넣는다. 쪽 경계로 잘라 낸 크기에 맞추면 그림이 찌그러지므로,
        # 쪽 밖으로 걸친 부분은 그대로 두고 쪽 영역만 보이게 한다(WYSIWYG).
        dest = self._normalize_rect(fitz.Rect(rect))
        self._record_undo_checkpoint()
        page = self._doc[page_index]
        self._page_insert_image_stream(page, dest, image_bytes)
        self._touch()

    # ------------------------------------------------------------------ 이미지 넣기 (스탬프 주석)
    #
    # 이미지는 표준 PDF 스탬프 주석(/Subtype /Stamp)으로 넣는다. 제목(/T)이 IMAGE_ANNOT_TITLE 인 것만
    # 이 앱이 다시 편집한다. 원본 이미지와 보이는 모양(파라미터)은 주석 사전의 전용 키에 보관한다.
    # 주석은 쪽 회전과 무관한 '회전 전 쪽 좌표' 에 있고, 화면 좌표(view)와는 page.rotation_matrix 로 오간다.

    _IMAGE_FLAG_PRINT = 4
    _IMAGE_FLAG_HIDDEN = 2

    @staticmethod
    def _view_to_annot_rect(page, view_rect) -> fitz.Rect:
        rect = fitz.Rect(view_rect) * page.derotation_matrix
        rect.normalize()
        return rect

    @staticmethod
    def _annot_to_view_rect(page, annot_rect) -> fitz.Rect:
        rect = fitz.Rect(annot_rect) * page.rotation_matrix
        rect.normalize()
        return rect

    @staticmethod
    def _is_image_annot(annot) -> bool:
        try:
            if annot.type[0] != fitz.PDF_ANNOT_STAMP:
                return False
            return is_image_annot_title((annot.info or {}).get("title"))
        except (RuntimeError, ValueError, TypeError, AttributeError):
            return False

    def _image_params_of(self, xref: int) -> dict | None:
        kind, value = self._doc.xref_get_key(xref, KEY_PARAMS)
        if kind == "null":
            return None
        return load_params(value)

    def _image_orig_xref_of(self, xref: int) -> int | None:
        kind, value = self._doc.xref_get_key(xref, KEY_ORIG)
        if kind != "xref":
            return None
        try:
            return int(str(value).split()[0])
        except (ValueError, IndexError):
            return None

    def _image_source_of(self, xref: int) -> bytes:
        orig = self._image_orig_xref_of(xref)
        if orig is None:
            raise ValueError("원본 이미지를 찾지 못했습니다.")
        data = self._doc.xref_stream(orig)
        if not data:
            raise ValueError("원본 이미지를 찾지 못했습니다.")
        return bytes(data)

    def _store_image_source(self, data: bytes) -> int:
        xref = self._doc.get_new_xref()
        self._doc.update_object(xref, "<< /Type /TinyImageSource >>")
        self._doc.update_stream(xref, data, new=True, compress=False)
        return xref

    def _load_image_annot(self, page_index: int, xref: int):
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("쪽 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        try:
            annot = page.load_annot(int(xref))
        except Exception:  # noqa: BLE001
            annot = None
        if annot is None or not self._is_image_annot(annot):
            raise ValueError("이미지를 찾지 못했습니다.")
        return page, annot

    def _image_item(self, page_index: int, page, annot) -> dict | None:
        params = self._image_params_of(annot.xref)
        if params is None:
            return None
        view = self._annot_to_view_rect(page, annot.rect)
        return {
            "id": int(annot.xref),
            "pageIndex": int(page_index),
            "rect": [float(view.x0), float(view.y0), float(view.x1), float(view.y1)],
            "params": params,
            "aspect": natural_aspect(params),
            "lifted": int(annot.xref) in self._lifted_images,
        }

    def image_stamp_items(self, page_index: int | None = None) -> list[dict]:
        """이 앱이 넣은 이미지 목록. page_index 가 None 이면 모든 쪽."""
        indices = range(len(self._doc)) if page_index is None else [page_index]
        items: list[dict] = []
        for index in indices:
            if not (0 <= index < len(self._doc)):
                continue
            page = self._doc[index]
            for annot in PdfDocument._iter_page_annots(page):
                if not self._is_image_annot(annot):
                    continue
                item = self._image_item(index, page, annot)
                if item is not None:
                    items.append(item)
        return items

    def image_stamp_source(self, page_index: int, xref: int) -> tuple[bytes, dict]:
        """복사·미리보기용: (원본 이미지 바이트, 파라미터)."""
        _page, annot = self._load_image_annot(page_index, xref)
        params = self._image_params_of(annot.xref)
        if params is None:
            raise ValueError("이미지 정보를 읽지 못했습니다.")
        return self._image_source_of(annot.xref), params

    def _build_image_annot(
        self,
        page,
        view_rect,
        source: bytes,
        params: dict,
        *,
        orig_xref: int | None = None,
        share_ap_xref: int | None = None,
    ) -> int:
        """스탬프 주석 하나를 만든다. share_ap_xref 가 있으면 그 모양(AP)을 같이 쓴다(여러 쪽에 넣을 때 용량 절약)."""
        rect = self._view_to_annot_rect(page, view_rect)
        if rect.is_empty or rect.width < 1 or rect.height < 1:
            raise ValueError("이미지 위치가 올바르지 않습니다.")
        if share_ap_xref is not None:
            annot = page.add_stamp_annot(rect, stamp=0)
            self._doc.xref_set_key(annot.xref, "AP", f"<</N {int(share_ap_xref)} 0 R>>")
        else:
            image, _mime = final_image(source, params, int(page.rotation or 0))
            annot = page.add_stamp_annot(rect, stamp=image)
        # 스탬프는 그림 비율을 지키려고 rect 를 줄여 만들므로, 화면에서 본 상자 그대로 맞춘다(WYSIWYG).
        annot.set_rect(rect)
        annot.set_info(title=IMAGE_ANNOT_TITLE, content="이미지")
        xref = int(annot.xref)
        self._doc.xref_set_key(xref, "F", str(self._IMAGE_FLAG_PRINT))
        if orig_xref is None:
            orig_xref = self._store_image_source(source)
        self._doc.xref_set_key(xref, KEY_ORIG, f"{int(orig_xref)} 0 R")
        self._doc.xref_set_key(xref, KEY_PARAMS, "<" + dump_params(params).encode("ascii").hex() + ">")
        return xref

    def add_image_stamp(
        self,
        page_index: int,
        source: bytes,
        view_rect,
        params: dict | None = None,
        *,
        record_undo: bool = True,
    ) -> int:
        """이미지 넣기 확정. source 는 normalize_source 를 거친 원본. 반환: 주석 id(xref)."""
        if self._signature_dest_rect(page_index, fitz.Rect(view_rect)) is None:
            raise ValueError("이미지 위치가 페이지 밖입니다.")
        if not source:
            raise ValueError("넣을 이미지가 없습니다.")
        with Image.open(io.BytesIO(source)) as probe:
            size = probe.size
        full = normalize_params(params, size)
        full["ow"], full["oh"] = int(size[0]), int(size[1])
        self._unlift_all_image_stamps()
        if record_undo:
            self._record_undo_checkpoint()
        page = self._doc[page_index]
        xref = self._build_image_annot(page, fitz.Rect(view_rect), source, full)
        self._touch()
        return xref

    def update_image_stamps(self, updates: list[dict], *, record_undo: bool = True) -> list[dict]:
        """여러 이미지를 한 번에 고친다(되돌리기 한 단계).

        updates 항목: {pageIndex, id, rect?(화면 좌표), params?}. 모양이 바뀌면 주석을 새로 만들어
        id 가 바뀔 수 있으므로 [{id, newId}] 를 돌려준다.
        """
        self._unlift_all_image_stamps()
        planned = []
        for update in updates:
            page_index = int(update["pageIndex"])
            page, annot = self._load_image_annot(page_index, int(update["id"]))
            old_params = self._image_params_of(annot.xref)
            if old_params is None:
                raise ValueError("이미지 정보를 읽지 못했습니다.")
            new_params = normalize_params(update["params"], (old_params["ow"], old_params["oh"])) if update.get("params") else old_params
            new_params["ow"], new_params["oh"] = old_params["ow"], old_params["oh"]
            old_view = self._annot_to_view_rect(page, annot.rect)
            new_view = fitz.Rect(update["rect"]) if update.get("rect") else old_view
            if self._signature_dest_rect(page_index, new_view) is None:
                raise ValueError("이미지 위치가 페이지 밖입니다.")
            moved = any(abs(a - b) > 1e-3 for a, b in zip(tuple(new_view), tuple(old_view)))
            look_changed = self._look_key(new_params) != self._look_key(old_params)
            params_changed = dump_params(new_params) != dump_params(old_params)
            if moved or look_changed or params_changed:
                planned.append((page_index, page, annot, new_params, new_view, look_changed, params_changed))
        results: list[dict] = []
        if not planned:
            return results
        if record_undo:
            self._record_undo_checkpoint()
        for page_index, page, annot, new_params, new_view, look_changed, params_changed in planned:
            old_xref = int(annot.xref)
            if look_changed:
                source = self._image_source_of(old_xref)
                orig = self._image_orig_xref_of(old_xref)
                new_xref = self._build_image_annot(page, new_view, source, new_params, orig_xref=orig)
                page.delete_annot(annot)
                results.append({"id": old_xref, "newId": new_xref})
                continue
            annot.set_rect(self._view_to_annot_rect(page, new_view))
            if params_changed:
                self._doc.xref_set_key(old_xref, KEY_PARAMS, "<" + dump_params(new_params).encode("ascii").hex() + ">")
            results.append({"id": old_xref, "newId": old_xref})
        self._touch()
        return results

    @staticmethod
    def _look_key(params: dict) -> str:
        """모양(AP)에 영향을 주는 값만 비교한다. 잠금 같은 것은 다시 만들 필요가 없다."""
        subset = {key: value for key, value in params.items() if key != "lock"}
        return dump_params(subset)

    def delete_image_stamps(self, targets: list[dict], *, record_undo: bool = True) -> int:
        """targets: [{pageIndex, id}]. 반환: 지운 개수."""
        self._unlift_all_image_stamps()
        found = [self._load_image_annot(int(t["pageIndex"]), int(t["id"])) for t in targets]
        if not found:
            return 0
        if record_undo:
            self._record_undo_checkpoint()
        for page, annot in found:
            page.delete_annot(annot)
        self._touch()
        return len(found)

    def lift_image_stamps(self, targets: list[dict], lifted: bool) -> None:
        """편집하는 동안 쪽 그림에서 잠시 빼거나(True) 되돌린다(False). 되돌리기 기록은 만들지 않는다."""
        for target in targets:
            page_index = int(target["pageIndex"])
            _page, annot = self._load_image_annot(page_index, int(target["id"]))
            xref = int(annot.xref)
            flags = self._IMAGE_FLAG_PRINT | (self._IMAGE_FLAG_HIDDEN if lifted else 0)
            self._doc.xref_set_key(xref, "F", str(flags))
            if lifted:
                self._lifted_images.add(xref)
            else:
                self._lifted_images.discard(xref)
        self._revision += 1

    def _unlift_all_image_stamps(self) -> None:
        """숨겨 둔 이미지를 모두 다시 보이게 한다. 저장·되돌리기 기록 전에 불러서 숨김 상태가 파일에 남지 않게 한다."""
        if not self._lifted_images:
            return
        for xref in list(self._lifted_images):
            try:
                # 문서가 바뀌어 xref 가 다른 객체를 가리킬 수 있으니, 우리 이미지 주석일 때만 만진다.
                if self._doc.xref_get_key(xref, KEY_PARAMS)[0] != "null":
                    self._doc.xref_set_key(xref, "F", str(self._IMAGE_FLAG_PRINT))
            except Exception:  # noqa: BLE001
                pass
        self._lifted_images.clear()

    def apply_image_to_pages(self, page_index: int, xref: int, pages: list[int]) -> list[int]:
        """이미지를 다른 쪽에도 같은 (쪽 대비) 위치·크기로 넣는다. 반환: 넣은 쪽 번호."""
        self._unlift_all_image_stamps()
        src_page, src_annot = self._load_image_annot(page_index, xref)
        params = self._image_params_of(src_annot.xref)
        if params is None:
            raise ValueError("이미지 정보를 읽지 못했습니다.")
        source = self._image_source_of(src_annot.xref)
        orig = self._image_orig_xref_of(src_annot.xref)
        kind, ap_value = self._doc.xref_get_key(src_annot.xref, "AP/N")
        src_ap = int(str(ap_value).split()[0]) if kind == "xref" else None
        src_view = self._annot_to_view_rect(src_page, src_annot.rect)
        src_box = src_page.rect
        ratios = (
            (src_view.x0 - src_box.x0) / src_box.width,
            (src_view.y0 - src_box.y0) / src_box.height,
            (src_view.x1 - src_box.x0) / src_box.width,
            (src_view.y1 - src_box.y0) / src_box.height,
        )
        targets = [index for index in sorted(set(pages)) if 0 <= index < len(self._doc) and index != page_index]
        if not targets:
            return []
        self._record_undo_checkpoint()
        done: list[int] = []
        for index in targets:
            page = self._doc[index]
            box = page.rect
            view = fitz.Rect(
                box.x0 + ratios[0] * box.width,
                box.y0 + ratios[1] * box.height,
                box.x0 + ratios[2] * box.width,
                box.y0 + ratios[3] * box.height,
            )
            same_rotation = int(page.rotation or 0) == int(src_page.rotation or 0)
            self._build_image_annot(
                page,
                view,
                source,
                params,
                orig_xref=orig,
                share_ap_xref=src_ap if same_rotation and src_ap else None,
            )
            done.append(index)
        self._touch()
        return done

    def flatten_image_stamp(self, page_index: int, xref: int, *, below: bool) -> None:
        """이미지를 쪽 내용으로 굳힌다(더는 이미지로 고칠 수 없음). below 이면 본문 글 아래에 깐다."""
        self._unlift_all_image_stamps()
        page, annot = self._load_image_annot(page_index, xref)
        params = self._image_params_of(annot.xref)
        if params is None:
            raise ValueError("이미지 정보를 읽지 못했습니다.")
        source = self._image_source_of(annot.xref)
        view = self._annot_to_view_rect(page, annot.rect)
        image, _mime = final_image(source, params, 0)
        self._record_undo_checkpoint()
        self._page_insert_image_stream(page, view, image, overlay=not below)
        page.delete_annot(annot)
        self._touch()

    # ------------------------------------------------------------------ 도형 그리기 (표준 주석, shape_annot.py)

    @staticmethod
    def _is_shape_annot(annot) -> bool:
        try:
            return is_shape_annot_title((annot.info or {}).get("title"))
        except (RuntimeError, ValueError, TypeError, AttributeError):
            return False

    def _shape_params_of(self, xref: int) -> dict | None:
        kind, value = self._doc.xref_get_key(xref, SHAPE_KEY_PARAMS)
        if kind == "null":
            return None
        return load_shape_params(value)

    def _shape_item(self, page_index: int, page, annot) -> dict | None:
        params = self._shape_params_of(annot.xref)
        if params is None:
            return None
        geom = read_shape_geom(page, annot, params)
        return {
            "id": int(annot.xref),
            "pageIndex": int(page_index),
            "kind": params["kind"],
            "params": params,
            **geom,
        }

    def shape_items(self, page_index: int | None = None) -> list[dict]:
        """이 앱이 그린 도형 목록. page_index 가 None 이면 모든 쪽 (그린 순서대로)."""
        indices = range(len(self._doc)) if page_index is None else [page_index]
        items: list[dict] = []
        for index in indices:
            if not (0 <= index < len(self._doc)):
                continue
            page = self._doc[index]
            for annot in PdfDocument._iter_page_annots(page):
                if not self._is_shape_annot(annot):
                    continue
                item = self._shape_item(index, page, annot)
                if item is not None:
                    items.append(item)
        return items

    def _load_shape_annot(self, page_index: int, xref: int):
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("쪽 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        try:
            annot = page.load_annot(int(xref))
        except Exception:  # noqa: BLE001
            annot = None
        if annot is None or not self._is_shape_annot(annot):
            raise ValueError("도형을 찾지 못했습니다.")
        return page, annot

    def add_shape(self, page_index: int, kind: str, geom: dict, params: dict | None = None) -> int:
        """도형 하나를 그린다. geom: {points} 또는 {rect}(화면 좌표 pt). 반환: 주석 id(xref)."""
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("쪽 번호가 올바르지 않습니다.")
        full = normalize_shape_params(params, kind)
        clean = clean_shape_geom(kind, geom)
        self._record_undo_checkpoint()
        xref = build_shape_annot(self._doc[page_index], kind, clean, full)
        self._touch()
        return xref

    def update_shape(self, page_index: int, xref: int, geom: dict | None = None, params: dict | None = None) -> dict:
        """도형을 고친다(위치·모양·글). 바뀐 것이 없으면 아무것도 하지 않는다. 반환: {id, newId, changed}."""
        page, annot = self._load_shape_annot(page_index, int(xref))
        old_params = self._shape_params_of(annot.xref)
        if old_params is None:
            raise ValueError("도형 정보를 읽지 못했습니다.")
        kind = old_params["kind"]
        old_geom = read_shape_geom(page, annot, old_params)
        merged = dict(old_params)
        merged.update(params or {})
        new_params = normalize_shape_params(merged, kind)
        new_geom = clean_shape_geom(kind, geom) if geom else old_geom
        if dump_shape_params(new_params) == dump_shape_params(old_params) and _same_geom(new_geom, old_geom):
            return {"id": int(xref), "newId": int(xref), "changed": False}
        self._record_undo_checkpoint()
        old_id = int(annot.xref)
        new_id = build_shape_annot(page, kind, new_geom, new_params)
        page.delete_annot(annot)
        self._touch()
        return {"id": old_id, "newId": int(new_id), "changed": True}

    def delete_shape(self, page_index: int, xref: int) -> None:
        page, annot = self._load_shape_annot(page_index, int(xref))
        self._record_undo_checkpoint()
        page.delete_annot(annot)
        self._touch()

    def find_signature_stamp_at(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> SignatureStampHit | None:
        if not (0 <= page_index < len(self._doc)):
            return None
        page = self._doc[page_index]
        hits: list[SignatureStampHit] = []
        for annot in PdfDocument._iter_page_annots(page):
            if not is_signature_annot(annot):
                continue
            rect = fitz.Rect(annot.rect)
            if rect.is_empty or point not in rect:
                continue
            hit = self._signature_hit_from_annot(page_index, annot)
            if hit is not None:
                hits.append(hit)
        if hits:
            return hits[-1]
        # Only recover stamps we embedded (tpe-sig-*); never treat arbitrary page
        # images as signatures.
        return self._orphan_signature_hit_at(page_index, point)

    def _orphan_signature_hit_at(
        self,
        page_index: int,
        point: fitz.Point,
    ) -> SignatureStampHit | None:
        page = self._doc[page_index]
        for xref, bbox in self._stamp_image_bboxes(page):
            if point not in bbox:
                continue
            owned = self._owned_signature_image(xref)
            if owned is None:
                continue
            image_id, png_bytes = owned
            width, height = 1, 1
            if png_bytes:
                try:
                    pix = fitz.Pixmap(png_bytes)
                    width = max(1, pix.width)
                    height = max(1, pix.height)
                except (RuntimeError, ValueError):
                    pass
            return SignatureStampHit(
                page_index=page_index,
                annot_xref=0,
                image_id=image_id,
                rect=bbox,
                width=width,
                height=height,
                png_bytes=png_bytes,
                image_xref=xref,
            )
        return None

    def _owned_signature_image(self, xref: int) -> tuple[str, bytes] | None:
        """Return (image_id, png_bytes) only if *xref* is one of our stamps."""
        if xref <= 0:
            return None
        # Prefer marker metadata that already points at this xref.
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            for annot in PdfDocument._iter_page_annots(page):
                if not is_signature_annot(annot):
                    continue
                parsed = parse_signature_annot(
                    (annot.info or {}).get("content") or ""
                )
                if parsed is None:
                    continue
                image_id, _w, _h, image_xref = parsed
                if image_xref != xref:
                    continue
                png_bytes = self._signature_png_bytes(image_id, image_xref)
                if png_bytes:
                    return image_id, png_bytes
        try:
            extracted = self._doc.extract_image(xref)
        except (RuntimeError, ValueError):
            return None
        data = extracted.get("image") if extracted else None
        if not data:
            return None
        data_id = signature_image_id(data)
        for name in list(self._doc.embfile_names() or []):
            if not str(name).startswith(SIGNATURE_EMBFILE_PREFIX):
                continue
            try:
                payload = self._doc.embfile_get(name)
            except (RuntimeError, ValueError):
                continue
            if not payload:
                continue
            if payload == data or signature_image_id(payload) == data_id:
                # Filename is tpe-sig-{id}.png
                stem = str(name)
                if stem.startswith(SIGNATURE_EMBFILE_PREFIX):
                    stem = stem[len(SIGNATURE_EMBFILE_PREFIX) :]
                if stem.lower().endswith(".png"):
                    stem = stem[:-4]
                return stem or data_id, payload
        return None

    def remove_signature_visual(
        self,
        hit: SignatureStampHit,
        *,
        record_undo: bool = True,
    ) -> None:
        if not (0 <= hit.page_index < len(self._doc)):
            return
        if record_undo:
            self._record_undo_checkpoint()
        page = self._doc[hit.page_index]
        self._wipe_signature_cluster(page, hit.rect, extra_xref=hit.image_xref)
        self._touch()

    def delete_signature_stamp(
        self,
        hit: SignatureStampHit,
        *,
        record_undo: bool = True,
    ) -> None:
        if not (0 <= hit.page_index < len(self._doc)):
            return
        if record_undo:
            self._record_undo_checkpoint()
        page = self._doc[hit.page_index]
        self._wipe_signature_cluster(page, hit.rect, extra_xref=hit.image_xref)
        self._touch()

    def replace_signature_stamp(
        self,
        hit: SignatureStampHit,
        rect: fitz.Rect,
        image_bytes: bytes,
        *,
        record_undo: bool = False,
    ) -> None:
        dest = self._signature_dest_rect(hit.page_index, rect)
        if dest is None or not image_bytes:
            raise ValueError("서명 위치가 페이지 밖입니다.")
        if record_undo:
            self._record_undo_checkpoint()
        page = self._doc[hit.page_index]
        image_id = hit.image_id or signature_image_id(image_bytes)
        self._ensure_signature_embfile(image_id, image_bytes)
        # Always wipe + re-draw. Skipping on "same rect" left a blank page when
        # the prior visual was already gone (edit session / failed refresh).
        self._wipe_signature_cluster(
            page,
            hit.rect,
            extra_xref=hit.image_xref,
        )
        # Also clear near the new dest in case the stamp moved.
        if not self._rects_match(dest, hit.rect, tol=2.0):
            self._wipe_signature_cluster(page, dest)
        image_xref = self._insert_signature_image(
            page,
            dest,
            image_bytes,
            image_id,
            prefer_xref=None,
        )
        self._add_signature_marker(
            page,
            dest,
            image_id,
            hit.width,
            hit.height,
            image_xref,
            png_bytes=image_bytes,
        )
        self._touch()

    def _signature_dest_rect(self, page_index: int, rect: fitz.Rect) -> fitz.Rect | None:
        if not (0 <= page_index < len(self._doc)):
            return None
        dest = fitz.Rect(rect) & self._doc[page_index].rect
        if dest.is_empty or dest.width < 1 or dest.height < 1:
            return None
        return dest

    def _ensure_signature_embfile(self, image_id: str, image_bytes: bytes) -> None:
        name = signature_embfile_name(image_id)
        names = list(self._doc.embfile_names() or [])
        if name not in names:
            self._doc.embfile_add(name, image_bytes, filename=name)

    def _signature_xref_still_valid(self, xref: int) -> bool:
        if xref <= 0:
            return False
        try:
            extracted = self._doc.extract_image(xref)
        except (RuntimeError, ValueError):
            return False
        return bool(extracted and extracted.get("image"))

    def _find_reusable_signature_xref(self, image_id: str) -> int | None:
        """Reuse an existing image XObject for the same signature bytes."""
        if not image_id:
            return None
        for page_index in range(len(self._doc)):
            page = self._doc[page_index]
            for annot in PdfDocument._iter_page_annots(page):
                if not is_signature_annot(annot):
                    continue
                parsed = parse_signature_annot(
                    (annot.info or {}).get("content") or ""
                )
                if parsed is None:
                    continue
                annot_id, _w, _h, image_xref = parsed
                if annot_id != image_id or not image_xref:
                    continue
                if self._signature_xref_still_valid(image_xref):
                    return image_xref
        return None

    def _insert_signature_image(
        self,
        page,
        dest: fitz.Rect,
        image_bytes: bytes,
        image_id: str,
        *,
        prefer_xref: int | None = None,
    ) -> int:
        """Draw the stamp from PNG bytes into *dest* (page.rect space)."""
        _ = (prefer_xref, image_id)  # API kept for callers; stream path is authoritative.
        xref = self._page_insert_image_stream(page, dest, image_bytes)
        if not self._signature_draw_present(page, dest):
            xref = self._page_insert_image_stream(page, dest, image_bytes)
        return xref

    @staticmethod
    def _normalize_rect(rect: fitz.Rect) -> fitz.Rect:
        return fitz.Rect(
            min(rect.x0, rect.x1),
            min(rect.y0, rect.y1),
            max(rect.x0, rect.x1),
            max(rect.y0, rect.y1),
        )

    def _page_insert_image_stream(
        self, page, dest: fitz.Rect, image_bytes: bytes, *, overlay: bool = True
    ) -> int:
        """insert_image in page.rect space, including rotated pages.

        On rotated pages MuPDF's insert_image treats the rect like mediabox
        space, so a bottom-right overlay lands off-screen (looks like the stamp
        vanished on Enter). Insert with rotation cleared using derotated coords,
        and pass rotate=page.rotation so the pixels match the on-screen preview
        after the page /Rotate flag is applied again.
        """
        dest = self._normalize_rect(fitz.Rect(dest))
        rotation = int(page.rotation or 0) % 360
        if rotation == 0:
            return int(
                page.insert_image(
                    dest,
                    stream=image_bytes,
                    keep_proportion=False,
                    overlay=overlay,
                )
            )
        mediabox_dest = self._normalize_rect(fitz.Rect(dest) * page.derotation_matrix)
        page.set_rotation(0)
        try:
            return int(
                page.insert_image(
                    mediabox_dest,
                    stream=image_bytes,
                    keep_proportion=False,
                    rotate=rotation,
                    overlay=overlay,
                )
            )
        finally:
            page.set_rotation(rotation)

    def _signature_draw_present(self, page, dest: fitz.Rect) -> bool:
        """True if a non-background image draw overlaps *dest*."""
        seed = fitz.Rect(dest)
        if seed.is_empty:
            return False
        seed += (-2, -2, 2, 2)
        for _xref, bbox in self._stamp_image_bboxes(page):
            if self._bbox_is_stamp_copy(bbox, seed):
                return True
        return False

    def _signature_png_bytes(self, image_id: str, image_xref: int | None) -> bytes:
        name = signature_embfile_name(image_id)
        names = list(self._doc.embfile_names() or [])
        if name in names:
            payload = self._doc.embfile_get(name)
            if payload:
                return payload
        if image_xref:
            try:
                extracted = self._doc.extract_image(image_xref)
            except (RuntimeError, ValueError):
                extracted = None
            if extracted and extracted.get("image"):
                return extracted["image"]
        return b""

    def _signature_hit_from_annot(self, page_index: int, annot) -> SignatureStampHit | None:
        parsed = parse_signature_annot((annot.info or {}).get("content") or "")
        if parsed is None:
            return None
        image_id, width, height, image_xref = parsed
        png_bytes = self._signature_png_bytes(image_id, image_xref)
        if not png_bytes:
            return None
        if width <= 1 or height <= 1:
            pix = fitz.Pixmap(png_bytes)
            width = max(1, pix.width)
            height = max(1, pix.height)
        return SignatureStampHit(
            page_index=page_index,
            annot_xref=annot.xref,
            image_id=image_id,
            rect=fitz.Rect(annot.rect),
            width=width,
            height=height,
            png_bytes=png_bytes,
            image_xref=image_xref,
        )

    def _has_signature_annot_near(self, page, rect: fitz.Rect) -> bool:
        seed = fitz.Rect(rect)
        if seed.is_empty:
            return False
        seed += (-12, -12, 12, 12)
        seed &= page.rect
        for annot in PdfDocument._iter_page_annots(page):
            if not is_signature_annot(annot):
                continue
            annot_rect = fitz.Rect(annot.rect)
            if not annot_rect.is_empty and not (annot_rect & seed).is_empty:
                return True
        return False

    def _is_page_background_bbox(self, page, bbox: fitz.Rect) -> bool:
        return (
            bbox.width >= page.rect.width * 0.45
            and bbox.height >= page.rect.height * 0.45
        )

    def _stamp_image_bboxes(self, page) -> list[tuple[int, fitz.Rect]]:
        found: list[tuple[int, fitz.Rect]] = []
        for item in page.get_images(full=True) or []:
            try:
                bbox = fitz.Rect(page.get_image_bbox(item))
            except (RuntimeError, ValueError):
                continue
            if bbox.is_empty or bbox.width < 4 or bbox.height < 4:
                continue
            if self._is_page_background_bbox(page, bbox):
                continue
            found.append((item[0], bbox))
        return found

    def _bbox_is_stamp_copy(self, bbox: fitz.Rect, seed: fitz.Rect) -> bool:
        inter = bbox & seed
        if inter.is_empty:
            return False
        smaller = min(bbox.width * bbox.height, seed.width * seed.height)
        if smaller <= 1:
            return False
        return (inter.width * inter.height) / smaller >= 0.3

    def _content_image_page_rect(
        self,
        page,
        a: float,
        b: float,
        c: float,
        d: float,
        e: float,
        f: float,
    ) -> fitz.Rect:
        drawn = fitz.Rect(0, 0, 1, 1) * fitz.Matrix(a, b, c, d, e, f)
        return drawn * page.transformation_matrix

    def _remove_overlapping_image_draws(
        self,
        page,
        seed: fitz.Rect,
        keep_rect: fitz.Rect | None = None,
        *,
        extra_xref: int | None = None,
    ) -> None:
        """Remove signature image draws. delete_image leaves a stretched 1x1 leftover.

        Prefer get_image_bbox (page.rect space). Parsing the content cm matrix
        alone is wrong for stamps inserted on /Rotate pages (rotated cm), which
        made wipe miss the draw — delete did nothing and move looked like a copy.
        """
        doc = page.parent
        if doc is None:
            return
        remove_xrefs: set[int] = set()
        if extra_xref and int(extra_xref) > 0:
            remove_xrefs.add(int(extra_xref))
        for xref, bbox in self._stamp_image_bboxes(page):
            if keep_rect is not None and self._bbox_is_stamp_copy(bbox, keep_rect):
                continue
            if self._bbox_is_stamp_copy(bbox, seed):
                remove_xrefs.add(int(xref))
        remove_names: set[bytes] = set()
        for item in page.get_images(full=True) or []:
            if int(item[0]) not in remove_xrefs:
                continue
            name = item[7]
            if not name:
                continue
            if isinstance(name, str):
                name = name.encode("latin-1", errors="replace")
            remove_names.add(name)
        for xref in list(page.get_contents() or []):
            try:
                data = doc.xref_stream(xref)
            except (RuntimeError, ValueError):
                continue
            matches = list(_IMAGE_DRAW_RE.finditer(data))
            if not matches:
                continue
            out = data
            changed = False
            for match in reversed(matches):
                name = match.group(7)
                remove = name in remove_names
                if not remove and not remove_names:
                    # Fallback for odd streams: matrix → page.rect (works when
                    # /Rotate is 0 and the cm is axis-aligned).
                    a, b, c, d, e, f = (float(group) for group in match.groups()[:6])
                    rect = self._content_image_page_rect(page, a, b, c, d, e, f)
                    if rect.is_empty or self._is_page_background_bbox(page, rect):
                        continue
                    if keep_rect is not None and self._bbox_is_stamp_copy(rect, keep_rect):
                        continue
                    if not self._bbox_is_stamp_copy(rect, seed):
                        continue
                    remove = True
                if not remove:
                    continue
                out = out[: match.start()] + out[match.end() :]
                changed = True
            if changed:
                try:
                    doc.update_stream(xref, out)
                except (RuntimeError, ValueError):
                    pass

    def _wipe_signature_cluster(
        self,
        page,
        rect: fitz.Rect,
        *,
        extra_xref: int | None = None,
        keep_rect: fitz.Rect | None = None,
    ) -> None:
        seed = fitz.Rect(rect)
        if seed.is_empty:
            return
        seed += (-12, -12, 12, 12)
        seed &= page.rect
        self._remove_overlapping_image_draws(
            page,
            seed,
            keep_rect=keep_rect,
            extra_xref=extra_xref,
        )
        pending_annots = []
        for annot in PdfDocument._iter_page_annots(page):
            if not is_signature_annot(annot):
                continue
            annot_rect = fitz.Rect(annot.rect)
            if annot_rect.is_empty or (annot_rect & seed).is_empty:
                continue
            if keep_rect is not None and self._rects_match(annot_rect, keep_rect, tol=8):
                continue
            pending_annots.append(annot)
        for annot in pending_annots:
            try:
                page.delete_annot(annot)
            except (RuntimeError, ValueError):
                pass

    def _signature_image_xref(self, page, hit: SignatureStampHit) -> int | None:
        images = list(page.get_images(full=True) or [])
        if hit.image_xref:
            for item in images:
                if item[0] == hit.image_xref and item[2] > 2 and item[3] > 2:
                    return hit.image_xref
        for item in images:
            if item[2] <= 2 and item[3] <= 2:
                continue
            try:
                bbox = page.get_image_bbox(item)
            except (RuntimeError, ValueError):
                continue
            if (
                abs(bbox.x0 - hit.rect.x0) < 2
                and abs(bbox.y0 - hit.rect.y0) < 2
                and abs(bbox.x1 - hit.rect.x1) < 2
                and abs(bbox.y1 - hit.rect.y1) < 2
            ):
                return item[0]
        return None

    @staticmethod
    def _annot_by_xref(page, xref: int):
        for annot in PdfDocument._iter_page_annots(page):
            if annot.xref == xref:
                return annot
        return None

    @staticmethod
    def _rects_match(left: fitz.Rect, right: fitz.Rect, *, tol: float = 2.0) -> bool:
        return (
            abs(left.x0 - right.x0) <= tol
            and abs(left.y0 - right.y0) <= tol
            and abs(left.x1 - right.x1) <= tol
            and abs(left.y1 - right.y1) <= tol
        )

    def _find_signature_annot(self, page, *, annot_xref: int | None, rect: fitz.Rect):
        found = None
        if annot_xref is not None:
            found = self._annot_by_xref(page, annot_xref)
            if found is not None and is_signature_annot(found):
                return found
        for annot in PdfDocument._iter_page_annots(page):
            if not is_signature_annot(annot):
                continue
            if self._rects_match(fitz.Rect(annot.rect), rect):
                return annot
        return None

    def _add_signature_marker(
        self,
        page,
        rect: fitz.Rect,
        image_id: str,
        image_width: int,
        image_height: int,
        image_xref: int | None,
        png_bytes: bytes | None = None,
    ) -> None:
        width = image_width
        height = image_height
        if (width <= 1 or height <= 1) and png_bytes:
            pix = fitz.Pixmap(png_bytes)
            width = max(1, pix.width)
            height = max(1, pix.height)
        annot = page.add_rect_annot(rect)
        annot.set_colors(stroke=None, fill=None)
        annot.set_border(width=0)
        annot.set_opacity(0)
        annot.set_info(
            title=SIGNATURE_ANNOT_TITLE,
            content=serialize_signature_annot(image_id, width, height, image_xref),
        )
        annot.set_flags(2 | 32)
        annot.update()

    # ------------------------------------------------------------------
    # 그리기: 자유 곡선(잉크 주석)
    # ------------------------------------------------------------------

    def _begin_ink_edit(self, continue_group: bool) -> None:
        """Open an undo step for a drawing burst, or join the one just made.

        실행 취소는 문서 전체 스냅샷이라 획마다 만들면 큰 문서에서 무겁다. 호출하는 쪽이
        `continue_group` 으로 "바로 앞 그리기와 한 묶음"이라고 알려 주면, 그 사이 다른 편집이
        없었을 때(리비전이 그대로일 때)만 새 단계를 만들지 않는다.
        """
        token = (len(self._undo_stack), self._revision)
        if continue_group and self._ink_group_token == token:
            return
        self._record_undo_checkpoint()

    def _finish_ink_edit(self) -> None:
        self._touch()
        self._ink_group_token = (len(self._undo_stack), self._revision)

    def add_ink_strokes(
        self,
        page_index: int,
        strokes,
        *,
        rgb,
        width: float,
        opacity: float = 1.0,
        continue_group: bool = False,
    ) -> int:
        """Add one ink annotation per stroke. Points are page-view coordinates (pt).

        Returns how many strokes were added.
        """
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        cleaned = clean_strokes(strokes, page.rect)
        if not cleaned:
            return 0
        color = clean_rgb(rgb)
        line_width = clamp_width(width)
        alpha = clamp_opacity(opacity)
        self._begin_ink_edit(continue_group)
        # PyMuPDF 는 점을 회전 전(원본) 좌표로 그대로 저장한다. 화면 좌표를 변환해서 넘긴다.
        to_pdf = page.derotation_matrix
        for stroke in cleaned:
            annot = page.add_ink_annot(
                [[tuple(fitz.Point(x, y) * to_pdf) for x, y in stroke]]
            )
            annot.set_border(width=line_width)
            annot.set_colors(stroke=color)
            if alpha < 1.0:
                annot.set_opacity(alpha)
            annot.set_info(title=INK_ANNOT_TITLE)
            annot.update()
        self._finish_ink_edit()
        return len(cleaned)

    def erase_ink_near(
        self,
        page_index: int,
        path,
        *,
        radius: float,
        continue_group: bool = False,
    ) -> int:
        """Delete this app's ink strokes touched by an eraser of *radius* moving along *path*.

        Only whole strokes are removed. Returns how many were removed (0 = nothing changed,
        no undo step is made).
        """
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        cleaned = clean_strokes([path], page.rect)
        if not cleaned:
            return 0
        eraser_path = cleaned[0]
        reach = max(0.5, float(radius))
        doomed: list[int] = []
        to_view = page.rotation_matrix  # 저장된 점(회전 전) -> 화면 좌표
        for annot in self._iter_page_annots(page):
            if not is_ink_annot(annot):
                continue
            try:
                border = annot.border or {}
                stroke_width = float(border.get("width", 1.0) or 1.0)
                vertices = annot.vertices or []
            except (RuntimeError, ValueError, TypeError):
                continue
            for raw in vertices:
                points = []
                for p in raw:
                    q = fitz.Point(float(p[0]), float(p[1])) * to_view
                    points.append((q.x, q.y))
                if points and stroke_hit_by_path(points, stroke_width, eraser_path, reach):
                    doomed.append(annot.xref)
                    break
        if not doomed:
            return 0
        self._begin_ink_edit(continue_group)
        removed = 0
        for xref in doomed:
            for annot in self._iter_page_annots(page):
                if annot.xref == xref:
                    page.delete_annot(annot)
                    removed += 1
                    break
        self._finish_ink_edit()
        return removed

    def _ink_view_strokes(self, page, annot) -> list[list[tuple[float, float]]]:
        """Ink vertices in page-view coordinates (same space as the preview image)."""
        to_view = page.rotation_matrix
        strokes: list[list[tuple[float, float]]] = []
        try:
            vertices = annot.vertices or []
        except (RuntimeError, ValueError, TypeError):
            return strokes
        for raw in vertices:
            points: list[tuple[float, float]] = []
            for p in raw:
                q = fitz.Point(float(p[0]), float(p[1])) * to_view
                points.append((float(q.x), float(q.y)))
            if points:
                strokes.append(points)
        return strokes

    def _ink_item(self, page_index: int, page, annot) -> dict | None:
        if not is_ink_annot(annot):
            return None
        try:
            border = annot.border or {}
            width = float(border.get("width", 1.0) or 1.0)
            colors = annot.colors or {}
            stroke = colors.get("stroke") or (0.29, 0.29, 0.29)
            opacity = read_annot_opacity(annot)
        except (RuntimeError, ValueError, TypeError):
            return None
        strokes = self._ink_view_strokes(page, annot)
        if not strokes:
            return None
        xs = [p[0] for stroke in strokes for p in stroke]
        ys = [p[1] for stroke in strokes for p in stroke]
        pad = max(0.5, width / 2.0)
        return {
            "id": int(annot.xref),
            "pageIndex": int(page_index),
            "kind": "ink",
            "width": width,
            "color": [float(stroke[0]), float(stroke[1]), float(stroke[2])] if len(stroke) >= 3 else [0.29, 0.29, 0.29],
            "opacity": opacity,
            "rect": [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad],
            "strokes": [[[float(x), float(y)] for x, y in stroke] for stroke in strokes],
        }

    def ink_items(self, page_index: int | None = None) -> list[dict]:
        """이 앱이 그린 잉크(펜·연필·형광펜) 목록. page_index 가 None 이면 모든 쪽."""
        indices = range(len(self._doc)) if page_index is None else [page_index]
        items: list[dict] = []
        for index in indices:
            if not (0 <= index < len(self._doc)):
                continue
            page = self._doc[index]
            for annot in PdfDocument._iter_page_annots(page):
                item = self._ink_item(index, page, annot)
                if item is not None:
                    items.append(item)
        return items

    def delete_ink(self, page_index: int, xref: int) -> None:
        """선택 도구로 고른 잉크 주석 하나를 지운다."""
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        target = None
        for annot in self._iter_page_annots(page):
            if annot.xref == int(xref) and is_ink_annot(annot):
                target = annot
                break
        if target is None:
            raise ValueError("잉크 획을 찾지 못했습니다.")
        self._record_undo_checkpoint()
        page.delete_annot(target)
        self._touch()

    def update_ink(self, page_index: int, xref: int, strokes) -> dict:
        """선택 도구로 고른 잉크의 획 좌표를 바꾼다(이동·크기 조절). 반환: {id, newId, changed}."""
        if not (0 <= page_index < len(self._doc)):
            raise ValueError("페이지 번호가 올바르지 않습니다.")
        page = self._doc[page_index]
        target = None
        for annot in self._iter_page_annots(page):
            if annot.xref == int(xref) and is_ink_annot(annot):
                target = annot
                break
        if target is None:
            raise ValueError("잉크 획을 찾지 못했습니다.")
        cleaned = clean_strokes(strokes, page.rect)
        if not cleaned:
            raise ValueError("잉크 좌표가 올바르지 않습니다.")
        old_strokes = self._ink_view_strokes(page, target)
        if _same_ink_strokes(old_strokes, cleaned):
            return {"id": int(xref), "newId": int(xref), "changed": False}
        try:
            border = target.border or {}
            line_width = clamp_width(float(border.get("width", 1.0) or 1.0))
            colors = target.colors or {}
            color = clean_rgb(colors.get("stroke") or (0.29, 0.29, 0.29))
            alpha = read_annot_opacity(target)
        except (RuntimeError, ValueError, TypeError):
            line_width = 2.0
            color = (0.29, 0.29, 0.29)
            alpha = 1.0
        self._record_undo_checkpoint()
        old_id = int(target.xref)
        page.delete_annot(target)
        to_pdf = page.derotation_matrix
        annot = page.add_ink_annot(
            [[tuple(fitz.Point(x, y) * to_pdf) for x, y in stroke] for stroke in cleaned]
        )
        annot.set_border(width=line_width)
        annot.set_colors(stroke=color)
        if alpha < 1.0:
            annot.set_opacity(alpha)
        annot.set_info(title=INK_ANNOT_TITLE)
        annot.update()
        self._touch()
        return {"id": old_id, "newId": int(annot.xref), "changed": True}

    def insert_blank_page_at(self, index: int) -> None:
        """Insert a blank page at *index* (same size as a nearby page, or A4 if empty)."""
        index = max(0, min(index, len(self._doc)))
        self._record_undo_checkpoint()
        if len(self._doc) == 0:
            self._doc.new_page(width=595, height=842)
        else:
            ref_index = min(index, len(self._doc) - 1)
            rect = self._doc[ref_index].rect
            self._doc.new_page(pno=index, width=rect.width, height=rect.height)
        self._touch()

    def _insert_pdf_at(
        self,
        index: int,
        pdf_path: str,
        *,
        password: str | None = None,
        resolve_pdf_password: Callable[[str, bool], str | None] | None = None,
    ) -> int:
        pdf_bytes = PdfDocument._read_path_bytes(pdf_path)
        file_had_encryption = PdfDocument._pdf_bytes_encrypted(pdf_bytes)
        while True:
            try:
                src = PdfDocument._open_pdf_bytes(pdf_bytes, password=password)
                break
            except PdfPasswordRejected:
                if resolve_pdf_password is None:
                    raise
                password = resolve_pdf_password(pdf_path, True)
                if password is None:
                    return 0
            except PdfPasswordRequired:
                if resolve_pdf_password is None:
                    raise
                password = resolve_pdf_password(pdf_path, False)
                if password is None:
                    return 0
        try:
            if (
                file_had_encryption
                or password is not None
                or PdfDocument._metadata_shows_encryption(src)
            ):
                self._source_had_encryption = True
            page_count = len(src)
            if page_count:
                self._insert_pdf_pages(
                    self._doc,
                    src,
                    from_page=0,
                    to_page=page_count - 1,
                    start_at=index,
                )
            return page_count
        finally:
            src.close()

    def _insert_image_at(self, index: int, image_path: str) -> None:
        img_pdf = PdfDocument._open_image_as_document(image_path)
        try:
            self._insert_pdf_pages(
                self._doc,
                img_pdf,
                from_page=0,
                to_page=img_pdf.page_count - 1,
                start_at=index,
            )
        finally:
            img_pdf.close()

    def _open_pdf_for_page_indices(self, indices: list[int]) -> fitz.Document:
        ordered = sorted({index for index in indices if 0 <= index < len(self._doc)})
        if not ordered:
            raise ValueError("페이지를 선택하세요.")
        out = fitz.open()
        for index in ordered:
            self._insert_pdf_pages(
                out,
                self._doc,
                from_page=index,
                to_page=index,
                start_at=out.page_count,
            )
        return out

    def extract_pages_to_bytes(self, indices: list[int]) -> bytes:
        out = self._open_pdf_for_page_indices(indices)
        try:
            return self._serialize_doc_bytes(out)
        finally:
            out.close()

    def insert_pages_from_bytes(self, index: int, pdf_bytes: bytes) -> int:
        index = max(0, min(index, len(self._doc)))
        src = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            page_count = len(src)
            if page_count == 0:
                return 0
            self._record_undo_checkpoint()
            self._insert_pdf_pages(
                self._doc,
                src,
                from_page=0,
                to_page=page_count - 1,
                start_at=index,
            )
            self._touch()
            return page_count
        finally:
            src.close()

    def export_pages_to_pdf(self, indices: list[int], path: str) -> None:
        out = self._open_pdf_for_page_indices(indices)
        try:
            out.save(path, **self._save_kwargs())
        finally:
            out.close()

    @staticmethod
    def _sanitize_export_basename(name: str) -> str:
        for ch in '<>:"/\\|?*':
            name = name.replace(ch, "_")
        cleaned = name.strip(" .")
        return cleaned or "document"

    def export_pages_as_images(
        self,
        indices: list[int],
        folder: str,
        *,
        base_name: str | None = None,
        dpi: int = 150,
        image_format: str = "png",
        jpeg_quality: int = 92,
        include_annotations: bool = True,
        progress: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[str]:
        if not indices:
            raise ValueError("보낼 페이지를 선택하세요.")
        valid = sorted(
            {index for index in indices if 0 <= index < len(self._doc)}
        )
        if not valid:
            raise ValueError("저장할 유효한 페이지가 없습니다.")
        folder_path = Path(folder)
        folder_path.mkdir(parents=True, exist_ok=True)
        stem = self._sanitize_export_basename(
            base_name if base_name is not None else Path(self.display_name).stem
        )
        saved: list[str] = []
        zoom = max(0.1, float(dpi) / 72.0)
        ext = "jpg" if image_format.lower() in ("jpg", "jpeg") else "png"
        for position, index in enumerate(valid, start=1):
            if should_cancel is not None and should_cancel():
                break
            if progress is not None:
                progress(position, len(valid))
            pix = self.render_page_pixmap(index, zoom, annots=include_annotations)
            try:
                filename = folder_path / f"{stem}_{index + 1}.{ext}"
                if ext == "jpg":
                    pix.save(str(filename), jpg_quality=max(1, min(100, jpeg_quality)))
                else:
                    pix.save(str(filename))
                saved.append(str(filename))
            finally:
                pix = None
        if not saved:
            if should_cancel is not None and should_cancel():
                return saved
            raise ValueError("이미지를 저장하지 못했습니다.")
        return saved

    @staticmethod
    def is_supported_file(path: str) -> bool:
        ext = Path(path).suffix.lower()
        return (
            ext in PDF_EXTENSIONS
            or ext in IMAGE_EXTENSIONS
            or ext in HWP_EXTENSIONS
            or ext in TEXT_EXTENSIONS
        )
