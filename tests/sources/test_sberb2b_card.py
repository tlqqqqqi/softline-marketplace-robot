"""СберB2B card phase inside utp_sbast: the need JSON embedded in sberb2b.ru/needs/<id> + the goods API."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import LotCandidate
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms import _sberb2b as sb
from mprobot.sources.platforms.utp_sbast import DESCRIPTOR, UtpSbastSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "sberb2b"
NEED_43 = "e942be4d-169d-436a-acb6-ad100d096d39"
NC_43 = "a47d53e2-f459-4118-af4a-493166b70de7"
NEED_84 = "8414bfbb-f7f4-4202-8752-50bf47aa9cfe"
NC_84 = "f47fba60-a728-4864-bf28-3a7353ded4d8"


def _src(client=None) -> UtpSbastSource:
    return UtpSbastSource(client, queries=("лицензии",), wait=wait_none())


def _need(name: str) -> dict:
    return sb.need_from_html((FIX / name).read_bytes())


def _goods_url(nc: str) -> str:
    return f"https://sberb2b.ru/request/api/{nc}/get-from-description-goods-items/customer"


def _listing(ext: str, **kw) -> LotCandidate:
    base = dict(platform="utp_sbast", external_id=ext, url=f"https://sberb2b.ru/needs/{ext}", title="listing title",
                customer_name="Полное имя заказчика", published_at=datetime(2026, 11, 27, 11, 18, tzinfo=UTC),
                procedure_type="СберB2B: Запрос КП", msp_only=False,
                raw={"feed": "sberb2b", "feed_title": "СберB2B", "listing": {"x": 1}})
    base.update(kw)
    return LotCandidate(**base)


def test_need_json_is_read_from_the_page_markup():
    need = _need("need-43005583.html")
    assert need["id"] == NEED_43 and need["number"] == 43005583
    assert need["need_condition"]["id"] == NC_43


def test_page_without_need_json_is_drift():
    with pytest.raises(ParseDriftError):
        sb.need_from_html(b"<html><body>captcha</body></html>")


def test_jury_lot_43005583_every_field():
    need = _need("need-43005583.html")
    goods = json.loads((FIX / "goods-a47d53e2.json").read_bytes())
    lot = sb.lot_from_need(need, sb.goods_from_json(goods), platform="utp_sbast")
    assert lot.external_id == NEED_43 and lot.url == f"https://sberb2b.ru/needs/{NEED_43}"
    assert lot.title.startswith("Kaspersky Security для интернет-шлюзов")
    assert lot.customer_name == 'АО "ПСЗ "ЯНТАРЬ"' and lot.customer_inn == "3900000111"
    assert lot.nmc == Decimal("491167.50") and lot.nmc_with_vat is True and lot.currency == "RUB"
    assert lot.kp_deadline == datetime(2026, 10, 14, 12, 0, tzinfo=UTC)  # 15:00 MSK
    assert lot.published_at == datetime(2026, 10, 12, 7, 58, 52, tzinfo=UTC)
    assert lot.procedure_type == "СберB2B: запрос КП, 223-ФЗ"
    assert lot.payment_text == "предоплата в размере 100,00% (491 167,50 руб.)"
    assert lot.contract_text == "по договору"
    assert "г Калининград" in lot.delivery_text and "5 рабочих дней" in lot.delivery_text
    [item] = lot.items
    assert "KL4413RAUFR" in item.name
    assert item.qty == Decimal("750.000") and item.unit == "шт" and item.unit_price == Decimal("654.89")
    assert item.okpd2 == "58.29.50.000"
    assert lot.docs == ()
    assert lot.raw["feed"] == "sberb2b" and lot.raw["card_status"] == "completed" and lot.raw["law"] == "223-ФЗ"
    assert lot.raw["number"] == 43005583
    assert lot.raw["goods"][0]["vat"] == "0.0" and lot.raw["goods"][0]["price_with_vat"] == "654.89"
    facts = lot.raw["card_facts"]
    assert facts["payment_type"] == "prepay" and facts["payment_days"] is None
    assert facts["contract_format"] == "supplier_template"  # «по договору» without a customer file: platform template
    assert facts["kp_only"] is True and facts["delivery_days"] == 5 and facts["tz_complexity"] == "simple"
    for name in ("payment_text", "contract_text", "customer_inn", "nmc", "kp_deadline", "items"):
        assert lot.evidence[name].source == "card", name
    assert lot.evidence["customer_inn"].quote == "ИНН 3900000111"


def test_live_lot_postpay_7_working_days_no_nmc_44fz():
    need = _need("need-8414bfbb.html")
    lot = sb.lot_from_need(need, None, platform="utp_sbast")
    assert lot.nmc is None and lot.nmc_with_vat is None
    assert lot.customer_inn == "1021002071"
    assert lot.procedure_type == "СберB2B: запрос КП, 44-ФЗ"
    assert lot.payment_text == "постоплата в течение 7 рабочих дней после полной поставки товара"
    facts = lot.raw["card_facts"]
    assert facts["payment_type"] == "postpay" and facts["payment_days"] == 7
    assert facts["delivery_days"] is None  # an absolute date, not a term
    assert "08.12.2026" in lot.delivery_text
    assert lot.kp_validity_text == "КП действует не ранее чем до 30.12.2026"
    # no goods API answer: one line from the need comment and its total count
    [item] = lot.items
    assert item.name.startswith("Продление сертификата совместной технической поддержки в составе")
    assert item.qty == Decimal("1.000") and item.unit_price is None


@pytest.mark.parametrize(("text", "kind", "days"), [
    ("предоплата в размере 100,00% (491 167,50 руб.)", "prepay", None),
    ("постоплата в течение 7 рабочих дней после полной поставки товара", "postpay", 7),
    ("постоплата в течение 30 календарных дней", "postpay", 30),
    ("предоплата в размере 30,00%, постоплата в течение 10 рабочих дней", "mixed", 10),
    ("предоплата в размере 50%", "mixed", None),
    ("по согласованию", None, None),
    (None, None, None),
])
def test_payment_parse(text, kind, days):
    assert sb.parse_payment(text) == (kind, days)


@pytest.mark.parametrize(("kind", "files", "text", "fmt"), [
    ("contract", [], "по договору", "supplier_template"),
    ("contract", [{"name": "Проект договора.docx", "url": "/files/1"}], "по договору", "customer_template"),
    ("invoice", [], "по счету", "invoice_only"),
    ("bill", [], "по счету", "invoice_only"),
    (None, [], None, None),
])
def test_interaction(kind, files, text, fmt):
    assert sb.parse_interaction(kind, files) == (text, fmt)


def test_drift_tolerant_need_missing_keys_gives_unknowns_not_a_crash():
    need = {"id": NEED_43, "name": "Лицензии", "need_condition": {"condition_payment": None}}
    lot = sb.lot_from_need(need, None, platform="utp_sbast")
    assert lot.title == "Лицензии" and lot.customer_inn is None and lot.nmc is None and lot.kp_deadline is None
    assert lot.payment_text is None and lot.items == ()
    assert lot.raw["card_facts"]["payment_type"] is None


def test_attachments_become_doc_refs_on_trusted_hosts_only():
    need = _need("need-43005583.html")
    need["need_condition"]["attachments_files"] = [
        {"name": "ТЗ.docx", "url": "/storage/files/tz.docx"},
        {"original_name": "Спецификация.xlsx", "link": "https://sberb2b.ru/storage/spec.xlsx"},
        {"name": "evil.exe", "url": "https://evil.example/x"},
        "junk",
    ]
    lot = sb.lot_from_need(need, None, platform="utp_sbast")
    assert [(d.name, d.url) for d in lot.docs] == [
        ("ТЗ.docx", "https://sberb2b.ru/storage/files/tz.docx"),
        ("Спецификация.xlsx", "https://sberb2b.ru/storage/spec.xlsx"),
    ]
    assert lot.raw["card_facts"]["tz_complexity"] is None  # a ТЗ file exists: the documents decide


def test_card_conditions_from_the_need_flags():
    lot = sb.lot_from_need(_need("need-43005583.html"), None, platform="utp_sbast")
    cc = lot.raw["card_conditions"]
    assert "delivery_included" not in cc  # delivery_type «delivery»: the supplier delivers, the price may not cover it
    assert cc["no_counter_terms"]["value"] is False  # allowed_customer_condition_only false
    assert cc["extra_requirements"]["value"] is False  # has_additional_requirements false
    assert all(v["quote"] for v in cc.values())


def test_card_conditions_pickup_customer_terms_only_and_extra_requirements_text():
    need = _need("need-43005583.html")
    need["need_condition"].update(delivery_type="pickup", allowed_customer_condition_only=True,
                                  has_additional_requirements=True,
                                  additional_requirements="Нужна установка у заказчика")
    cc = sb.lot_from_need(need, None, platform="utp_sbast").raw["card_conditions"]
    assert cc["delivery_included"]["value"] is False
    assert cc["no_counter_terms"]["value"] is True
    assert cc["extra_requirements"] == {"value": True, "quote": "Нужна установка у заказчика"}


def test_card_conditions_absent_flags_stay_unknown():
    need = {"id": NEED_43, "name": "Лицензии", "need_condition": {}}
    assert sb.lot_from_need(need, None, platform="utp_sbast").raw["card_conditions"] == {}


def test_a_goods_row_without_a_name_marks_the_list_incomplete():
    need = _need("need-43005583.html")
    goods = sb.goods_from_json(json.loads((FIX / "goods-a47d53e2.json").read_bytes()))
    complete = sb.lot_from_need(need, goods, platform="utp_sbast")
    assert complete.raw.get("goods_incomplete") is not True
    blank = {k: v for k, v in goods[0].items() if k not in ("c_description", "c_comment")}
    lot = sb.lot_from_need(need, [*goods, blank], platform="utp_sbast")
    assert lot.raw["goods_incomplete"] is True and "goods_incomplete" in lot.evidence
    assert len(lot.items) == len(complete.items)


def test_goods_completeness_changes_the_material_hash():
    from dataclasses import replace

    from mprobot.core.models import content_hash

    lot = sb.lot_from_need(_need("need-43005583.html"), None, platform="utp_sbast")
    short = replace(lot, raw={**lot.raw, "goods_incomplete": True})
    noisy = replace(lot, raw={**lot.raw, "captured_at": "x"})
    assert content_hash(short) != content_hash(lot)
    assert content_hash(noisy) == content_hash(lot)


def test_descriptor_allows_sberb2b_over_ru_transport():
    assert DESCRIPTOR.transport == "ru" and "sberb2b.ru" in DESCRIPTOR.allowlist
    assert UtpSbastSource.supports_card is True


@pytest.mark.asyncio
async def test_fetch_card_for_a_sberb2b_row_reads_page_and_goods():
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://sberb2b.ru/needs/{NEED_43}").mock(
            return_value=httpx.Response(200, content=(FIX / "need-43005583.html").read_bytes()))
        goods = router.get(_goods_url(NC_43)).mock(
            return_value=httpx.Response(200, content=(FIX / "goods-a47d53e2.json").read_bytes()))
        lot = await _src(client).fetch_card(_listing(NEED_43))
    assert goods.calls[0].request.url.params["page"] == "1"
    assert lot.customer_inn == "3900000111" and lot.items[0].qty == Decimal("750.000")
    assert lot.customer_name == "Полное имя заказчика"  # the listing's full name is kept
    assert lot.published_at == datetime(2026, 11, 27, 11, 18, tzinfo=UTC)  # listing value kept
    assert lot.msp_only is False  # listing IsSMP kept
    assert lot.procedure_type == "СберB2B: Запрос КП, 223-ФЗ"
    assert lot.raw["listing"] == {"x": 1} and lot.raw["card_facts"]["payment_type"] == "prepay"


@pytest.mark.asyncio
async def test_fetch_card_goods_failure_falls_back_to_the_need_line():
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://sberb2b.ru/needs/{NEED_84}").mock(
            return_value=httpx.Response(200, content=(FIX / "need-8414bfbb.html").read_bytes()))
        router.get(_goods_url(NC_84)).mock(return_value=httpx.Response(404))
        lot = await _src(client).fetch_card(_listing(NEED_84))
    assert lot.items[0].qty == Decimal("1.000") and lot.raw["card_facts"]["payment_days"] == 7
    assert "goods_error" in lot.raw


@pytest.mark.asyncio
async def test_fetch_card_skips_utp_rows_without_a_request():
    lot = _listing("3371284", url="https://utp.sberbank-ast.ru/x", raw={"feed": "utp"})
    with respx.mock(assert_all_called=False) as router:
        src = _src(httpx.AsyncClient())
        assert src.card_needed(lot) is False
        assert await src.fetch_card(lot) is lot
        assert not router.calls
    assert src.card_needed(_listing(NEED_43)) is True


@pytest.mark.asyncio
async def test_fetch_need_by_number_for_retro():
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get("https://sberb2b.ru/needs/43005583").mock(
            return_value=httpx.Response(200, content=(FIX / "need-43005583.html").read_bytes()))
        router.get(_goods_url(NC_43)).mock(
            return_value=httpx.Response(200, content=(FIX / "goods-a47d53e2.json").read_bytes()))
        lot = await _src(client).fetch_need("43005583", retro=True)
    assert lot.external_id == NEED_43 and lot.platform == "utp_sbast"
    assert lot.raw["retro"] is True and lot.raw["feed"] == "sberb2b"


@pytest.mark.asyncio
async def test_fetch_need_rejects_a_bad_identifier():
    with pytest.raises(ValueError):
        await _src(httpx.AsyncClient()).fetch_need("../admin")
