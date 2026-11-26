import pytest

from mprobot.core.queries import SEARCH_QUERIES, okpd2_is_software, text_mentions_software


@pytest.mark.parametrize(
    "text",
    ["Поставка лицензий Kaspersky", "Право использования программного обеспечения",
     "Продление антивируса Dr.Web", "Закупка ПО для бухгалтерии", "Подписка Microsoft 365"],
)
def test_software_texts_match(text):
    assert text_mentions_software(text)


@pytest.mark.parametrize("text", ["Поставка бумаги офисной", "Ремонт кровли", "ПОставка труб", "Опора ЛЭП"])
def test_non_software_texts_do_not_match(text):
    assert not text_mentions_software(text)


@pytest.mark.parametrize(("code", "ok"), [("58.29.31.000", True), ("62.01.29", True), ("62.09", True),
                                          ("17.12.14", False), ("", False), (None, False)])
def test_okpd2_prefixes(code, ok):
    assert okpd2_is_software(code) is ok


def test_search_queries_are_non_empty_and_unique():
    assert SEARCH_QUERIES and len(SEARCH_QUERIES) == len(set(SEARCH_QUERIES))
