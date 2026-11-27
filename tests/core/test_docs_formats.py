"""Attachment downloader: same-host redirects, zip archives, format detection, document order. respx only."""

import io
import zipfile

import httpx
import respx

from mprobot.core.docs_text import doc_error_label, fetch_doc_texts
from tests.core.test_docs_text import _docx_bytes, _pdf_bytes

BASE = "https://bidzaar.com"
ALLOW = frozenset({"bidzaar.com"})


async def _fetch(docs, tmp_path, **kw):
    kw.setdefault("max_bytes", 1_000_000)
    kw.setdefault("timeout", 5.0)
    kw.setdefault("allowlist", ALLOW)
    async with httpx.AsyncClient() as client:
        return await fetch_doc_texts(client, docs, tmp_root=tmp_path, **kw)


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@respx.mock
async def test_relative_same_host_redirect_is_followed(tmp_path):
    url = f"{BASE}/api/filestorage/files/download/abc"
    respx.get(url).respond(302, headers={"Location": "./abc/%D0%A2%D0%97.docx"})
    respx.get(f"{url}/%D0%A2%D0%97.docx").respond(200, content=_docx_bytes())
    [t] = await _fetch([{"name": "ТЗ.docx", "url": url}], tmp_path)
    assert t.error is None and t.kind == "docx" and "15 рабочих дней" in t.text
    assert t.url == url  # the reference stays the lot's own link


async def test_redirect_to_a_foreign_host_is_not_followed(tmp_path):
    url = f"{BASE}/api/filestorage/files/download/abc"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url).respond(302, headers={"Location": "https://evil.example.com/x.docx"})
        foreign = mock.get("https://evil.example.com/x.docx").respond(200, content=_docx_bytes())
        [t] = await _fetch([{"name": "x", "url": url}], tmp_path)
    assert not foreign.called
    assert t.error == "off_allowlist" and t.text == ""


@respx.mock
async def test_redirect_loop_is_bounded(tmp_path):
    route = respx.get(url__regex=rf"{BASE}/loop.*").respond(302, headers={"Location": "./loop/x"})
    [t] = await _fetch([{"name": "x", "url": f"{BASE}/loop"}], tmp_path)
    assert t.error.startswith("download") and "redirect" in t.error
    assert route.call_count <= 4


@respx.mock
async def test_zip_archive_texts_are_read_in_memory(tmp_path):
    data = _zip({"Документы/ТЗ.docx": _docx_bytes(), "../../evil.pdf": _pdf_bytes(["Payment within 5 days"]),
                 "readme.exe": b"MZ binary"})
    respx.get(f"{BASE}/0").respond(200, content=data)
    [t] = await _fetch([{"name": "Документация.zip", "url": f"{BASE}/0"}], tmp_path)
    assert t.error is None and t.kind == "zip"
    assert "15 рабочих дней" in t.text and "Payment within 5 days" in t.text
    assert "ТЗ.docx" in t.text  # each entry is labelled by its name
    assert list(tmp_path.iterdir()) == []
    assert not (tmp_path.parent / "evil.pdf").exists()


@respx.mock
async def test_zip_with_only_unsupported_entries_is_unsupported(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=_zip({"a.exe": b"MZ", "b.jpg": b"\xff\xd8\xff\xe0"}))
    [t] = await _fetch([{"name": "a.zip", "url": f"{BASE}/0"}], tmp_path)
    assert t.error == "unsupported" and t.kind == "zip"


@respx.mock
async def test_zip_bomb_entry_is_refused(tmp_path):
    respx.get(f"{BASE}/0").respond(200, content=_zip({"big.pdf": b"%PDF" + b"\0" * 30_000_000}))
    [t] = await _fetch([{"name": "a.zip", "url": f"{BASE}/0"}], tmp_path, max_unzipped_bytes=10_000_000)
    assert t.error == "unsafe_archive"


@respx.mock
async def test_unsupported_formats_are_named(tmp_path):
    bodies = [b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 word", b"Rar!\x1a\x07\x00 x", b"7z\xbc\xaf\x27\x1c x",
              b"\x89PNG\r\n\x1a\n x"]
    for i, body in enumerate(bodies):
        respx.get(f"{BASE}/{i}").respond(200, content=body)
    texts = await _fetch([{"name": f"f{i}", "url": f"{BASE}/{i}"} for i in range(4)], tmp_path)
    assert [(t.kind, t.error) for t in texts] == [("doc", "unsupported"), ("rar", "unsupported"),
                                                  ("7z", "unsupported"), ("image", "unsupported")]


async def test_signature_files_are_not_downloaded(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r".*").respond(200, content=b"x")
        [t] = await _fetch([{"name": "Договор.docx.sig", "url": f"{BASE}/0"}], tmp_path)
    assert not route.called and t.error == "unsupported"


@respx.mock
async def test_contract_and_spec_are_read_first_within_the_doc_cap(tmp_path):
    docs = [{"name": "Обоснование НМЦ.pdf", "url": f"{BASE}/0"}, {"name": "Фото.jpg", "url": f"{BASE}/1"},
            {"name": "Проект контракта.docx", "url": f"{BASE}/2"},
            {"name": "Техническое задание.docx", "url": f"{BASE}/3"}]
    respx.get(f"{BASE}/2").respond(200, content=_docx_bytes())
    respx.get(f"{BASE}/3").respond(200, content=_docx_bytes())
    texts = await _fetch(docs, tmp_path, max_docs=2)
    assert [t.index for t in texts if t.error is None] == [2, 3]  # index = position in lots.docs
    assert [(t.index, t.kind) for t in texts if t.error] == [(1, "image")]  # listed, never fetched


def test_error_labels_are_short_russian():
    assert doc_error_label("unsupported") == "формат не поддерживается"
    assert doc_error_label("timeout") == "не скачался"
    assert doc_error_label("download: GET x -> 404") == "не скачался"
    assert doc_error_label("lot_budget") == "не скачался"
    assert doc_error_label("no_text") == "пусто"
    assert doc_error_label(None) is None
