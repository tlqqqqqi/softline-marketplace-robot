"""Download lot attachments and extract their text (docx, xlsx, pdf, and those inside a zip) under hard limits.

Limits per file: `max_bytes` on the wire (20 MB by default via settings), one `timeout` budget covering
download and extraction (60 s), a PDF page cap, an xlsx row cap, a character cap, and a zip guard
(entry count and declared uncompressed size) before docx/xlsx are opened. Files go to a private temp
directory named by index (never by the untrusted document name) and are deleted afterwards; zip entries
are read into memory (each capped by `max_unzipped_bytes`, the archive's total too) and never written
out, so an entry name cannot escape anywhere (it is only a label in the text).

Only hosts on the caller's exact-host allowlist are fetched (http/https): a foreign or missing allowlist
gives `error="off_allowlist"` without any request, and a client hook that still refuses the URL is caught
the same way. A redirect (absolute or relative Location) is followed up to `_MAX_REDIRECTS` hops, only to
an allowlisted host and never https -> http. `total_timeout` caps the wall time of the whole lot (later
documents get `lot_budget`).

Order: documents are read by name relevance (contract and ТЗ first, НМЦ justification and protocols last),
so the `max_docs` cap keeps the ones that decide C1-C3; signature files and images are skipped without a
request and do not count toward the cap. The output is in `lots.docs` order (`index`).
Unsupported formats are named in `kind` (doc, xls, rar, 7z, image, zip with nothing readable inside).

A failure never raises: the `DocText` carries `error` and empty text, so the lot stays reviewable.
"""

from __future__ import annotations

import asyncio
import io
import re
import tempfile
import time
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import urlsplit

import httpx

from mprobot.sources.base import RateLimitError, TransportError
from mprobot.sources.http import RateLimiter, RedirectError, SourceHttpClient, retrying_download_capped

DEFAULT_MAX_DOCS = 5
DEFAULT_MAX_PAGES = 30
DEFAULT_MAX_CHARS = 40_000
DEFAULT_MAX_UNZIPPED = 100 * 1024 * 1024
# a lot's documents come one at a time at the platform's polite rate; 60 s left 2+ slow files as lot_budget
DEFAULT_TOTAL_TIMEOUT = 180.0
_MAX_ZIP_ENTRIES = 5000
_MAX_ARCHIVE_FILES = 20  # entries of a plain zip that are opened
_MAX_SHEET_ROWS = 5000
_MAX_REDIRECTS = 3

# skipped by name, no request: detached signatures and pictures never carry the terms
_SKIP_SUFFIXES = {".sig": "signature", ".p7s": "signature", ".sgn": "signature", ".jpg": "image",
                  ".jpeg": "image", ".png": "image", ".gif": "image", ".bmp": "image", ".tif": "image",
                  ".tiff": "image", ".exe": "binary"}
_FIRST = re.compile(r"контракт|договор|техническ|\bтз\b|задани|спецификац|описани[ея] объекта", re.I)
_SECOND = re.compile(r"извещ|документац|услови|требовани", re.I)
_LAST = re.compile(r"обоснован|\bнмц|расч[её]т|протокол|разъяснен|запрос", re.I)

ERROR_LABELS = {
    "unsupported": "формат не поддерживается",
    "unsafe_archive": "архив отклонён",
    "no_text": "пусто",
    "off_allowlist": "ссылка вне площадки",
    "bad_url": "ссылка некорректна",
}


def doc_error_label(error: str | None) -> str | None:
    """Short Russian label of a `DocText.error` for the manager (None = read fine)."""
    if not error:
        return None
    if error in ERROR_LABELS:
        return ERROR_LABELS[error]
    if error.startswith("extract"):
        return "не прочитался"
    return "не скачался"  # download:, timeout, lot_budget


@dataclass(frozen=True)
class DocText:
    index: int  # position in lots.docs
    name: str
    url: str
    kind: str | None  # docx | xlsx | pdf | zip | doc | xls | rar | 7z | image | signature | None (unknown)
    text: str
    pages: int | None = None  # pdf: pages read
    truncated: bool = False
    # bad_url | off_allowlist | timeout | lot_budget | unsupported | unsafe_archive | no_text | download: | extract:
    error: str | None = None
    size_bytes: int | None = None

    def ref(self) -> dict:
        """Source reference for analyses/evidence (no text)."""
        return {"index": self.index, "name": self.name, "url": self.url, "kind": self.kind, "pages": self.pages,
                "truncated": self.truncated, "error": self.error, "size_bytes": self.size_bytes}


