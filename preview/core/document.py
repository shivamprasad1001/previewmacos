"""
Document model supporting both multi-page PDFs (via PyMuPDF) and Image collections/folders (via Pillow).
Provides high-DPI rendering, thumbnail caching, text extraction, search, and page manipulations.
"""

import logging
import os
import re
import io
import shutil
import tempfile
from collections import OrderedDict
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass

import pymupdf
from PIL import Image
from PyQt6.QtGui import QImage, QPixmap, QPainter, QPen, QColor
from PyQt6.QtCore import QObject, pyqtSignal, QRectF, Qt, QBuffer, QIODevice, QThread

SUPPORTED_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tiff', '.tif', '.gif'}

class PasswordRequiredError(Exception):
    """Raised when an encrypted PDF requires a user password."""
    pass

def natural_sort_key(s: str):
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]

@dataclass
class SearchResult:
    page_num: int
    rect: QRectF
    text: str

class LRUCache:
    """Memory-bounded LRU cache with eviction of least-recently-used items."""

    def __init__(self, maxsize: int = 50):
        self._maxsize = max(1, maxsize)
        self._data: OrderedDict = OrderedDict()

    @property
    def maxsize(self) -> int:
        return self._maxsize

    @maxsize.setter
    def maxsize(self, size: int):
        self._maxsize = max(1, size)
        self._evict()

    def _evict(self):
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def get(self, key, default=None):
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        return default

    def set(self, key, value):
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = value
        self._evict()

    def pop(self, key, default=None):
        return self._data.pop(key, default)

    def clear(self):
        self._data.clear()

    def remove_keys(self, predicate):
        to_remove = [k for k in self._data if predicate(k)]
        for k in to_remove:
            self._data.pop(k, None)

    def remove_page(self, page_idx: int):
        """Removes all cached entries associated with page_idx."""
        self.remove_keys(lambda k: (isinstance(k, tuple) and len(k) > 0 and k[0] == page_idx) or k == page_idx)

    def update(self, *args, **kwargs):
        for k, v in dict(*args, **kwargs).items():
            self.set(k, v)

    def __contains__(self, key):
        return key in self._data

    def __getitem__(self, key):
        if key not in self._data:
            raise KeyError(key)
        self._data.move_to_end(key)
        return self._data[key]

    def __setitem__(self, key, value):
        self.set(key, value)

    def __delitem__(self, key):
        del self._data[key]

    def __len__(self):
        return len(self._data)

    def __iter__(self):
        return iter(self._data)

    def items(self):
        return self._data.items()

    def keys(self):
        return self._data.keys()

    def values(self):
        return self._data.values()


