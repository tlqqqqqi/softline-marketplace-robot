"""Attachment download + text extraction: formats, limits, unsafe input, temp cleanup. respx only."""

import asyncio
import io
import zipfile

import docx
import httpx
import openpyxl
import respx

from mprobot.core.docs_text import fetch_doc_texts

BASE = "https://files.example.ru"


def _docx_bytes() -> bytes:
    document = docx.Document()
    document.add_paragraph("Оплата в течение 15 рабочих дней с даты подписания акта.")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Срок поставки"
    table.rows[0].cells[1].text = "10 рабочих дней"
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Спецификация"
    ws.append(["Наименование", "Кол-во"])
    ws.append(["Kaspersky Endpoint Security", 40])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pdf_bytes(pages: list[str]) -> bytes:
    """Minimal valid PDF, one Helvetica text line per page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream.decode()}\nendstream")
        content_no = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_no} 0 R "
                       "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{body}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _docs(*names):
    return [{"name": name, "url": f"{BASE}/{i}"} for i, name in enumerate(names)]


async def _fetch(docs, tmp_path, **kw):
    kw.setdefault("max_bytes", 1_000_000)
    kw.setdefault("timeout", 5.0)
    kw.setdefault("allowlist", frozenset({"files.example.ru"}))
    async with httpx.AsyncClient() as client:
        return await fetch_doc_texts(client, docs, tmp_root=tmp_path, **kw)


@respx.mock
async def test_docx_xlsx_pdf_text_with_source_refs(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=_docx_bytes())
    respx.get(f"{BASE}/1").respond(200, content=_xlsx_bytes())
    respx.get(f"{BASE}/2").respond(200, content=_pdf_bytes(["Payment within 30 days"]))
    texts = await _fetch(_docs("Договор.docx", "Спецификация.xlsx", "ТЗ.pdf"), tmp_path)
    assert [t.kind for t in texts] == ["docx", "xlsx", "pdf"], [t.error for t in texts]
    assert all(t.error is None for t in texts)
    assert "15 рабочих дней" in texts[0].text and "10 рабочих дней" in texts[0].text
    assert "Kaspersky Endpoint Security" in texts[1].text and "40" in texts[1].text
    assert "Payment within 30 days" in texts[2].text and texts[2].pages == 1
    assert [(t.index, t.name, t.url) for t in texts] == [(0, "Договор.docx", f"{BASE}/0"),
                                                         (1, "Спецификация.xlsx", f"{BASE}/1"),
                                                         (2, "ТЗ.pdf", f"{BASE}/2")]
    assert list(tmp_path.iterdir()) == []  # temp files removed


@respx.mock
async def test_pdf_page_cap_marks_truncated(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=_pdf_bytes(["page one", "page two", "page three"]))
    [t] = await _fetch(_docs("big.pdf"), tmp_path, max_pages=2)
    assert "page two" in t.text and "page three" not in t.text and t.truncated


@respx.mock
async def test_char_cap_marks_truncated(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=_docx_bytes())
    [t] = await _fetch(_docs("d.docx"), tmp_path, max_chars=20)
    assert len(t.text) <= 20 and t.truncated


@respx.mock
async def test_oversized_file_is_refused(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=b"%PDF" + b"0" * 5000)
    [t] = await _fetch(_docs("huge.pdf"), tmp_path, max_bytes=1000)
    assert t.text == "" and t.error.startswith("download")
    assert list(tmp_path.iterdir()) == []


@respx.mock
async def test_unsupported_and_broken_files_report_errors(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=b"\xd0\xcf\x11\xe0 old binary .doc")
    respx.get(f"{BASE}/1").respond(200, content=b"%PDF-1.4 garbage")
    respx.get(f"{BASE}/2").respond(404)
    texts = await _fetch(_docs("old.doc", "broken.pdf", "gone.pdf"), tmp_path)
    assert texts[0].error == "unsupported" and texts[0].text == ""
    assert texts[1].error.startswith("extract") and texts[1].text == ""
    assert texts[2].error.startswith("download")


@respx.mock
async def test_zip_bomb_is_refused_before_parsing(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", b"\0" * 30_000_000)  # compresses to a few KB
    respx.get(f"{BASE}/0").respond(200, content=buf.getvalue())
    [t] = await _fetch(_docs("bomb.docx"), tmp_path, max_unzipped_bytes=10_000_000)
    assert t.error == "unsafe_archive" and t.text == ""


async def test_non_http_url_is_not_fetched(tmp_path):
    with respx.mock(assert_all_called=False):
        [t] = await _fetch([{"name": "x", "url": "file:///etc/passwd"}], tmp_path)
    assert t.error == "bad_url"


@respx.mock
async def test_slow_download_times_out(tmp_path):
    async def slow(request):
        await asyncio.sleep(2)
        return httpx.Response(200, content=_docx_bytes())

    respx.get(f"{BASE}/0").mock(side_effect=slow)
    [t] = await _fetch(_docs("slow.docx"), tmp_path, timeout=0.2)
    assert t.error == "timeout" and t.text == ""


@respx.mock
async def test_doc_count_cap(tmp_path):
    for i in range(4):
        respx.get(f"{BASE}/{i}").respond(200, content=_docx_bytes())
    texts = await _fetch(_docs("a", "b", "c", "d"), tmp_path, max_docs=2)
    assert [t.index for t in texts] == [0, 1]


async def test_malformed_url_is_a_per_document_error(tmp_path):
    with respx.mock(assert_all_called=False):
        [t] = await _fetch([{"name": "x", "url": "https://[broken"}], tmp_path)
    assert t.error == "bad_url"


async def test_foreign_host_is_not_fetched_and_recorded_off_allowlist(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r".*")
        texts = await _fetch([{"name": "x", "url": "https://evil.example.com/a.docx"},
                              {"name": "y", "url": "https://FILES.example.ru.evil.com/b"}], tmp_path)
    assert not route.called
    assert [t.error for t in texts] == ["off_allowlist", "off_allowlist"]


async def test_empty_allowlist_fetches_nothing(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r".*")
        [t] = await _fetch(_docs("a.docx"), tmp_path, allowlist=frozenset())
    assert not route.called and t.error == "off_allowlist"


async def test_client_allowlist_refusal_is_a_per_document_error(tmp_path):
    from mprobot.sources.http import make_direct_client

    client = make_direct_client(frozenset({"other.example.ru"}))  # the client's own hook refuses files.example.ru
    try:
        with respx.mock(assert_all_called=False):
            [t] = await fetch_doc_texts(client, _docs("a.docx"), max_bytes=1_000_000, timeout=5.0,
                                        allowlist=frozenset({"files.example.ru"}), tmp_root=tmp_path)
    finally:
        await client.aclose()
    assert t.error == "off_allowlist" and t.text == ""


@respx.mock
async def test_lot_wall_time_budget_skips_remaining_documents(tmp_path):
    async def slow(request):
        await asyncio.sleep(0.4)
        return httpx.Response(200, content=_docx_bytes())

    for i in range(3):
        respx.get(f"{BASE}/{i}").mock(side_effect=slow)
    texts = await _fetch(_docs("a", "b", "c"), tmp_path, timeout=5.0, total_timeout=0.3)
    assert texts[0].error == "timeout"  # the per-document budget is clipped to what the lot has left
    assert [t.error for t in texts[1:]] == ["lot_budget", "lot_budget"]