class _Unsupported(Exception):
    def __init__(self, kind: str | None = None) -> None:
        super().__init__(kind)
        self.kind = kind


class _UnsafeArchive(Exception):
    pass


Source = Path | IO[bytes]


def _head(src: Source, n: int = 8) -> bytes:
    if isinstance(src, Path):
        with src.open("rb") as handle:
            return handle.read(n)
    src.seek(0)
    head = src.read(n)
    src.seek(0)
    return head


def _ole_kind(src: Source) -> str:
    """doc or xls for an OLE2 compound file: by the stream names in its directory (UTF-16LE)."""
    if isinstance(src, Path):
        with src.open("rb") as handle:
            data = handle.read(2 * 1024 * 1024)
    else:
        src.seek(0)
        data = src.read(2 * 1024 * 1024)
        src.seek(0)
    if "Workbook".encode("utf-16-le") in data or "Book".encode("utf-16-le") in data:
        return "xls"
    return "doc"


def _sniff(src: Source, max_unzipped: int) -> str:
    """pdf | docx | xlsx | zip; raises _Unsupported(kind) / _UnsafeArchive."""
    head = _head(src)
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(src) as zf:
                infos = zf.infolist()
                if len(infos) > _MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > max_unzipped:
                    raise _UnsafeArchive
                names = {i.filename for i in infos}
        except zipfile.BadZipFile as exc:
            raise _Unsupported("zip") from exc
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        raise _Unsupported(_ole_kind(src))
    if head.startswith(b"Rar!"):
        raise _Unsupported("rar")
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        raise _Unsupported("7z")
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"II*\x00", b"MM\x00*", b"BM")):
        raise _Unsupported("image")
    if head.startswith(b"{\\rtf"):
        raise _Unsupported("rtf")
    raise _Unsupported(None)


class _Collector:
    def __init__(self, max_chars: int) -> None:
        self.parts: list[str] = []
        self.size = 0
        self.max_chars = max_chars
        self.full = False

    def add(self, text: str) -> bool:
        """False once the cap is reached."""
        text = text.strip()
        if not text:
            return not self.full
        if self.size + len(text) + 1 > self.max_chars:
            room = self.max_chars - self.size - 1
            if room > 0:
                self.parts.append(text[:room])
            self.full = True
            return False
        self.parts.append(text)
        self.size += len(text) + 1
        return True

    def text(self) -> str:
        return "\n".join(self.parts)[: self.max_chars]


def _docx(src: Source, out: _Collector) -> None:
    import docx

    document = docx.Document(str(src) if isinstance(src, Path) else src)
    for paragraph in document.paragraphs:
        if not out.add(paragraph.text):
            return
    for table in document.tables:
        for row in table.rows:
            cells: list[str] = []
            for cell in row.cells:
                value = cell.text.strip()
                if value and (not cells or cells[-1] != value):  # merged cells repeat their text
                    cells.append(value)
            if not out.add(" | ".join(cells)):
                return


def _xlsx(src: Source, out: _Collector) -> bool:
    import openpyxl

    def load(handle: IO[bytes]) -> bool:
        wb = openpyxl.load_workbook(handle, read_only=True, data_only=True)
        try:
            return _sheets(wb, out)
        finally:
            wb.close()

    if isinstance(src, Path):
        with src.open("rb") as handle:  # a handle: openpyxl rejects the neutral .bin suffix of a path
            return load(handle)
    return load(src)


def _sheets(wb: Any, out: _Collector) -> bool:
    truncated = False
    for ws in wb.worksheets:
        if not out.add(f"[{ws.title}]"):
            return True
        for number, row in enumerate(ws.iter_rows(values_only=True)):
            if number >= _MAX_SHEET_ROWS:
                truncated = True
                break
            line = " | ".join(str(v).strip() for v in row if v is not None and str(v).strip())
            if not out.add(line):
                return True
    return truncated


