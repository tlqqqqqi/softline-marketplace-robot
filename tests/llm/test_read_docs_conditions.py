"""read_docs v2: purchase conditions (each needs a verified quote) and per-document summaries (no quote needed)."""

import respx
from llm_helpers import bodies, make_test_chain, ok

from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.providers import OPENROUTER_URL
from mprobot.llm.tasks import READ_DOCS_SCHEMA, Classification, DocFacts, read_docs

BASE = {
    "payment_type": "unknown", "payment_days": None, "contract_format": "unknown", "kp_only": None,
    "msp_only": None, "kp_validity_min_days": None, "delivery_days": None,
    "onsite_work": None, "training": None, "integration": None, "custom_development": None,
    "extra_requirements_over_5_pages": None, "risks": [], "evidence": [],
}
CONTRACT = ("8.2. За просрочку поставки Поставщик уплачивает пени 0,1% от цены Договора за каждый день. "
            "Поставка осуществляется на склад Заказчика силами Поставщика.")
TZ = "Требуется сертификат ФСТЭК России на поставляемое ПО."
TEXTS = [{"name": "Договор.docx", "url": "https://p.example/d1", "text": CONTRACT},
         {"name": "ТЗ.pdf", "url": "https://p.example/d2", "text": TZ}]


def test_schema_asks_for_conditions_and_summaries_and_is_versioned():
    props = READ_DOCS_SCHEMA["properties"]
    assert set(props) == set(READ_DOCS_SCHEMA["required"])
    assert props["conditions"]["items"]["required"] == ["text", "doc", "quote"]
    assert props["doc_summaries"]["items"]["required"] == ["doc", "summary"]
    assert set(props) <= set(DocFacts.model_fields)


@respx.mock
async def test_conditions_need_a_verified_quote_summaries_do_not():
    answer = {**BASE,
              "conditions": [
                  {"text": "Пени 0,1% в день за просрочку поставки", "doc": 1, "quote": "пени 0,1% от цены Договора"},
                  {"text": "Нужен сертификат ФСТЭК", "doc": 2, "quote": "сертификат ФСТЭК России"},
                  {"text": "Штраф 30% за отказ", "doc": 1, "quote": "штраф 30% за отказ от поставки"},  # invented
                  {"text": "Неизвестный документ", "doc": 9, "quote": "пени"},  # no such document
              ],
              "doc_summaries": [
                  {"doc": 1, "summary": "Проект договора поставки: пени за просрочку, доставка силами поставщика."},
                  {"doc": 2, "summary": "ТЗ: нужен сертификат ФСТЭК."},
                  {"doc": 5, "summary": "Нет такого документа."},
              ]}
    route = respx.post(OPENROUTER_URL).mock(return_value=ok(answer))
    facts, _ = await read_docs({"title": "Лицензии"}, TEXTS, known=Classification.unknown(),
                               chain=make_test_chain(MemoryCallLog()))
    assert [(c.text, c.doc) for c in facts.conditions] == [
        ("Пени 0,1% в день за просрочку поставки", 1), ("Нужен сертификат ФСТЭК", 2)]
    assert facts.conditions[0].quote == "пени 0,1% от цены Договора"
    assert [s.doc for s in facts.doc_summaries] == [1, 2]
    assert facts.doc_summaries[1].summary == "ТЗ: нужен сертификат ФСТЭК."
    body = bodies(route)[0]
    assert body["response_format"]["json_schema"]["name"] == "read_docs_v2"
    assert "conditions" in body["messages"][0]["content"] and "doc_summaries" in body["messages"][0]["content"]


@respx.mock
async def test_an_older_answer_without_the_new_fields_still_validates():
    respx.post(OPENROUTER_URL).mock(return_value=ok(BASE))
    facts, _ = await read_docs({"title": "x"}, TEXTS, known=Classification.unknown(),
                               chain=make_test_chain(MemoryCallLog()))
    assert facts.conditions == [] and facts.doc_summaries == []