class PagePrefetchWorker(QThread):
    """Background worker thread to render adjacent pages without blocking UI."""
    page_rendered = pyqtSignal(int, float, int, QImage)  # page_idx, zoom, rot, QImage

    def __init__(self, doc_target, page_indices: List[int], zoom: float = 1.0, rotations: Optional[Dict[int, int]] = None):
        super().__init__()
        self.doc_target = doc_target
        self.page_indices = page_indices
        self.zoom = zoom
        self.rotations = rotations or {}
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        if not self.page_indices:
            return
        pdf_clone = None
        try:
            if isinstance(self.doc_target, str) and os.path.isfile(self.doc_target) and self.doc_target.lower().endswith(".pdf"):
                pdf_clone = pymupdf.open(self.doc_target)
            elif hasattr(self.doc_target, "tobytes"):
                pdf_clone = pymupdf.open("pdf", self.doc_target.tobytes())

            for p_idx in self.page_indices:
                if self._is_cancelled:
                    break
                if pdf_clone and 0 <= p_idx < len(pdf_clone):
                    rot = self.rotations.get(p_idx, 0)
                    page = pdf_clone[p_idx]
                    total_rot = (page.rotation + rot) % 360
                    mat = pymupdf.Matrix(self.zoom, self.zoom).prerotate(total_rot)
                    pix = page.get_pixmap(matrix=mat, alpha=False)
                    img_data = bytes(pix.samples)
                    qimg = QImage(img_data, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
                    if not self._is_cancelled:
                        self.page_rendered.emit(p_idx, self.zoom, rot, qimg)
        except Exception:
            logging.getLogger(__name__).exception("Prefetch render worker failed")
        finally:
            if pdf_clone:
                try:
                    pdf_clone.close()
                except Exception:
                    logging.getLogger(__name__).exception("Failed to close cloned PDF in prefetch worker")


class Document(QObject):
    """Unified document representation for PDFs and Image collections/folders."""

    document_changed = pyqtSignal()
    page_changed = pyqtSignal(int)

    def __init__(self, initial_target: Optional[Any] = None, password: Optional[str] = None):
        super().__init__()
        self.file_path: Optional[str] = None
        self.file_name: str = "Untitled"
        self.is_pdf: bool = False
        self.page_count: int = 0
        self.current_page: int = 0
        self.rotations: Dict[int, int] = {}  # page_idx -> degree
        self._dirty_pages: set[int] = set()
        self._is_dirty: bool = False
        self.is_dirty = False
        self.metadata: Dict[str, Any] = {}

        # Multi-image list
        self.image_paths: List[str] = []
        self._image_cache: LRUCache = LRUCache(maxsize=50)

        # Internal engines
        self._pdf_doc: Optional[pymupdf.Document] = None
        self._pil_image: Optional[Image.Image] = None  # Current active image
        self.max_cached_pages: int = 50
        self._thumbnail_cache: LRUCache = LRUCache(maxsize=150)
        self._rendered_cache: LRUCache = LRUCache(maxsize=self.max_cached_pages)
        self._pdf_spans_cache: Dict[int, List[Dict[str, Any]]] = {}
        self._page_words_cache: Dict[int, List[Tuple[QRectF, str]]] = {}
        self._prefetch_worker: Optional[PagePrefetchWorker] = None

        if initial_target:
            if isinstance(initial_target, list):
                self.load_files(initial_target)
            elif os.path.isdir(initial_target):
                self.load_folder(initial_target)
            elif os.path.isfile(initial_target):
                self.load_file(initial_target, password=password)

    @property
    def is_dirty(self) -> bool:
        return self._is_dirty or bool(self._dirty_pages)

    @is_dirty.setter
    def is_dirty(self, value: bool):
        self._is_dirty = value
        if not value:
            self._dirty_pages.clear()

    def load_file(self, file_path: str, password: Optional[str] = None) -> bool:
        """Loads a PDF, single image, or folder."""
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        if os.path.isdir(file_path):
            return self.load_folder(file_path)

        ext = os.path.splitext(file_path)[1].lower()
        if ext == '.pdf':
            return self._load_single_pdf(file_path, password=password)
        elif ext in SUPPORTED_IMAGE_EXTS:
            return self.load_files([file_path])
        else:
            # Try loading as image fallback
            return self.load_files([file_path])

    def load_files(self, file_paths: List[str]) -> bool:
        """Loads a list of image files as a multi-page image collection."""
        valid_paths = [os.path.abspath(p) for p in file_paths if os.path.isfile(p)]
        if not valid_paths:
            return False

        # If single PDF
        if len(valid_paths) == 1 and valid_paths[0].lower().endswith('.pdf'):
            return self._load_single_pdf(valid_paths[0])

        self._reset_state()
        self.is_pdf = False
        self.image_paths = valid_paths
        self.page_count = len(valid_paths)
        self.file_path = valid_paths[0]

        if len(valid_paths) == 1:
            self.file_name = os.path.basename(valid_paths[0])
        else:
            folder_name = os.path.basename(os.path.dirname(valid_paths[0])) or "Images"
            self.file_name = f"{folder_name} ({len(valid_paths)} images)"

        self._load_current_image(0)
        self.document_changed.emit()
        return True

    def load_folder(self, folder_path: str) -> bool:
        """Finds all supported images in a folder and loads them in natural order."""
        if not os.path.isdir(folder_path):
            raise NotADirectoryError(f"Not a directory: {folder_path}")

        all_files = os.listdir(folder_path)
        all_files.sort(key=natural_sort_key)

        image_files = [
            os.path.join(folder_path, f) for f in all_files
            if os.path.splitext(f)[1].lower() in SUPPORTED_IMAGE_EXTS
        ]

        if not image_files:
            raise FileNotFoundError(f"No supported images found in: {folder_path}")

        return self.load_files(image_files)

    def _reset_state(self):
        self.rotations.clear()
        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._image_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self.is_dirty = False
        self.current_page = 0
        if self._pdf_doc:
            try:
                self._pdf_doc.close()
            except Exception:
                logging.getLogger(__name__).exception("Failed to close PDF document during reset")
            self._pdf_doc = None
        self._pil_image = None

    def _mark_page_dirty(self, page_idx: int):
        self.is_dirty = True
        if not self.is_pdf and 0 <= page_idx < self.page_count:
            self._dirty_pages.add(page_idx)

    def page_file_path(self, page_idx: int) -> Optional[str]:
        """Returns the on-disk source path for a page."""
        if self.is_pdf:
            return self.file_path
        if 0 <= page_idx < len(self.image_paths):
            return self.image_paths[page_idx]
        return self.file_path

    @property
    def active_file_path(self) -> Optional[str]:
        """Returns the source path for the currently displayed page."""
        return self.page_file_path(self.current_page)

    def _remap_dirty_pages_delete(self, deleted_idx: int):
        remapped = set()
        for idx in self._dirty_pages:
            if idx < deleted_idx:
                remapped.add(idx)
            elif idx > deleted_idx:
                remapped.add(idx - 1)
        self._dirty_pages = remapped

    def _remap_dirty_pages_insert(self, insert_at: int, count: int = 1):
        self._dirty_pages = {
            idx + count if idx >= insert_at else idx
            for idx in self._dirty_pages
        }

    def _remap_dirty_pages_duplicate(self, duplicated_idx: int):
        self._dirty_pages = {
            idx + 1 if idx > duplicated_idx else idx
            for idx in self._dirty_pages
        }

    def _remap_dirty_pages_move(self, from_idx: int, to_idx: int):
        remapped = set()
        for idx in self._dirty_pages:
            if idx == from_idx:
                remapped.add(to_idx)
            elif from_idx < to_idx and from_idx < idx <= to_idx:
                remapped.add(idx - 1)
            elif to_idx < from_idx and to_idx <= idx < from_idx:
                remapped.add(idx + 1)
            else:
                remapped.add(idx)
        self._dirty_pages = remapped

    def _load_single_pdf(self, file_path: str, password: Optional[str] = None) -> bool:
        self._reset_state()
        self.file_path = os.path.abspath(file_path)
        self.file_name = os.path.basename(file_path)
        self.is_pdf = True
        self._pdf_doc = pymupdf.open(file_path)

        if self._pdf_doc.is_encrypted:
            if password is not None:
                rc = self._pdf_doc.authenticate(password)
                if rc == 0:
                    raise PasswordRequiredError("Incorrect password for PDF.")
            else:
                rc = self._pdf_doc.authenticate("")
                if rc == 0:
                    raise PasswordRequiredError(f"Password required to open '{self.file_name}'.")

        self.page_count = len(self._pdf_doc)

        meta = self._pdf_doc.metadata or {}
        stat = os.stat(file_path)
        self.metadata = {
            "title": meta.get("title", "") or self.file_name,
            "author": meta.get("author", "Unknown"),
            "subject": meta.get("subject", ""),
            "keywords": meta.get("keywords", ""),
            "producer": meta.get("producer", ""),
            "creator": meta.get("creator", ""),
            "format": meta.get("format", "PDF"),
            "file_size": stat.st_size,
            "page_count": self.page_count,
        }
        self.current_page = 0
        self.document_changed.emit()
        return True

    def authenticate_password(self, password: str) -> bool:
        """Authenticates an encrypted PDF with the given password."""
        if self.is_pdf and self._pdf_doc and self._pdf_doc.is_encrypted:
            rc = self._pdf_doc.authenticate(password)
            if rc > 0:
                self.page_count = len(self._pdf_doc)
                self.current_page = 0
                self.document_changed.emit()
                return True
        return False

    def _get_pil_for_page(self, page_idx: int) -> Optional[Image.Image]:
        if self.is_pdf:
            return None
        if page_idx in self._image_cache:
            return self._image_cache[page_idx]
        if 0 <= page_idx < len(self.image_paths):
            try:
                img = Image.open(self.image_paths[page_idx])
                self._image_cache[page_idx] = img
                return img
            except Exception:
                return None
        return None

    def _load_current_image(self, page_idx: int):
        img = self._get_pil_for_page(page_idx)
        self._pil_image = img
        if img and 0 <= page_idx < len(self.image_paths):
            path = self.image_paths[page_idx]
            stat = os.stat(path) if os.path.exists(path) else None
            dpi = img.info.get("dpi", (72, 72))
            self.metadata = {
                "title": os.path.basename(path),
                "format": img.format or "Image",
                "mode": img.mode,
                "dimensions": f"{img.width} × {img.height}",
                "width": img.width,
                "height": img.height,
                "dpi": dpi[0] if isinstance(dpi, tuple) else dpi,
                "file_size": stat.st_size if stat else 0,
                "page_count": self.page_count,
            }

    def set_current_page(self, page_idx: int):
        if 0 <= page_idx < self.page_count:
            if page_idx != self.current_page:
                self.current_page = page_idx
                if not self.is_pdf:
                    self._load_current_image(page_idx)
                self.page_changed.emit(page_idx)
            self.prefetch_adjacent_pages(page_idx)

    def prefetch_adjacent_pages(self, current_page: int, zoom: float = 1.0):
        """Prefetches pages N-1 and N+1 in a background QThread for instant page turning."""
        if not self.is_pdf or self.page_count <= 1:
            return

        adjacent = []
        for p in (current_page + 1, current_page - 1):
            if 0 <= p < self.page_count:
                rot = self.rotations.get(p, 0)
                cache_key = (p, round(zoom, 2), rot)
                if cache_key not in self._rendered_cache:
                    adjacent.append(p)

        if not adjacent:
            return

        if self._prefetch_worker and self._prefetch_worker.isRunning():
            self._prefetch_worker.cancel()
            self._prefetch_worker.wait(100)

        target = self.file_path if (self.file_path and os.path.exists(self.file_path)) else self._pdf_doc
        self._prefetch_worker = PagePrefetchWorker(
            doc_target=target,
            page_indices=adjacent,
            zoom=zoom,
            rotations=self.rotations
        )
        self._prefetch_worker.page_rendered.connect(self._on_prefetched_page_ready)
        self._prefetch_worker.start()

    def _on_prefetched_page_ready(self, page_idx: int, zoom: float, rot: int, qimg: QImage):
        cache_key = (page_idx, round(zoom, 2), rot)
        if cache_key not in self._rendered_cache:
            pixmap = QPixmap.fromImage(qimg)
            self._rendered_cache.set(cache_key, pixmap)

    @classmethod
    def benchmark_memory_footprint(cls, num_pages: int = 1000) -> Dict[str, Any]:
        """
        Creates an in-memory document with num_pages, simulates page viewing
        and rendering, and verifies that cache eviction keeps memory bounded.
        """
        gen_doc = pymupdf.open()
        for i in range(num_pages):
            p = gen_doc.new_page(width=595, height=842)
            p.insert_text((50, 50), f"Benchmark Document Page {i+1}")
        pdf_bytes = gen_doc.tobytes()
        gen_doc.close()

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(pdf_bytes)
            tmp_path = tf.name

        try:
            doc = Document(tmp_path)
            # Render through pages
            for p in range(min(num_pages, 120)):
                _ = doc.render_page(p, zoom=1.0)

            cache_len = len(doc._rendered_cache)
            max_limit = doc.max_cached_pages
            return {
                "num_pages": num_pages,
                "cached_pages": cache_len,
                "cache_limit": max_limit,
                "is_bounded": cache_len <= max_limit,
            }
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def get_page_size(self, page_idx: int = 0) -> Tuple[float, float]:
        """Returns (width, height) of the given page in points or pixels."""
        if self.is_pdf and self._pdf_doc:
            if 0 <= page_idx < self.page_count:
                page = self._pdf_doc[page_idx]
                rot = (page.rotation + self.rotations.get(page_idx, 0)) % 360
                rect = page.rect
                if rot in (90, 270):
                    return rect.height, rect.width
                return rect.width, rect.height
        else:
            img = self._get_pil_for_page(page_idx)
            if img:
                rot = self.rotations.get(page_idx, 0) % 360
                if rot in (90, 270):
                    return float(img.height), float(img.width)
                return float(img.width), float(img.height)
        return (600.0, 800.0)

    def render_page(self, page_idx: int, zoom: float = 1.0) -> QPixmap:
        """Renders page with given zoom and rotation to QPixmap."""
        rot = self.rotations.get(page_idx, 0)
        cache_key = (page_idx, round(zoom, 2), rot)
        if cache_key in self._rendered_cache:
            return self._rendered_cache[cache_key]

        if self.is_pdf and self._pdf_doc:
            if 0 <= page_idx < self.page_count:
                page = self._pdf_doc[page_idx]
                total_rot = (page.rotation + rot) % 360
                scale = zoom
                mat = pymupdf.Matrix(scale, scale).prerotate(total_rot)
                pix = page.get_pixmap(matrix=mat, alpha=False)

                img_data = pix.samples
                bytes_per_line = pix.stride
                qimg = QImage(img_data, pix.width, pix.height, bytes_per_line, QImage.Format.Format_RGB888)
                pixmap = QPixmap.fromImage(qimg)
                self._rendered_cache[cache_key] = pixmap
                return pixmap

        else:
            img = self._get_pil_for_page(page_idx)
            if img:
                if rot != 0:
                    img = img.rotate(-rot, expand=True)

                target_w = max(1, int(img.width * zoom))
                target_h = max(1, int(img.height * zoom))
                resized = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

                if resized.mode != "RGBA":
                    resized = resized.convert("RGBA")
                data = resized.tobytes("raw", "RGBA")
                qimg = QImage(data, resized.width, resized.height, QImage.Format.Format_RGBA8888)
                pixmap = QPixmap.fromImage(qimg)
                self._rendered_cache[cache_key] = pixmap
                return pixmap

        fallback = QPixmap(100, 100)
        fallback.fill()
        return fallback

    def get_thumbnail(self, page_idx: int, width: int = 120) -> QPixmap:
        """Generates a high-quality thumbnail for the sidebar with caching."""
        rot = self.rotations.get(page_idx, 0)
        cache_key = (page_idx, int(width), rot)
        if cache_key in self._thumbnail_cache:
            return self._thumbnail_cache[cache_key]

        w_pt, h_pt = self.get_page_size(page_idx)
        if w_pt <= 0:
            w_pt = 1
        zoom = width / w_pt
        pixmap = self.render_page(page_idx, zoom=zoom)
        self._thumbnail_cache[cache_key] = pixmap
        return pixmap

    def _invalidate_thumbnail(self, page_idx: Optional[int] = None):
        if page_idx is None:
            self._thumbnail_cache.clear()
        else:
            self._thumbnail_cache.remove_page(page_idx)

    def rotate_page(self, page_idx: int, degrees: int = 90):
        """Rotates a specific page by +90 or -90 degrees."""
        current = self.rotations.get(page_idx, 0)
        self.rotations[page_idx] = (current + degrees) % 360
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._mark_page_dirty(page_idx)
        self.page_changed.emit(page_idx)

    def rotate_all(self, degrees: int = 90):
        for p in range(self.page_count):
            self.rotate_page(p, degrees)

    def search_text(self, query: str) -> List[SearchResult]:
        results: List[SearchResult] = []
        if not self.is_pdf or not self._pdf_doc or not query.strip():
            return results

        q = query.strip()
        for idx, page in enumerate(self._pdf_doc):
            rects = page.search_for(q)
            for r in rects:
                results.append(SearchResult(
                    page_num=idx,
                    rect=QRectF(r.x0, r.y0, r.x1 - r.x0, r.y1 - r.y0),
                    text=q
                ))
        return results

    def get_outline(self) -> List[Tuple[int, str, int]]:
        if self.is_pdf and self._pdf_doc:
            try:
                toc = self._pdf_doc.get_toc()
                return [(item[0], item[1], item[2] - 1) for item in toc]
            except Exception:
                return []
        return []

    def get_page_links(self, page_idx: int) -> List[Dict[str, Any]]:
        """Returns clickable internal and external hyperlinks on the specified PDF page."""
        links: List[Dict[str, Any]] = []
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return links
        try:
            page = self._pdf_doc[page_idx]
            for link in page.get_links():
                r = link.get("from")
                if r:
                    rect = QRectF(r.x0, r.y0, r.x1 - r.x0, r.y1 - r.y0)
                    links.append({
                        "rect": rect,
                        "uri": link.get("uri"),
                        "page": link.get("page"),  # Destination page index
                        "kind": link.get("kind")
                    })
        except Exception:
            logging.getLogger(__name__).exception("Failed to extract links from page %s", page_idx)
        return links

    def get_page_words(self, page_idx: int) -> List[Tuple[QRectF, str]]:
        """Returns individual word bounding boxes and strings for interactive text selection."""
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return []
        if page_idx in self._page_words_cache:
            return self._page_words_cache[page_idx]
        words: List[Tuple[QRectF, str]] = []
        try:
            page = self._pdf_doc[page_idx]
            raw_words = page.get_text("words")
            for w in raw_words:
                rect = QRectF(w[0], w[1], w[2] - w[0], w[3] - w[1])
                words.append((rect, w[4]))
            self._page_words_cache[page_idx] = words
        except Exception:
            logging.getLogger(__name__).exception("Failed to extract words from page %s", page_idx)
        return words

    @staticmethod
    def _map_pdf_font(font_name: str, is_bold: bool, is_italic: bool) -> str:
        """Maps a PDF font name and style flags to a PyMuPDF Base14 font identifier."""
        low = (font_name or "").lower()
        if any(k in low for k in ("times", "serif", "georgia", "garamond", "cambria", "palatino")):
            if is_bold and is_italic:
                return "tibi"
            if is_bold:
                return "tibo"
            if is_italic:
                return "tiit"
            return "tiro"
        if any(k in low for k in ("cour", "mono", "consola", "menlo", "fira")):
            if is_bold and is_italic:
                return "cobi"
            if is_bold:
                return "cobo"
            if is_italic:
                return "coit"
            return "cour"
        if is_bold and is_italic:
            return "hebi"
        if is_bold:
            return "hebo"
        if is_italic:
            return "heit"
        return "helv"

    @staticmethod
    def _sample_pdf_bg_color(page: "pymupdf.Page", rect: "pymupdf.Rect") -> Tuple[int, int, int]:
        """Samples the background color along the outer border of a PDF text rect."""
        try:
            clip = pymupdf.Rect(rect.x0 - 2, rect.y0 - 2, rect.x1 + 2, rect.y1 + 2) & page.rect
            if clip.is_empty or clip.width < 1 or clip.height < 1:
                return (255, 255, 255)
            pix = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(1, 1), alpha=False)
            w, h, n = pix.width, pix.height, pix.n
            samples = pix.samples
            border_pixels = []
            for x in range(w):
                for y in (0, h - 1):
                    idx = (y * w + x) * n
                    border_pixels.append((samples[idx], samples[idx + 1], samples[idx + 2]))
            for y in range(h):
                for x in (0, w - 1):
                    idx = (y * w + x) * n
                    border_pixels.append((samples[idx], samples[idx + 1], samples[idx + 2]))
            if not border_pixels:
                return (255, 255, 255)
            from collections import Counter
            return Counter(border_pixels).most_common(1)[0][0]
        except Exception:
            return (255, 255, 255)

    def get_pdf_text_spans(self, page_idx: int) -> List[Dict[str, Any]]:
        """Extracts editable PDF text spans with bounding boxes, fonts, and colors."""
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return []
        if page_idx in self._pdf_spans_cache:
            return self._pdf_spans_cache[page_idx]
        spans: List[Dict[str, Any]] = []
        try:
            page = self._pdf_doc[page_idx]
            text_dict = page.get_text("dict")
            for block in text_dict.get("blocks", []):
                if block.get("type", 0) != 0:
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        txt = span.get("text", "")
                        if not txt or not txt.strip():
                            continue
                        bbox = tuple(float(v) for v in span["bbox"])
                        origin = tuple(float(v) for v in span.get("origin", (bbox[0], bbox[3])))
                        flags = int(span.get("flags", 0))
                        font_name = str(span.get("font", "Helvetica"))
                        low_font = font_name.lower()
                        is_bold = bool(flags & 16) or any(k in low_font for k in ("bold", "black", "heavy", "demi"))
                        is_italic = bool(flags & 2) or any(k in low_font for k in ("italic", "oblique"))
                        c = int(span.get("color", 0))
                        color = ((c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF)
                        spans.append({
                            "text": txt,
                            "bbox": bbox,
                            "origin": origin,
                            "font": font_name,
                            "size": float(span.get("size", 12.0)),
                            "flags": flags,
                            "is_bold": is_bold,
                            "is_italic": is_italic,
                            "color": color,
                        })
            self._pdf_spans_cache[page_idx] = spans
        except Exception:
            logging.getLogger(__name__).exception("Failed to extract text spans from page %s", page_idx)
        return spans

    def get_pdf_text_span_at(self, page_idx: int, doc_pt: QPointF, include_bg: bool = True) -> Optional[Dict[str, Any]]:
        """Returns the PDF text span under doc_pt, optionally sampling its background color."""
        px, py = float(doc_pt.x()), float(doc_pt.y())
        for span in self.get_pdf_text_spans(page_idx):
            x0, y0, x1, y1 = span["bbox"]
            if (x0 - 2.0) <= px <= (x1 + 2.0) and (y0 - 2.0) <= py <= (y1 + 2.0):
                result = dict(span)
                if include_bg and self._pdf_doc:
                    result["bg_color"] = self._sample_pdf_bg_color(self._pdf_doc[page_idx], pymupdf.Rect(x0, y0, x1, y1))
                return result
        return None

    def edit_pdf_text(
        self,
        page_idx: int,
        bbox: Tuple[float, float, float, float],
        origin: Tuple[float, float],
        new_text: str,
        font_name: str,
        font_size: float,
        text_color: Tuple[int, int, int],
        bg_color: Tuple[int, int, int] = (255, 255, 255),
        is_bold: bool = False,
        is_italic: bool = False,
    ) -> Optional[Tuple[bytes, bytes]]:
        """Replaces PDF text at bbox/origin while preserving style and colors; returns (before_bytes, after_bytes)."""
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return None
        before_bytes = self._pdf_doc.tobytes()
        page = self._pdf_doc[page_idx]
        fill_rgb = (bg_color[0] / 255.0, bg_color[1] / 255.0, bg_color[2] / 255.0)
        page.add_redact_annot(pymupdf.Rect(bbox), fill=fill_rgb)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

        if new_text:
            mapped_font = self._map_pdf_font(font_name, is_bold, is_italic)
            txt_rgb = (text_color[0] / 255.0, text_color[1] / 255.0, text_color[2] / 255.0)
            page.insert_text(
                pymupdf.Point(origin[0], origin[1]),
                new_text,
                fontname=mapped_font,
                fontsize=max(1.0, float(font_size)),
                color=txt_rgb,
            )

        after_bytes = self._pdf_doc.tobytes()
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._pdf_spans_cache.pop(page_idx, None)
        self._page_words_cache.pop(page_idx, None)
        self.is_dirty = True
        self.page_changed.emit(page_idx)
        return (before_bytes, after_bytes)

    def restore_pdf_bytes(self, pdf_bytes: bytes, page_idx: int) -> None:
        """Restores PDF document state from serialized bytes (for undo/redo)."""
        if not self.is_pdf:
            return
        if self._pdf_doc:
            self._pdf_doc.close()
        self._pdf_doc = pymupdf.open("pdf", pdf_bytes)
        self.page_count = len(self._pdf_doc)
        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self.is_dirty = True
        self.page_changed.emit(page_idx)

    def get_form_fields(self, page_idx: int) -> List[Dict[str, Any]]:
        """Returns interactive form fields (widgets) on the specified page."""
        fields: List[Dict[str, Any]] = []
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return fields
        try:
            page = self._pdf_doc[page_idx]
            for w in page.widgets():
                r = w.rect
                fields.append({
                    "name": w.field_name,
                    "type": w.field_type_string,
                    "rect": QRectF(r.x0, r.y0, r.x1 - r.x0, r.y1 - r.y0),
                    "value": w.field_value
                })
        except Exception:
            logging.getLogger(__name__).exception("Failed to extract form fields from page %s", page_idx)
        return fields

    def set_form_field_value(self, page_idx: int, field_name: str, value: Any) -> bool:
        """Sets a form widget value and refreshes page rendering."""
        if not self.is_pdf or not self._pdf_doc or not (0 <= page_idx < self.page_count):
            return False
        try:
            page = self._pdf_doc[page_idx]
            for w in page.widgets():
                if w.field_name == field_name:
                    w.field_value = value
                    w.update()
                    self.is_dirty = True
                    self._rendered_cache.clear()
                    self._invalidate_thumbnail(page_idx)
                    self.page_changed.emit(page_idx)
                    return True
        except Exception:
            logging.getLogger(__name__).exception("Failed to set form field %s on page %s", field_name, page_idx)
        return False

    def update_image(self, new_pil_image: Image.Image, page_idx: Optional[int] = None):
        """Updates internal image after adjustments, filters or crop."""
        idx = page_idx if page_idx is not None else self.current_page
        self._image_cache[idx] = new_pil_image
        if idx == self.current_page:
            self._pil_image = new_pil_image
        self._invalidate_thumbnail(idx)
        self._rendered_cache.remove_page(idx)
        self._mark_page_dirty(idx)
        self.metadata["width"] = new_pil_image.width
        self.metadata["height"] = new_pil_image.height
        self.metadata["dimensions"] = f"{new_pil_image.width} × {new_pil_image.height}"
        self.document_changed.emit()

    def delete_page(self, page_idx: int) -> bool:
        """Deletes a specific page from the document. Returns True if successful."""
        if self.page_count <= 1 or not (0 <= page_idx < self.page_count):
            return False

        if self.is_pdf and self._pdf_doc:
            try:
                self._pdf_doc.delete_page(page_idx)
                self.page_count = len(self._pdf_doc)
            except Exception:
                return False
        else:
            if 0 <= page_idx < len(self.image_paths):
                del self.image_paths[page_idx]
                self.page_count = len(self.image_paths)
            else:
                return False

        # Adjust rotations map
        new_rotations = {}
        for idx, deg in self.rotations.items():
            if idx < page_idx:
                new_rotations[idx] = deg
            elif idx > page_idx:
                new_rotations[idx - 1] = deg
        self.rotations = new_rotations

        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._image_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self._remap_dirty_pages_delete(page_idx)
        self.is_dirty = True

        if self.current_page >= self.page_count:
            self.current_page = max(0, self.page_count - 1)

        if not self.is_pdf and self.page_count > 0:
            self._load_current_image(self.current_page)

        self.document_changed.emit()
        self.page_changed.emit(self.current_page)
        return True

    def duplicate_page(self, page_idx: int) -> bool:
        """Duplicates the given page immediately after it."""
        if not (0 <= page_idx < self.page_count):
            return False

        baked_duplicate = False
        if self.is_pdf and self._pdf_doc:
            try:
                temp = pymupdf.open('pdf', self._pdf_doc.tobytes())
                self._pdf_doc.insert_pdf(temp, from_page=page_idx, to_page=page_idx, start_at=page_idx + 1)
                self.page_count = len(self._pdf_doc)
            except Exception:
                return False
        else:
            if 0 <= page_idx < len(self.image_paths):
                try:
                    from PIL.ImageQt import ImageQt
                    source_pix = self.render_page(page_idx, zoom=1.0)
                    duplicate_img = ImageQt.imageFromQPixmap(source_pix)
                    if duplicate_img is None:
                        raise ValueError("Could not rasterize duplicated page")
                    tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
                    tf.close()
                    duplicate_img.save(tf.name, "PNG")
                    self.image_paths.insert(page_idx + 1, tf.name)
                    baked_duplicate = True
                except Exception:
                    self.image_paths.insert(page_idx + 1, self.image_paths[page_idx])
                self.page_count = len(self.image_paths)
            else:
                return False

        # Adjust rotations map
        new_rotations = {}
        for idx, deg in self.rotations.items():
            if idx <= page_idx:
                new_rotations[idx] = deg
            else:
                new_rotations[idx + 1] = deg
        if page_idx in self.rotations and not baked_duplicate:
            new_rotations[page_idx + 1] = self.rotations[page_idx]
        self.rotations = new_rotations

        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._image_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self._remap_dirty_pages_duplicate(page_idx)
        if not baked_duplicate and page_idx in self._dirty_pages:
            self._dirty_pages.add(page_idx + 1)
        self.is_dirty = True

        self.document_changed.emit()
        return True

    def insert_blank_page(self, after_page_idx: int) -> bool:
        """Inserts a blank page after the specified page index."""
        if not (0 <= after_page_idx < self.page_count):
            after_page_idx = max(0, self.page_count - 1)

        w_pt, h_pt = self.get_page_size(after_page_idx)
        insert_at = after_page_idx + 1

        if self.is_pdf and self._pdf_doc:
            try:
                self._pdf_doc.new_page(pno=insert_at, width=w_pt, height=h_pt)
                self.page_count = len(self._pdf_doc)
            except Exception:
                return False
        else:
            # For image collection, create a blank white canvas image
            try:
                blank_img = Image.new("RGB", (max(100, int(w_pt)), max(100, int(h_pt))), color="white")
                import tempfile
                tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
                tf.close()
                blank_img.save(tf.name)
                self.image_paths.insert(insert_at, tf.name)
                self.page_count = len(self.image_paths)
            except Exception:
                return False

        # Shift rotations
        new_rotations = {}
        for idx, deg in self.rotations.items():
            if idx < insert_at:
                new_rotations[idx] = deg
            else:
                new_rotations[idx + 1] = deg
        self.rotations = new_rotations

        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._image_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self._remap_dirty_pages_insert(insert_at)
        self.is_dirty = True

        self.document_changed.emit()
        return True

    def extract_text(self, page_idx: Optional[int] = None) -> str:
        """Extracts text from the current page or entire document."""
        if not self.is_pdf or not self._pdf_doc:
            return ""

        try:
            if page_idx is not None:
                if 0 <= page_idx < len(self._pdf_doc):
                    return self._pdf_doc[page_idx].get_text()
                return ""
            else:
                pages_text = []
                for p_idx, page in enumerate(self._pdf_doc):
                    txt = page.get_text().strip()
                    if txt:
                        pages_text.append(f"--- Page {p_idx + 1} ---\n{txt}")
                return "\n\n".join(pages_text)
        except Exception:
            return ""

    @classmethod
    def compress_pdf_document(cls, pdf_doc, output_path: Optional[str] = None) -> bytes:
        """
        Compresses a PyMuPDF Document by downsampling high-resolution images,
        re-encoding images with optimized JPEG compression, stripping redundant
        font subsets/objects, and saving with garbage=4, deflate=True, clean=True.
        """
        import io
        from PIL import Image

        for page in pdf_doc:
            try:
                img_list = page.get_images(full=True)
                for img_info in img_list:
                    xref = img_info[0]
                    try:
                        extracted = pdf_doc.extract_image(xref)
                        if not extracted or "image" not in extracted:
                            continue
                        img_bytes = extracted["image"]
                        width = extracted.get("width", 0)
                        height = extracted.get("height", 0)

                        pil_img = Image.open(io.BytesIO(img_bytes))
                        max_dim = 1200
                        if width > max_dim or height > max_dim:
                            scale = min(max_dim / width, max_dim / height)
                            new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
                            pil_img = pil_img.resize(new_size, Image.Resampling.LANCZOS)

                        buf = io.BytesIO()
                        if pil_img.mode in ("RGBA", "P"):
                            pil_img = pil_img.convert("RGB")
                        pil_img.save(buf, format="JPEG", quality=75, optimize=True)
                        page.replace_image(xref, stream=buf.getvalue())
                    except Exception:
                        continue
            except Exception:
                continue

        try:
            pdf_doc.subset_fonts()
        except Exception:
            logging.getLogger(__name__).exception("Failed to subset fonts during PDF compression")

        if output_path:
            pdf_doc.save(output_path, garbage=4, deflate=True, clean=True)
            return b""
        else:
            return pdf_doc.tobytes(garbage=4, deflate=True, clean=True)

    def estimate_reduced_size(self) -> tuple[int, int]:
        """
        Returns (before_size_in_bytes, after_size_in_bytes) estimation
        for the Reduce File Size compression filter.
        """
        import io
        try:
            if self.is_pdf and self._pdf_doc:
                before_size = os.path.getsize(self.file_path) if (self.file_path and os.path.exists(self.file_path)) else len(self._pdf_doc.tobytes())
                clone = pymupdf.open("pdf", self._pdf_doc.tobytes())
                compressed_bytes = self.compress_pdf_document(clone)
                after_size = len(compressed_bytes)
                clone.close()
                return max(1, before_size), max(1, min(before_size, after_size))
            else:
                before_size = os.path.getsize(self.file_path) if (self.file_path and os.path.exists(self.file_path)) else 500000
                img = self._get_pil_for_page(0)
                if img:
                    buf_orig = io.BytesIO()
                    img.save(buf_orig, format="PNG")
                    orig_len = max(1, len(buf_orig.getvalue()))
                    buf_comp = io.BytesIO()
                    cimg = img.copy()
                    if cimg.mode in ("RGBA", "P"):
                        cimg = cimg.convert("RGB")
                    cimg.save(buf_comp, format="JPEG", quality=75, optimize=True)
                    after_size = max(1024, len(buf_comp.getvalue()))
                    return max(before_size, orig_len), after_size
                return before_size, max(1024, int(before_size * 0.35))
        except Exception:
            bs = os.path.getsize(self.file_path) if (self.file_path and os.path.exists(self.file_path)) else 1000000
            return bs, max(1024, int(bs * 0.35))

    def export_all_to_pdf(self, output_path: str, reduce_size: bool = False):
        """Exports the entire document (PDF or multi-image collection) to a clean PDF."""
        import io
        if self.is_pdf and self._pdf_doc:
            for p_idx, deg in self.rotations.items():
                if deg != 0 and p_idx < len(self._pdf_doc):
                    page = self._pdf_doc[p_idx]
                    page.set_rotation((page.rotation + deg) % 360)
            if reduce_size:
                clone = pymupdf.open("pdf", self._pdf_doc.tobytes())
                self.compress_pdf_document(clone, output_path)
                clone.close()
            else:
                self._pdf_doc.save(output_path)
        else:
            master = pymupdf.open()
            for idx in range(self.page_count):
                img = self._get_pil_for_page(idx)
                if not img:
                    continue
                rot = self.rotations.get(idx, 0)
                if rot != 0:
                    img = img.rotate(-rot, expand=True)
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                buf = io.BytesIO()
                quality = 75 if reduce_size else 95
                img.save(buf, format="JPEG", quality=quality)
                img_doc = pymupdf.open(stream=buf.getvalue(), filetype="jpg")
                pdf_bytes = img_doc.convert_to_pdf()
                page_pdf = pymupdf.open("pdf", pdf_bytes)
                master.insert_pdf(page_pdf)
            if reduce_size:
                self.compress_pdf_document(master, output_path)
            else:
                master.save(output_path)
            master.close()
        self.is_dirty = False

    def export_document(self, output_path: str, format_name: str = "PDF", quality: int = 95, page_idx: Optional[int] = None, reduce_size: bool = False):
        ext = os.path.splitext(output_path)[1].lower()
        target_page = self.current_page if page_idx is None else page_idx

        if self.is_pdf and self._pdf_doc:
            if ext == '.pdf':
                for p_idx, deg in self.rotations.items():
                    if deg != 0 and p_idx < len(self._pdf_doc):
                        page = self._pdf_doc[p_idx]
                        page.set_rotation((page.rotation + deg) % 360)
                if reduce_size:
                    clone = pymupdf.open("pdf", self._pdf_doc.tobytes())
                    self.compress_pdf_document(clone, output_path)
                    clone.close()
                else:
                    self._pdf_doc.save(output_path)
            else:
                pix = self.render_page(target_page, zoom=2.0)
                pix.save(output_path, quality=quality)
        else:
            img = self._get_pil_for_page(target_page)
            if not img:
                return
            rot = self.rotations.get(target_page, 0)
            if rot != 0:
                img = img.rotate(-rot, expand=True)

            if ext == '.pdf':
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                res = 72.0 if reduce_size else 150.0
                img.save(output_path, "PDF", resolution=res)
            elif ext in ['.jpg', '.jpeg']:
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                img.save(output_path, "JPEG", quality=quality)
            elif ext == '.webp':
                img.save(output_path, "WEBP", quality=quality)
            else:
                img.save(output_path, quality=quality)

        self.is_dirty = False

    def move_page(self, from_idx: int, to_idx: int) -> bool:
        """Moves a page from from_idx to to_idx (supports both PDF and image collections)."""
        if from_idx == to_idx or not (0 <= from_idx < self.page_count) or not (0 <= to_idx < self.page_count):
            return False

        if self.is_pdf and self._pdf_doc:
            try:
                target_to = -1 if (to_idx == self.page_count - 1 and from_idx < to_idx) else (to_idx + 1 if from_idx < to_idx else to_idx)
                self._pdf_doc.move_page(from_idx, target_to)
            except Exception:
                return False
        else:
            if 0 <= from_idx < len(self.image_paths) and 0 <= to_idx < len(self.image_paths):
                path = self.image_paths.pop(from_idx)
                self.image_paths.insert(to_idx, path)
            else:
                return False

        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._image_cache.clear()
        self._pdf_spans_cache.clear()
        self._page_words_cache.clear()
        self.rotations.clear()
        self._remap_dirty_pages_move(from_idx, to_idx)
        self.is_dirty = True
        self.current_page = to_idx
        self.document_changed.emit()
        self.page_changed.emit(to_idx)
        return True

    # =====================================================================
    #  FLIP — image documents only
    # =====================================================================

    def can_flip(self) -> bool:
        """Flip operations are only supported for non-PDF image documents."""
        return not self.is_pdf

    def flip_page_horizontal(self, page_idx: int) -> bool:
        """Mirror the page horizontally. Returns False for PDFs."""
        if self.is_pdf:
            return False
        img = self._get_pil_for_page(page_idx)
        if img is None:
            return False
        try:
            flipped = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        except Exception:
            return False
        self._image_cache[page_idx] = flipped
        if page_idx == self.current_page:
            self._pil_image = flipped
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._mark_page_dirty(page_idx)
        self.document_changed.emit()
        self.page_changed.emit(page_idx)
        return True

    def flip_page_vertical(self, page_idx: int) -> bool:
        """Mirror the page vertically. Returns False for PDFs."""
        if self.is_pdf:
            return False
        img = self._get_pil_for_page(page_idx)
        if img is None:
            return False
        try:
            flipped = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        except Exception:
            return False
        self._image_cache[page_idx] = flipped
        if page_idx == self.current_page:
            self._pil_image = flipped
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._mark_page_dirty(page_idx)
        self.document_changed.emit()
        self.page_changed.emit(page_idx)
        return True

    # =====================================================================
    #  CROP — image documents only
    # =====================================================================

    def crop_page(self, page_idx: int, rect: QRectF) -> bool:
        """Crop an image page to the given rectangle (image-pixel coordinates)."""
        if self.is_pdf:
            return False
        img = self._get_pil_for_page(page_idx)
        if img is None:
            return False
        x1 = max(0, int(rect.left()))
        y1 = max(0, int(rect.top()))
        x2 = min(img.width, int(rect.right()))
        y2 = min(img.height, int(rect.bottom()))
        if x2 - x1 < 2 or y2 - y1 < 2:
            return False
        try:
            cropped = img.crop((x1, y1, x2, y2))
        except Exception:
            return False
        self._image_cache[page_idx] = cropped
        if page_idx == self.current_page:
            self._pil_image = cropped
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._mark_page_dirty(page_idx)
        self.metadata["width"] = cropped.width
        self.metadata["height"] = cropped.height
        self.metadata["dimensions"] = f"{cropped.width} × {cropped.height}"
        self.document_changed.emit()
        self.page_changed.emit(page_idx)
        return True

    # =====================================================================
    #  RESIZE — image documents only
    # =====================================================================

    def resize_page(self, page_idx: int, new_width: int, new_height: int) -> bool:
        """Resize an image page. Returns False for PDFs."""
        if self.is_pdf:
            return False
        if new_width <= 0 or new_height <= 0:
            return False
        img = self._get_pil_for_page(page_idx)
        if img is None:
            return False
        try:
            resized = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
        except Exception:
            return False
        self._image_cache[page_idx] = resized
        if page_idx == self.current_page:
            self._pil_image = resized
        self._invalidate_thumbnail(page_idx)
        self._rendered_cache.remove_page(page_idx)
        self._mark_page_dirty(page_idx)
        self.metadata["width"] = new_width
        self.metadata["height"] = new_height
        self.metadata["dimensions"] = f"{new_width} × {new_height}"
        self.document_changed.emit()
        self.page_changed.emit(page_idx)
        return True

    # =====================================================================
    #  REDUCE FILE SIZE — wrapper around compress_pdf_document
    # =====================================================================

    def reduce_file_size(self, output_path: str) -> bool:
        """Save a compressed copy of the document to output_path."""
        try:
            if self.is_pdf and self._pdf_doc:
                for p_idx, deg in self.rotations.items():
                    if deg != 0 and p_idx < len(self._pdf_doc):
                        page = self._pdf_doc[p_idx]
                        page.set_rotation((page.rotation + deg) % 360)
                clone = pymupdf.open("pdf", self._pdf_doc.tobytes())
                self.compress_pdf_document(clone, output_path)
                clone.close()
                return True
            else:
                self.export_all_to_pdf(output_path, reduce_size=True)
                return True
        except Exception:
            return False

    # =====================================================================
    #  INSERT FROM CLIPBOARD — insert image as a new page
    # =====================================================================

    def insert_from_clipboard_image(self, pil_image, after_page_idx=None) -> bool:
        """Insert a PIL image from clipboard as a new page after the given index."""
        if pil_image is None:
            return False
        if after_page_idx is None:
            after_page_idx = self.current_page
        insert_at = after_page_idx + 1
        try:
            if self.is_pdf and self._pdf_doc:
                buf = io.BytesIO()
                rgb = pil_image.convert("RGB") if pil_image.mode in ("RGBA", "P") else pil_image
                rgb.save(buf, format="PNG")
                buf.seek(0)
                w, h = float(rgb.width), float(rgb.height)
                new_page = self._pdf_doc.new_page(pno=insert_at, width=w, height=h)
                new_page.insert_image(new_page.rect, stream=buf.getvalue())
                self.page_count = len(self._pdf_doc)
            else:
                tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
                tf.close()
                pil_image.save(tf.name)
                self.image_paths.insert(insert_at, tf.name)
                self.page_count = len(self.image_paths)
            new_rotations = {}
            for idx, deg in self.rotations.items():
                if idx < insert_at:
                    new_rotations[idx] = deg
                else:
                    new_rotations[idx + 1] = deg
            self.rotations = new_rotations
            self._thumbnail_cache.clear()
            self._rendered_cache.clear()
            self._image_cache.clear()
            self._remap_dirty_pages_insert(insert_at)
            self.is_dirty = True
            self.current_page = insert_at
            self.document_changed.emit()
            self.page_changed.emit(insert_at)
            return True
        except Exception:
            return False

    def insert_file(self, file_path: str, after_page_idx: int) -> bool:
        """Inserts a PDF or image into the document after the specified page index."""
        if not os.path.exists(file_path):
            return False
        if after_page_idx < 0:
            after_page_idx = -1
        elif after_page_idx >= self.page_count:
            after_page_idx = self.page_count - 1

        insert_pos = after_page_idx + 1
        inserted_count = 0

        if self.is_pdf and self._pdf_doc:
            ext = os.path.splitext(file_path)[1].lower()
            try:
                if ext == ".pdf":
                    src_pdf = pymupdf.open(file_path)
                    inserted_count = len(src_pdf)
                    self._pdf_doc.insert_pdf(src_pdf, start_at=insert_pos)
                    src_pdf.close()
                elif ext in SUPPORTED_IMAGE_EXTS:
                    img = Image.open(file_path)
                    w, h = float(img.width), float(img.height)
                    page = self._pdf_doc.new_page(pno=insert_pos, width=w, height=h)
                    page.insert_image(page.rect, filename=file_path)
                    inserted_count = 1
                else:
                    return False
                self.page_count = len(self._pdf_doc)
            except Exception:
                return False
        else:
            ext = os.path.splitext(file_path)[1].lower()
            if ext in SUPPORTED_IMAGE_EXTS:
                self.image_paths.insert(insert_pos, os.path.abspath(file_path))
                self.page_count = len(self.image_paths)
                inserted_count = 1
            elif ext == ".pdf":
                src_pdf = pymupdf.open(file_path)
                inserted_count = len(src_pdf)
                for pno in range(len(src_pdf)):
                    p = src_pdf[pno]
                    pix = p.get_pixmap(dpi=150)
                    tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
                    pix.save(tf.name)
                    tf.close()
                    self.image_paths.insert(insert_pos + pno, tf.name)
                src_pdf.close()
                self.page_count = len(self.image_paths)
            else:
                return False

        self._thumbnail_cache.clear()
        self._rendered_cache.clear()
        self._remap_dirty_pages_insert(insert_pos, inserted_count)
        self.is_dirty = True
        self.document_changed.emit()
        return True

    @classmethod
    def merge_pdfs(cls, pdf_paths: List[str], output_path: str) -> bool:
        """Merges multiple PDF files into a single destination PDF."""
        if not pdf_paths:
            return False
        try:
            merged = pymupdf.open()
            for p in pdf_paths:
                if os.path.isfile(p):
                    doc = pymupdf.open(p)
                    merged.insert_pdf(doc)
                    doc.close()
            merged.save(output_path)
            merged.close()
            return True
        except Exception:
            return False

    def split_pdf(self, output_path: str, page_indices: List[int]) -> bool:
        """Extracts specified page indices into a new standalone PDF."""
        if not self.is_pdf or not self._pdf_doc:
            return False
        try:
            split_doc = pymupdf.open()
            for p_idx in page_indices:
                if 0 <= p_idx < self.page_count:
                    split_doc.insert_pdf(self._pdf_doc, from_page=p_idx, to_page=p_idx)
            split_doc.save(output_path)
            split_doc.close()
            return True
        except Exception:
            return False

    def set_pdf_password(self, user_pw: str, owner_pw: Optional[str] = None):
        """Sets a security password to encrypt the document upon saving."""
        self._pending_user_pw = user_pw
        self._pending_owner_pw = owner_pw or user_pw
        self.is_dirty = True

    def apply_permanent_redactions(self, page_idx: Optional[int] = None) -> bool:
        """Applies pending redactions to the PDF permanently, stripping text/graphics underneath."""
        if not self.is_pdf or not self._pdf_doc:
            return False
        pages = [page_idx] if page_idx is not None else list(range(self.page_count))
        for p in pages:
            if 0 <= p < len(self._pdf_doc):
                self._pdf_doc[p].apply_redactions()
        self.is_dirty = True
        self._rendered_cache.clear()
        self._thumbnail_cache.clear()
        self.document_changed.emit()
        return True

    def _render_page_pixmap_for_save(self, page_idx: int, zoom: float = 1.0) -> QPixmap:
        """Returns an unshared copy of the rendered page so annotations do not mutate the render cache."""
        page_pix = self.render_page(page_idx, zoom=zoom)
        if page_pix.isNull():
            return QPixmap()
        return QPixmap.fromImage(page_pix.toImage().copy())

    def _render_page_to_pil(self, page_idx: int, annotations: Optional[List[Any]] = None):
        """Renders a page with its pending annotations to a PIL image at 1:1 scale."""
        if not (0 <= page_idx < self.page_count):
            return None
        page_pix = self._render_page_pixmap_for_save(page_idx)
        if page_pix.isNull():
            return None
        if annotations:
            painter = QPainter(page_pix)
            try:
                for item in annotations:
                    item.draw(painter, zoom=1.0, show_selection=False)
            finally:
                painter.end()
        from PIL import ImageQt
        return ImageQt.fromqpixmap(page_pix)

    @staticmethod
    def _save_pil_image(pil_img, output_path: str, quality: int = 95, dpi=None, exif=None) -> None:
        """Saves a PIL image using the destination extension with explicit encoder options."""
        abs_out = os.path.abspath(output_path)
        ext = os.path.splitext(abs_out)[1].lower()
        format_name = Image.registered_extensions().get(ext)
        if format_name is None:
            raise ValueError(f"Unsupported image extension: {ext or '(none)'}")

        img = pil_img
        save_kwargs = {}
        if format_name == "JPEG":
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            save_kwargs.update({"quality": quality, "optimize": True})
            if quality >= 90:
                save_kwargs["subsampling"] = 0
            if dpi:
                save_kwargs["dpi"] = dpi
            if exif:
                save_kwargs["exif"] = exif
        elif format_name == "WEBP":
            save_kwargs["quality"] = quality
        elif format_name == "PNG" and dpi:
            save_kwargs["dpi"] = dpi
        elif format_name == "TIFF" and dpi:
            save_kwargs["dpi"] = dpi
        elif format_name == "GIF" and img.mode != "P":
            img = img.convert("P", palette=Image.Palette.ADAPTIVE)

        dir_name = os.path.dirname(abs_out) or "."
        fd, tmp_path = tempfile.mkstemp(suffix=ext, dir=dir_name)
        os.close(fd)
        try:
            img.save(tmp_path, format=format_name, **save_kwargs)
            os.replace(tmp_path, abs_out)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def save_images_in_place(self, annotations_map: Dict[int, List[Any]], quality: int = 95) -> bool:
        """Saves modified image pages back to their own source files."""
        if self.is_pdf or not self.image_paths:
            if not self.file_path:
                return False
            return self.save_with_annotations(self.file_path, annotations_map)

        pages_to_save = set(self._dirty_pages)
        pages_to_save.update(
            idx for idx, items in annotations_map.items()
            if items and 0 <= idx < self.page_count
        )

        for idx in sorted(pages_to_save):
            output_path = self.page_file_path(idx)
            if not output_path:
                continue
            pil_img = self._render_page_to_pil(idx, annotations_map.get(idx))
            if pil_img is None:
                return False
            source_img = self._get_pil_for_page(idx)
            dpi = source_img.info.get("dpi") if source_img is not None else None
            exif = source_img.info.get("exif") if source_img is not None else None
            self._save_pil_image(pil_img, output_path, quality=quality, dpi=dpi, exif=exif)
            self._dirty_pages.discard(idx)
            if idx == self.current_page:
                try:
                    self.metadata["file_size"] = os.path.getsize(output_path)
                except OSError:
                    pass
                self.metadata["width"] = pil_img.width
                self.metadata["height"] = pil_img.height
                self.metadata["dimensions"] = f"{pil_img.width} × {pil_img.height}"

        self.is_dirty = False
        self.document_changed.emit()
        return True

    def save_with_annotations(
        self,
        output_path: str,
        annotations_map: Dict[int, List[Any]],
        user_pw: Optional[str] = None,
        owner_pw: Optional[str] = None,
        page_idx: Optional[int] = None,
    ) -> bool:
        """
        Saves document to output_path while baking user annotations (pen, highlighter,
        shapes, text, notes, signatures, redactions) directly into the file.
        """
        abs_out = os.path.abspath(output_path)
        ext = os.path.splitext(output_path)[1].lower()

        if self.is_pdf and self._pdf_doc:
            for p_idx, deg in self.rotations.items():
                if deg != 0 and p_idx < len(self._pdf_doc):
                    page = self._pdf_doc[p_idx]
                    page.set_rotation((page.rotation + deg) % 360)
            self.rotations.clear()

            from preview.core.annotations import AnnotationType, AnnotationItem

            for p_idx, annots in annotations_map.items():
                if 0 <= p_idx < len(self._pdf_doc):
                    page = self._pdf_doc[p_idx]
                    for item in annots:
                        itype = getattr(item, "item_type", None)
                        if not itype:
                            continue

                        def qcol_to_rgb(qc):
                            if qc and qc.isValid():
                                return (qc.red() / 255.0, qc.green() / 255.0, qc.blue() / 255.0)
                            return (0.0, 0.0, 0.0)

                        stroke_rgb = qcol_to_rgb(getattr(item, "stroke_color", None))
                        fill_qc = getattr(item, "fill_color", None)
                        has_fill = fill_qc and fill_qc.isValid() and fill_qc.alpha() > 0
                        fill_rgb = qcol_to_rgb(fill_qc) if has_fill else None
                        w = getattr(item, "stroke_width", 2.0)

                        if itype == AnnotationType.PEN:
                            if len(item.points) > 1:
                                pt_list = [(float(p.x()), float(p.y())) for p in item.points]
                                annot = page.add_ink_annot([pt_list])
                                annot.set_colors(stroke=stroke_rgb)
                                annot.set_border(width=w)
                                annot.update()

                        elif itype == AnnotationType.HIGHLIGHTER:
                            if len(item.points) > 1:
                                pt_list = [(float(p.x()), float(p.y())) for p in item.points]
                                annot = page.add_ink_annot([pt_list])
                                annot.set_colors(stroke=stroke_rgb)
                                annot.set_border(width=max(12.0, w * 3))
                                annot.set_opacity(0.4)
                                annot.update()

                        elif itype in (AnnotationType.RECTANGLE, AnnotationType.ROUNDED_RECT):
                            r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                            annot = page.add_rect_annot(r)
                            annot.set_colors(stroke=stroke_rgb, fill=fill_rgb)
                            annot.set_border(width=w)
                            annot.update()

                        elif itype == AnnotationType.ELLIPSE:
                            r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                            annot = page.add_circle_annot(r)
                            annot.set_colors(stroke=stroke_rgb, fill=fill_rgb)
                            annot.set_border(width=w)
                            annot.update()

                        elif itype in (AnnotationType.LINE, AnnotationType.ARROW):
                            if len(item.points) >= 2:
                                p1 = pymupdf.Point(item.points[0].x(), item.points[0].y())
                                p2 = pymupdf.Point(item.points[1].x(), item.points[1].y())
                                annot = page.add_line_annot(p1, p2)
                                annot.set_colors(stroke=stroke_rgb)
                                annot.set_border(width=w)
                                annot.update()

                        elif itype == AnnotationType.TEXT:
                            r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                            fsize = getattr(item, "font_size", 16)
                            annot = page.add_freetext_annot(r, item.text, fontsize=fsize, text_color=stroke_rgb, fill_color=fill_rgb)
                            annot.update()

                        elif itype == AnnotationType.NOTE:
                            pt = pymupdf.Point(item.rect.left(), item.rect.top())
                            annot = page.add_text_annot(pt, item.text)
                            annot.update()

                        elif itype == AnnotationType.REDACT:
                            r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                            page.add_redact_annot(r, fill=(0, 0, 0))
                            page.apply_redactions()

                        elif itype == AnnotationType.LOUPE:
                            r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                            if r.width > 0 and r.height > 0:
                                scale = 2.0
                                pix = QPixmap(int(r.width * scale), int(r.height * scale))
                                pix.fill(Qt.GlobalColor.transparent)
                                page_sub = page.get_pixmap(clip=r, matrix=pymupdf.Matrix(scale, scale), alpha=False)
                                sub_qimg = QImage(page_sub.samples, page_sub.width, page_sub.height, page_sub.stride, QImage.Format.Format_RGB888)
                                sub_pix = QPixmap.fromImage(sub_qimg)
                                p = QPainter(pix)
                                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                                offset_item = AnnotationItem(AnnotationType.LOUPE)
                                offset_item.rect = QRectF(0, 0, r.width, r.height)
                                offset_item.magnification = getattr(item, "magnification", 2.0)
                                offset_item.stroke_color = getattr(item, "stroke_color", QColor("#007aff"))
                                offset_item.stroke_width = getattr(item, "stroke_width", 2.5)
                                offset_item.draw(p, zoom=scale, page_pixmap=sub_pix, show_selection=False)
                                p.end()
                                buf = QBuffer()
                                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                                pix.save(buf, "PNG")
                                page.insert_image(r, stream=buf.data().data())
                                buf.close()

                        elif itype == AnnotationType.CALLOUT:
                            bounds = item.get_bounds()
                            r = pymupdf.Rect(bounds.left(), bounds.top(), bounds.right(), bounds.bottom())
                            if r.width > 0 and r.height > 0:
                                scale = 2.0
                                pix = QPixmap(int(r.width * scale), int(r.height * scale))
                                pix.fill(Qt.GlobalColor.transparent)
                                p = QPainter(pix)
                                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                                p.translate(-bounds.left() * scale, -bounds.top() * scale)
                                item.draw(p, zoom=scale, show_selection=False)
                                p.end()
                                buf = QBuffer()
                                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                                pix.save(buf, "PNG")
                                page.insert_image(r, stream=buf.data().data())
                                buf.close()

                        elif itype == AnnotationType.SIGNATURE:
                            if len(item.points) > 1 or item.rect.isValid():
                                r = pymupdf.Rect(item.rect.left(), item.rect.top(), item.rect.right(), item.rect.bottom())
                                if r.width > 0 and r.height > 0:
                                    pix = QPixmap(int(r.width * 2), int(r.height * 2))
                                    pix.fill(Qt.GlobalColor.transparent)
                                    p = QPainter(pix)
                                    p.setRenderHint(QPainter.RenderHint.Antialiasing)
                                    pen = QPen(item.stroke_color, item.stroke_width * 2)
                                    p.setPen(pen)
                                    for i in range(1, len(item.points)):
                                        p1 = (item.points[i-1] - item.rect.topLeft()) * 2
                                        p2 = (item.points[i] - item.rect.topLeft()) * 2
                                        p.drawLine(p1, p2)
                                    p.end()
                                    buf = QBuffer()
                                    buf.open(QIODevice.OpenModeFlag.WriteOnly)
                                    pix.save(buf, "PNG")
                                    page.insert_image(r, stream=buf.data().data())
                                    buf.close()

            is_same_file = (self.file_path and os.path.abspath(self.file_path) == abs_out)
            save_kwargs: Dict[str, Any] = {"deflate": True}
            pw = user_pw or getattr(self, "_pending_user_pw", None)
            if pw:
                save_kwargs["encryption"] = pymupdf.PDF_ENCRYPT_AES_256
                save_kwargs["user_pw"] = pw
                save_kwargs["owner_pw"] = owner_pw or pw

            if is_same_file:
                dir_name = os.path.dirname(abs_out)
                with tempfile.NamedTemporaryFile(suffix=".pdf", dir=dir_name, delete=False) as tf:
                    tmp_name = tf.name
                self._pdf_doc.save(tmp_name, **save_kwargs)
                self._pdf_doc.close()
                shutil.move(tmp_name, abs_out)
                self._pdf_doc = pymupdf.open(abs_out)
            else:
                self._pdf_doc.save(abs_out, **save_kwargs)

            self.file_path = abs_out
            self.file_name = os.path.basename(abs_out)
            self.is_dirty = False
            self._thumbnail_cache.clear()
            self._rendered_cache.clear()
            self.document_changed.emit()
            return True

        else:
            if ext == ".pdf":
                master = pymupdf.open()
                for idx in range(self.page_count):
                    page_pix = self._render_page_pixmap_for_save(idx, zoom=2.0)
                    annot_painter = QPainter(page_pix)
                    if idx in annotations_map:
                        for item in annotations_map[idx]:
                            item.draw(annot_painter, zoom=2.0, show_selection=False)
                    annot_painter.end()

                    buf = QBuffer()
                    buf.open(QIODevice.OpenModeFlag.WriteOnly)
                    page_pix.save(buf, "PNG")
                    img_doc = pymupdf.open(stream=buf.data().data(), filetype="png")
                    pdf_bytes = img_doc.convert_to_pdf()
                    p_pdf = pymupdf.open("pdf", pdf_bytes)
                    master.insert_pdf(p_pdf)
                    buf.close()
                master.save(abs_out)
                master.close()
                self._thumbnail_cache.clear()
                self._rendered_cache.clear()
                self.document_changed.emit()
                return True

            idx = page_idx if page_idx is not None else self.current_page
            pil_img = self._render_page_to_pil(idx, annotations_map.get(idx))
            if pil_img is None:
                return False
            source_img = self._get_pil_for_page(idx)
            dpi = source_img.info.get("dpi") if source_img is not None else None
            exif = source_img.info.get("exif") if source_img is not None else None
            self._save_pil_image(pil_img, abs_out, quality=95, dpi=dpi, exif=exif)

            source_path = self.page_file_path(idx)
            if source_path and os.path.abspath(source_path) != abs_out and 0 <= idx < len(self.image_paths):
                self.image_paths[idx] = abs_out
                if len(self.image_paths) == 1:
                    self.file_path = abs_out
                    self.file_name = os.path.basename(abs_out)
            self._dirty_pages.discard(idx)
            if idx == self.current_page:
                try:
                    self.metadata["file_size"] = os.path.getsize(abs_out)
                except OSError:
                    pass
                self.metadata["width"] = pil_img.width
                self.metadata["height"] = pil_img.height
                self.metadata["dimensions"] = f"{pil_img.width} × {pil_img.height}"

            self.is_dirty = bool(self._dirty_pages)
            self._thumbnail_cache.clear()
            self._rendered_cache.clear()
            self.document_changed.emit()
            return True