def _pdf(src: Source, out: _Collector, max_pages: int) -> tuple[int, bool]:
    from pypdf import PdfReader

    reader = PdfReader(str(src) if isinstance(src, Path) else src, strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    total = len(reader.pages)
    read = 0
    for page in reader.pages[:max_pages]:
        read += 1
        if not out.add(page.extract_text() or ""):
            return read, True
    return read, total > max_pages


def _entry_label(filename: str) -> str:
    """Base name of a zip entry, only ever used as a text label (never as a path)."""
    name = PurePosixPath(filename.replace("\\", "/")).name
    return "".join(ch for ch in name if ch.isprintable())[:200] or "файл"


def _archive(path: Path, out: _Collector, max_pages: int, max_unzipped: int) -> tuple[int | None, bool]:
    """Texts of the pdf/docx/xlsx entries of a plain zip, read in memory. (pages, truncated)."""
    pages: int | None = None
    truncated = False
    read_any = False
    used = 0
    with zipfile.ZipFile(path) as zf:
        files = [i for i in zf.infolist() if not i.is_dir()]
        for info in files[:_MAX_ARCHIVE_FILES]:
            if info.flag_bits & 0x1:  # encrypted entry
                continue
            with zf.open(info) as handle:
                data = handle.read(max_unzipped - used + 1)  # the declared size may lie
            used += len(data)
            if used > max_unzipped:
                raise _UnsafeArchive
            buf = io.BytesIO(data)
            try:
                kind = _sniff(buf, max_unzipped)
            except _Unsupported:
                continue
            if kind == "zip":  # no nested archives
                continue
            if not out.add(f"[{_entry_label(info.filename)}]"):
                return pages, True
            try:
                if kind == "docx":
                    _docx(buf, out)
                elif kind == "xlsx":
                    truncated = _xlsx(buf, out) or truncated
                else:
                    n, cut = _pdf(buf, out, max_pages)
                    pages = (pages or 0) + n
                    truncated = truncated or cut
            except Exception:  # noqa: BLE001 - one broken entry does not lose the rest of the archive
                continue
            read_any = True
            if out.full:
                return pages, True
        if len(files) > _MAX_ARCHIVE_FILES:
            truncated = True
    if not read_any:
        raise _Unsupported("zip")
    return pages, truncated


def extract_text(path: Path, *, max_pages: int = DEFAULT_MAX_PAGES, max_chars: int = DEFAULT_MAX_CHARS,
                 max_unzipped_bytes: int = DEFAULT_MAX_UNZIPPED) -> tuple[str, str, int | None, bool]:
    """(kind, text, pages, truncated). Raises _Unsupported / _UnsafeArchive / parser errors."""
    kind = _sniff(path, max_unzipped_bytes)
    out = _Collector(max_chars)
    pages: int | None = None
    truncated = False
    if kind == "docx":
        _docx(path, out)
    elif kind == "xlsx":
        truncated = _xlsx(path, out)
    elif kind == "zip":
        pages, truncated = _archive(path, out, max_pages, max_unzipped_bytes)
    else:
        pages, truncated = _pdf(path, out, max_pages)
    return kind, out.text(), pages, truncated or out.full


def _doc_value(doc: Any, name: str) -> Any:
    return doc.get(name) if isinstance(doc, Mapping) else getattr(doc, name, None)


def _redirect_target(current: str, location: str | None, allowlist: frozenset[str]) -> str | None:
    """The absolute next URL when it stays on an allowlisted host (no https -> http), else None."""
    if not location:
        return None
    try:
        nxt = httpx.URL(current).join(location)
    except (httpx.InvalidURL, ValueError):
        return None
    if nxt.scheme not in ("http", "https") or (urlsplit(current).scheme == "https" and nxt.scheme != "https"):
        return None
    if not nxt.host or nxt.host.lower() not in allowlist:
        return None
    return str(nxt)


def _skip_kind(name: str) -> str | None:
    lowered = name.strip().lower()
    for suffix, kind in _SKIP_SUFFIXES.items():
        if lowered.endswith(suffix):
            return kind
    return None


def _rank(name: str) -> int:
    if _FIRST.search(name):
        return 0
    if _LAST.search(name):
        return 3
    if _SECOND.search(name):
        return 1
    return 2


async def _one(client: SourceHttpClient, index: int, name: str, url: str, workdir: Path, *, max_bytes: int,
               timeout: float, max_pages: int, max_chars: int, max_unzipped_bytes: int,
               limiter: RateLimiter | None, allowlist: frozenset[str]) -> DocText:
    def fail(error: str, **kw: Any) -> DocText:
        return DocText(index=index, name=name, url=url, kind=kw.pop("kind", None), text="", error=error, **kw)

    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return fail("bad_url")
    if parts.scheme not in ("http", "https") or not host:
        return fail("bad_url")
    if host.lower() not in allowlist:
        return fail("off_allowlist")
    dest = workdir / f"{index}.bin"
    deadline = time.monotonic() + timeout

    def left() -> float:
        return deadline - time.monotonic()

    try:
        try:
            async with asyncio.timeout(timeout):
                target = url
                for hop in range(_MAX_REDIRECTS + 1):
                    try:
                        result = await retrying_download_capped(client, target, dest, max_bytes=max_bytes,
                                                                limiter=limiter, attempts=2, budget_remaining=left)
                        break
                    except RedirectError as exc:
                        if hop == _MAX_REDIRECTS:
                            return fail("download: too many redirects")
                        if not exc.location:
                            return fail("download: redirect without Location")
                        nxt = _redirect_target(target, exc.location, allowlist)
                        if nxt is None:
                            return fail("off_allowlist")
                        target = nxt
        except TimeoutError:
            return fail("timeout")
        except RuntimeError as exc:  # the client's fail-closed allowlist hook (e.g. a redirect off the list)
            if "fail-closed" in str(exc):
                return fail("off_allowlist")
            return fail(f"download: {type(exc).__name__}")
        except (TransportError, RateLimitError) as exc:
            if left() <= 0:
                return fail("timeout")
            return fail(f"download: {str(exc)[:200]}")
        try:
            kind, text, pages, truncated = await asyncio.wait_for(
                asyncio.to_thread(extract_text, dest, max_pages=max_pages, max_chars=max_chars,
                                  max_unzipped_bytes=max_unzipped_bytes),
                timeout=max(left(), 0.01),
            )
        except TimeoutError:
            return fail("timeout", size_bytes=result.written)
        except _Unsupported as exc:
            return fail("unsupported", kind=exc.kind, size_bytes=result.written)
        except _UnsafeArchive:
            return fail("unsafe_archive", size_bytes=result.written)
        except Exception as exc:  # noqa: BLE001 - a broken attachment never stops the lot
            return fail(f"extract: {type(exc).__name__}", size_bytes=result.written)
        if not text.strip():
            return fail("no_text", kind=kind, pages=pages, size_bytes=result.written)
        return DocText(index=index, name=name, url=url, kind=kind, text=text, pages=pages, truncated=truncated,
                       size_bytes=result.written)
    finally:
        dest.unlink(missing_ok=True)


async def fetch_doc_texts(
    client: SourceHttpClient,
    docs: Sequence[Any],
    *,
    max_bytes: int,
    timeout: float,
    allowlist: frozenset[str] | set[str],
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
    max_docs: int = DEFAULT_MAX_DOCS,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_unzipped_bytes: int = DEFAULT_MAX_UNZIPPED,
    limiter: RateLimiter | None = None,
    tmp_root: Path | None = None,
) -> list[DocText]:
    """Text of up to `max_docs` attachments (`docs`: mappings or DocRef with name + url), one at a time,
    the most relevant names first; skipped signatures/images are listed too. Output in `lots.docs` order.

    `allowlist`: exact lowercase hosts that may be fetched; empty = nothing is fetched. `timeout` is per
    document, `total_timeout` for the whole call."""
    hosts = frozenset(h.lower() for h in allowlist)
    deadline = time.monotonic() + total_timeout
    entries = []
    for index, doc in enumerate(list(docs)):
        name = str(_doc_value(doc, "name") or f"документ {index + 1}")[:300]
        entries.append((index, name, str(_doc_value(doc, "url") or "")))
    entries.sort(key=lambda e: (_skip_kind(e[1]) is not None, _rank(e[1]), e[0]))
    out: list[DocText] = []
    fetched = skipped = 0
    with tempfile.TemporaryDirectory(prefix="mprobot-docs-", dir=tmp_root) as tmp:
        workdir = Path(tmp)
        for index, name, url in entries:
            skip = _skip_kind(name)
            if skip is not None:  # listed (for the manager) but never fetched and not counted
                if skipped < max_docs:
                    skipped += 1
                    out.append(DocText(index=index, name=name, url=url, kind=skip, text="", error="unsupported"))
                continue
            if fetched >= max_docs:
                continue
            fetched += 1
            left = deadline - time.monotonic()
            if left <= 0:
                out.append(DocText(index=index, name=name, url=url, kind=None, text="", error="lot_budget"))
                continue
            out.append(await _one(client, index, name, url, workdir, max_bytes=max_bytes,
                                  timeout=min(timeout, left), max_pages=max_pages, max_chars=max_chars,
                                  max_unzipped_bytes=max_unzipped_bytes, limiter=limiter, allowlist=hosts))
    return sorted(out, key=lambda t: t.index)
