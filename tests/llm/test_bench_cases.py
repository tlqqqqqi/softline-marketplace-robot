"""The bench cases (bench/bench.py) as table tests: the recorded GLM-5.3 Flash answers, replayed through the
real task code, must give the bench's expected values.

The recorded answers predate the strict schemas, so each is adapted to the current schema before replay:
fields the old prompt did not ask for become null/[] (classify: delivery_days, evidence; read_docs: the
complexity flags other than onsite_work), and the old `sku` key becomes `offer_id` (bench candidates use
the article as their id). The old answers carry no quotes, while consequential facts now need one, so the
adapter quotes the source verbatim (the first 250 characters of the lot terms / document) for each such
fact it replays: the replay tests values, the evidence rule has its own tests. `doc_contract` is the case
the bench models got wrong (onsite work called "simple"); the explicit rule now derives "complex" from the
same answer.
"""

import json
from pathlib import Path

import pytest
import respx
from llm_helpers import BIG, SMALL, make_test_chain, ok

from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.providers import OPENROUTER_URL
from mprobot.llm.tasks import CONSEQUENTIAL_FIELDS, NO_MATCH, Classification, classify, pick_sku, read_docs

CASES = json.loads((Path(__file__).parents[1] / "fixtures" / "llm" / "bench_cases.json").read_text())


def _quotes(answer, source, **extra):
    return [{"field": f, "quote": source[:250], **extra} for f in CONSEQUENTIAL_FIELDS
            if answer.get(f) not in (None, "unknown")]


def _norm(value):
    return value.lower().replace("ё", "е").strip() if isinstance(value, str) else value


@pytest.mark.parametrize("case", CASES["classify"], ids=lambda c: c["id"])
@respx.mock
async def test_classify_bench_case(case):
    answer = {k: v for k, v in case["recorded"].items() if k in Classification.model_fields}
    answer.setdefault("delivery_days", None)
    answer.setdefault("risks", [])
    answer["evidence"] = _quotes(answer, case["lot"]["terms"])
    respx.post(OPENROUTER_URL).mock(return_value=ok(answer, model=SMALL))
    result, _ = await classify(case["lot"], chain=make_test_chain(MemoryCallLog(), primary=SMALL, effort=None))
    got = result.model_dump()
    for field, expected in case["expected"].items():
        if field == "vendor":
            assert _norm(expected) in _norm(got[field]) or _norm(got[field]) in _norm(expected)
        else:
            assert got[field] == expected, field


@pytest.mark.parametrize("case", CASES["read_docs"], ids=lambda c: c["id"])
@respx.mock
async def test_read_docs_bench_case(case):
    rec = case["recorded"]
    answer = {
        "payment_type": rec["payment_type"], "payment_days": rec["payment_days"],
        "contract_format": rec["contract_format"], "kp_only": None, "msp_only": None,
        "kp_validity_min_days": rec["kp_validity_min_days"], "delivery_days": rec["delivery_days"],
        "onsite_work": rec["onsite_work"], "training": None, "integration": None, "custom_development": None,
        "extra_requirements_over_5_pages": None, "risks": rec["risks"], "evidence": [],
    }
    if not rec["onsite_work"]:  # nothing beyond plain licence delivery in these documents
        answer.update(training=False, integration=False, custom_development=False,
                      extra_requirements_over_5_pages=False)
    answer["evidence"] = _quotes(answer, case["doc"], doc=1)
    respx.post(OPENROUTER_URL).mock(return_value=ok(answer))
    texts = [{"name": "документ", "url": "https://p.example/doc", "text": case["doc"]}]
    facts, _ = await read_docs({"title": "лот"}, texts, known=Classification.unknown(),
                               chain=make_test_chain(MemoryCallLog()))
    got = facts.model_dump()
    for field, expected in case["expected"].items():
        if field == "item_count":
            continue  # not a read_docs field: items come from the lot
        assert got[field] == expected, field


def _band(candidate, side):
    value = candidate["qty_band"].split("-")[side]
    return None if value == "None" else int(value)


@pytest.mark.parametrize("case", CASES["pick_sku"], ids=lambda c: c["id"])
@respx.mock
async def test_pick_sku_bench_case(case):
    rec = case["recorded"]
    respx.post(OPENROUTER_URL).mock(return_value=ok(
        {"offer_id": rec["sku"], "confidence": rec["confidence"], "reason": rec["reason"]}, model=BIG))
    candidates = [{**c, "offer_id": c["sku"], "vendor": None, "price": c["price_rub"],
                   "min_qty": _band(c, 0), "max_qty": _band(c, 1)} for c in case["candidates"]]
    pick = await pick_sku({"name": case["item"], "qty": str(case["qty"])}, candidates,
                          chain=make_test_chain(MemoryCallLog()))
    expected = set(case["ok"])
    if expected == {NO_MATCH}:
        assert pick.offer_id is None
    else:
        assert pick.offer_id in expected
    assert not pick.needs_check
