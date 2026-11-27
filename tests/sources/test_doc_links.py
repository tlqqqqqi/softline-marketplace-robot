from mprobot.sources.doc_links import filter_doc_links


def test_a_document_link_on_a_non_default_port_is_dropped():
    kept, dropped = filter_doc_links(
        [("ТЗ.docx", "https://zakupki.gov.ru/44fz/filestore/1"), ("x", "https://zakupki.gov.ru:8443/a"),
         ("y", "https://zakupki.gov.ru:443/b"), ("z", "https://zakupki.gov.ru:bad/c")],
        base_url="https://zakupki.gov.ru/epz/", allowlist={"zakupki.gov.ru"})
    assert [d.name for d in kept] == ["ТЗ.docx", "y"]
    assert {d["name"] for d in dropped} == {"x", "z"}
