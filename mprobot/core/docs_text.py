"""Download lot attachments and extract their text (docx, xlsx, pdf) under hard limits.

Limits per file: `max_bytes` on the wire (20 MB by default via settings), one `timeout` budget covering
download and extraction (60 s), a PDF page cap, an xlsx row cap, a character cap, and a zip guard
(entry count and declared uncompressed size) before docx/xlsx are opened. Files go to a private temp
directory named by index (never by the untrusted document name) and are deleted afterwards.

Only hosts on the caller's exact-host allowlist are fetched (http/https): a foreign or missing allowlist
gives `error="off_allowlist"` without any request, and a client hook that still refuses the URL is caught
the same way. `total_timeout` caps the wall time of the whole lot (later documents get `lot_budget`).

A failure never raises: the `DocText` carries `error` and empty text, so the lot stays reviewable.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mprobot.sources.base import RateLimitError, TransportError
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_download_capped

DEFAULT_MAX_DOCS = 5
DEFAULT_MAX_PAGES = 30
DEFAULT_MAX_CHARS = 40_000
DEFAULT_MAX_UNZIPPED = 100 * 1024 * 1024
DEFAULT_TOTAL_TIMEOUT = 60.0
_MAX_ZIP_ENTRIES = 5000
_MAX_SHEET_ROWS = 5000


@dataclass(frozen=True)
class DocText:
    index: int  # position in lots.docs
    name: str
    url: str
    kind: str | None  # docx | xlsx | pdf | None (unknown/unsupported)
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
    pass


class _UnsafeArchive(Exception):
    pass


def _sniff(path: Path, max_unzipped: int) -> str:
    with path.open("rb") as handle:
        head = handle.read(8)
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                if len(infos) > _MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > max_unzipped:
                    raise _UnsafeArchive
                names = {i.filename for i in infos}
        except zipfile.BadZipFile as exc:
            raise _Unsupported from exc
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
    raise _Unsupported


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


def _docx(path: Path, out: _Collector) -> None:
    import docx

    document = docx.Document(str(path))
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


def _xlsx(path: Path, out: _Collector) -> bool:
    import openpyxl

    with path.open("rb") as handle:  # a handle: openpyxl rejects the neutral .bin suffix of a path
        wb = openpyxl.load_workbook(handle, read_only=True, data_only=True)
        try:
            return _sheets(wb, out)
        finally:
            wb.close()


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


def _pdf(path: Path, out: _Collector, max_pages: int) -> tuple[int, bool]:
    from pypdf import PdfReader

    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    total = len(reader.pages)
    read = 0
    for page in reader.pages[:max_pages]:
        read += 1
        if not out.add(page.extract_text() or ""):
            return read, True
    return read, total > max_pages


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
    else:
        pages, truncated = _pdf(path, out, max_pages)
    return kind, out.text(), pages, truncated or out.full


def _doc_value(doc: Any, name: str) -> Any:
    return doc.get(name) if isinstance(doc, Mapping) else getattr(doc, name, None)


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
                result = await retrying_download_capped(client, url, dest, max_bytes=max_bytes, limiter=limiter,
                                                        attempts=2, budget_remaining=left)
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
        except _Unsupported:
            return fail("unsupported", size_bytes=result.written)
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
    """Text of the first `max_docs` attachments (`docs`: mappings or DocRef with name + url), one at a time.

    `allowlist`: exact lowercase hosts that may be fetched; empty = nothing is fetched. `timeout` is per
    document, `total_timeout` for the whole call."""
    hosts = frozenset(h.lower() for h in allowlist)
    deadline = time.monotonic() + total_timeout
    out: list[DocText] = []
    with tempfile.TemporaryDirectory(prefix="mprobot-docs-", dir=tmp_root) as tmp:
        workdir = Path(tmp)
        for index, doc in enumerate(list(docs)[:max_docs]):
            name = str(_doc_value(doc, "name") or f"документ {index + 1}")[:300]
            url = str(_doc_value(doc, "url") or "")
            left = deadline - time.monotonic()
            if left <= 0:
                out.append(DocText(index=index, name=name, url=url, kind=None, text="", error="lot_budget"))
                continue
            out.append(await _one(client, index, name, url, workdir, max_bytes=max_bytes,
                                  timeout=min(timeout, left), max_pages=max_pages, max_chars=max_chars,
                                  max_unzipped_bytes=max_unzipped_bytes, limiter=limiter, allowlist=hosts))
    return out
