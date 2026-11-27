"""read_docs_stage keeps the verified conditions and the document summaries, with the document's name and url."""

import respx
from llm_helpers import ok

from mprobot.core import stages
from mprobot.core.docs_text import DocText
from mprobot.core.stage_llm import read_docs_stage
from mprobot.llm.providers import OPENROUTER_URL
from tests.core.test_stage_llm import DOC_ANSWER, SETTINGS, _analysis, _classified, _factory, _Log, _lot


@respx.mock
async def test_stage_stores_conditions_and_summaries_per_document(db_session):
    answer = {**DOC_ANSWER,
              "conditions": [{"text": "Пени 0,1% в день", "doc": 2, "quote": "пени 0,1% в день"},
                             {"text": "Выдумка", "doc": 1, "quote": "этого нет в тексте"}],
              "doc_summaries": [{"doc": 1, "summary": "Пустой документ без текста не показан модели."},
                                {"doc": 2, "summary": "Проект договора: пени за просрочку."}]}
    respx.post(OPENROUTER_URL).mock(return_value=ok(answer))
    docs = [{"name": "Скан.pdf", "url": "https://p.example/s"}, {"name": "Договор.docx", "url": "https://p.example/d"}]
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=docs)
    await _classified(db_session, lot)

    async def fetch(lot_row, settings):
        return [DocText(index=0, name="Скан.pdf", url="https://p.example/s", kind="pdf", text="", error="no_text"),
                DocText(index=1, name="Договор.docx", url="https://p.example/d", kind="docx",
                        text="Срок действия КП не менее 60 календарных дней. Пени 0,1% в день за просрочку."),
                DocText(index=2, name="ТЗ.docx", url="https://p.example/t", kind="docx", text="Лицензии на 1 год.")]

    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch)
    row = await _analysis(db_session, lot, "read_docs")
    assert row.prompt_version == "read_docs_v2"
    # the model saw two readable documents: [Д1] = Договор.docx, [Д2] = ТЗ.docx; doc 2 does not hold the quote
    assert row.result["conditions"] == []
    assert row.result["doc_summaries"] == [
        {"name": "Договор.docx", "url": "https://p.example/d",
         "summary": "Пустой документ без текста не показан модели."},
        {"name": "ТЗ.docx", "url": "https://p.example/t", "summary": "Проект договора: пени за просрочку."}]


@respx.mock
async def test_stage_condition_keeps_its_source_document(db_session):
    answer = {**DOC_ANSWER, "conditions": [{"text": "Пени 0,1% в день", "doc": 1, "quote": "Пени 0,1% в день"}],
              "doc_summaries": []}
    respx.post(OPENROUTER_URL).mock(return_value=ok(answer))
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=[{"name": "Договор.docx", "url": "https://p.example/d"}])
    await _classified(db_session, lot)

    async def fetch(lot_row, settings):
        return [DocText(index=0, name="Договор.docx", url="https://p.example/d", kind="docx",
                        text="КП действует не менее 60 календарных дней. Пени 0,1% в день за просрочку.")]

    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch)
    row = await _analysis(db_session, lot, "read_docs")
    assert row.result["conditions"] == [{"text": "Пени 0,1% в день", "quote": "Пени 0,1% в день",
                                         "name": "Договор.docx", "url": "https://p.example/d"}]
