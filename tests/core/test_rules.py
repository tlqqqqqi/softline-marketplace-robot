"""Rules the lanes share: prefilter, H1-H5, C1-C5, margin/VAT/rounding, priority and tie-breaks,
and the prefilter/score stage handlers against the real schema. Table-driven: one row per boundary."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.margin import Offer, compute_margin, price_line, vat_fraction, vendor_vat_from_rows
from mprobot.core.models import LotCandidate
from mprobot.core.models import LotItem as CandItem
from mprobot.core.prefilter import prefilter
from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import (
    Facts,
    ItemMatch,
    LotView,
    criteria,
    evaluate,
    hard_filters,
    priority,
    rank_key,
    reason_line,
    urgency,
)

NOW = datetime(2030, 3, 1, 12, 0, tzinfo=UTC)
CFG = RuleConfig()
H = timedelta(hours=1)


def view(**kw) -> LotView:
    base = dict(
        title="Поставка лицензий Kaspersky Endpoint Security",
        nmc=D("200000.00"), nmc_with_vat=True, currency="RUB",
        kp_deadline=NOW + 100 * H, procedure_type="Запрос коммерческих предложений", msp_only=False,
        items=(("Kaspersky Endpoint Security, 1 год", D("10"), None),),
    )
    base.update(kw)
    return LotView.build(**base)


def offer(**kw) -> Offer:
    base = dict(offer_id="1", sku="KL1", vendor="«Лаборатория Касперского»", family="kes",
                price=D("1000.00"), vat=D("0"), price_includes_vat=True, on_request=False)
    base.update(kw)
    return Offer(**base)


def item(qty=D("10"), conf=D("0.9"), needs_check=False, matched=True, **offer_kw) -> ItemMatch:
    off = None if offer_kw.pop("none", False) else offer(**offer_kw)
    return ItemMatch(name="KES", qty=qty, matched=matched, offer=off if matched else None,
                     confidence=conf if matched else None, needs_check=needs_check)


GOOD_FACTS = Facts(is_software=True, payment_type="prepay", contract_format="invoice_only",
                   kp_only=True, msp_only=False, tz_complexity="simple")


# ---------------------------------------------------------------- hard filters H1-H5

@pytest.mark.parametrize("code,lot,facts,state", [
    # H1 software
    ("H1", dict(title="Право использования ПО", items=()), None, "pass"),
    ("H1", dict(title="Поставка", items=(("Изделие", D("1"), "58.29.31.000"),)), None, "pass"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага А4", D("1"), "17.12.14"),)), None, "fail"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага А4", D("1"), None),)), None, "unknown"),
    ("H1", dict(title="Лицензия на вывоз отходов"), Facts(is_software=False), "fail"),
    ("H1", dict(title="Поставка", items=()), Facts(is_software=True), "pass"),
    # ОКПД2 normalised: whitespace stripped, placeholders and junk count as absent
    ("H1", dict(title="Поставка", items=(("Изделие", D("1"), " 58.29.31.000 "),)), None, "pass"),
    ("H1", dict(title="Поставка", items=(("Изделие", D("1"), "58.29"),)), None, "pass"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "00.00.00.000"),)), None, "unknown"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "-"),)), None, "unknown"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "17.12.14.ABC"),)), None, "unknown"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "   "),)), None, "unknown"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "17.12.14"), ("Скрепки", D("1"), "н/д"))),
     None, "unknown"),
    ("H1", dict(title="Поставка бумаги", items=(("Бумага", D("1"), "17.12.14"), ("Скрепки", D("1"), "25.99.23"))),
     None, "fail"),
    # H2 НМЦ cap, boundary inclusive
    ("H2", dict(nmc=None), None, "unknown"),
    ("H2", dict(nmc=D("1000000.00")), None, "pass"),
    ("H2", dict(nmc=D("1000000.01")), None, "fail"),
    ("H2", dict(nmc=D("5000"), currency="USD"), None, "unknown"),
    ("H2", dict(nmc=D("5000"), currency=None), None, "pass"),
    # H3 КП only
    # a procedure name alone never passes H3: a quotation request may still need more than a КП
    ("H3", dict(procedure_type="Запрос коммерческих предложений"), None, "unknown"),
    ("H3", dict(procedure_type="Запрос котировок"), None, "unknown"),
    ("H3", dict(procedure_type="Запрос котировок в электронной форме"), Facts(kp_only=False), "fail"),
    ("H3", dict(procedure_type="Запрос котировок"), Facts.from_analyses({}, {"kp_only": True}), "pass"),
    ("H3", dict(procedure_type="Аукцион"), None, "unknown"),
    ("H3", dict(procedure_type=None), Facts(kp_only=False), "fail"),
    ("H3", dict(procedure_type="Аукцион"), Facts(kp_only=True), "pass"),
    # H4 not МСП-only
    ("H4", dict(msp_only=True), None, "fail"),
    ("H4", dict(msp_only=False), None, "pass"),
    ("H4", dict(msp_only=None), Facts(msp_only=True), "fail"),
    ("H4", dict(msp_only=None), None, "unknown"),
    # H5 deadline strictly after now + buffer
    ("H5", dict(kp_deadline=None), None, "unknown"),
    ("H5", dict(kp_deadline=NOW + 24 * H), None, "fail"),
    ("H5", dict(kp_deadline=NOW + 24 * H + timedelta(seconds=1)), None, "pass"),
    ("H5", dict(kp_deadline=NOW - H), None, "fail"),
])
def test_hard_filter_boundaries(code, lot, facts, state):
    checks = hard_filters(view(**lot), facts, NOW, CFG)
    assert checks[code].state == state, checks[code].why
    assert checks[code].why  # every check explains itself in Russian


@pytest.mark.parametrize("lot,excluded,reason_part", [
    (dict(nmc=D("1500000")), True, "выше лимита"),
    (dict(nmc=None), False, None),
    (dict(msp_only=True), True, "МСП"),
    (dict(kp_deadline=NOW + 2 * H), True, "дедлайн"),
    (dict(title="Поставка бумаги", items=(("Бумага", D("1"), "17.12.14"),)), True, "не ПО"),
    (dict(title="Поставка", items=(("Изделие", D("1"), None),)), False, None),  # unknown -> classify
    (dict(procedure_type="Аукцион"), False, None),  # H3 is not a prefilter rule
])
def test_prefilter_excludes_only_on_conclusive_fail(lot, excluded, reason_part):
    result = prefilter(view(**lot), NOW, CFG)
    assert result.excluded is excluded
    assert set(result.hard_checks) >= {"H1", "H2", "H4", "H5"}
    if excluded:
        assert reason_part in result.reason
    else:
        assert result.reason is None


def test_prefilter_reads_a_lot_candidate():
    cand = LotCandidate(platform="p", external_id="1", url="https://x", title="Лицензии Microsoft Office",
                        nmc=D("2000000"), kp_deadline=NOW + 100 * H,
                        items=(CandItem(name="Office 2021", qty=D("5")),))
    result = prefilter(LotView.from_candidate(cand), NOW, CFG)
    assert result.excluded and result.hard_checks["H2"] == "fail" and result.hard_checks["H1"] == "pass"


# ---------------------------------------------------------------- criteria C1-C5

def crit(facts=GOOD_FACTS, items=None, lot=None):
    v = view(**(lot or {}))
    items = [item()] if items is None else items
    return criteria(v, facts, items, NOW, CFG)


@pytest.mark.parametrize("facts,state", [
    (Facts(payment_type="prepay"), "pass"),
    (Facts(payment_type="postpay", payment_days=7), "pass"),
    (Facts(payment_type="postpay", payment_days=8), "fail"),
    (Facts(payment_type="postpay", payment_days=None), "unknown"),
    (Facts(payment_type="mixed", payment_days=5), "pass"),
    (Facts(payment_type="mixed", payment_days=30), "fail"),
    (Facts(payment_type="unknown"), "unknown"),
    (Facts(), "unknown"),
    (None, "unknown"),
])
def test_c1_payment(facts, state):
    assert crit(facts=facts)["C1"].state == state


@pytest.mark.parametrize("fmt,state", [
    ("invoice_only", "pass"), ("supplier_template", "pass"), ("customer_template", "fail"),
    ("unknown", "unknown"), (None, "unknown"),
])
def test_c2_contract(fmt, state):
    assert crit(facts=Facts(contract_format=fmt))["C2"].state == state


@pytest.mark.parametrize("tz,state", [
    ("simple", "pass"), ("complex", "fail"), ("none", "unknown"), ("unknown", "unknown"), (None, "unknown"),
])
def test_c3_tz_complexity_no_tz_is_not_a_plus(tz, state):
    assert crit(facts=Facts(tz_complexity=tz))["C3"].state == state


@pytest.mark.parametrize("deadline,delivery,state", [
    (NOW + 48 * H, None, "pass"),
    (NOW + 48 * H - timedelta(minutes=1), None, "fail"),
    (None, None, "unknown"),
    (NOW + 100 * H, 1, "fail"),
    (NOW + 100 * H, 2, "pass"),
])
def test_c4_time(deadline, delivery, state):
    c = crit(facts=Facts(delivery_days=delivery), lot=dict(kp_deadline=deadline))["C4"]
    assert c.state == state


@pytest.mark.parametrize("items,lot,state,flag", [
    ([item()], {}, "pass", None),  # 10 x 1000 = 10 000 <= 200 000
    ([item(conf=D("0.8"))], {}, "pass", None),
    ([item(conf=D("0.79"))], {}, "unknown", None),
    ([item(needs_check=True)], {}, "unknown", None),
    ([item(none=True)], {}, "fail", None),  # matcher found nothing, conclusively
    ([item(none=True, needs_check=True)], {}, "unknown", None),
    ([item(matched=False)], {}, "unknown", None),  # not matched yet
    ([item(on_request=True, price=None)], {}, "unknown", "ручная цена"),
    ([item(price=None)], {}, "unknown", "проверка SKU"),
    ([item(qty=None)], {}, "unknown", "проверка SKU"),
    # priceability: positive qty and positive price, else unpriced (never an assertion error)
    ([item(qty=D("0"))], {}, "unknown", "проверка SKU"),
    ([item(qty=D("-2"))], {}, "unknown", "проверка SKU"),
    ([item(price=D("0"))], {}, "unknown", "проверка SKU"),
    ([item(price=D("-5"))], {}, "unknown", "проверка SKU"),
    # НМЦ not in RUB: no comparison
    ([item()], dict(currency="USD"), "unknown", None),
    ([item()], dict(currency="rub"), "pass", None),
    # store VAT not stated: the comparison still runs, but the VAT needs a check
    ([item(vat=None)], {}, "pass", "проверка НДС"),
    # store price basis not stated (22%): 1220 x 10 is 12 200 with VAT if included, 14 884 if on top
    ([item(vat=D("0.22"), price=D("1220.00"), price_includes_vat=None)], dict(nmc=D("15000"), nmc_with_vat=True),
     "pass", None),
    ([item(vat=D("0.22"), price=D("1220.00"), price_includes_vat=None)], dict(nmc=D("13000"), nmc_with_vat=True),
     "unknown", None),
    ([item(vat=D("0.22"), price=D("1220.00"), price_includes_vat=None)], dict(nmc=D("11000"), nmc_with_vat=True),
     "fail", None),
    ([item(vat=D("0.22"), price=D("1220.00"), price_includes_vat=None)], dict(nmc=D("11000"), nmc_with_vat=False),
     "unknown", None),
    # exempt line: the basis does not matter
    ([item(vat=D("0"), price=D("1000.00"), price_includes_vat=None)], dict(nmc=D("10000"), nmc_with_vat=True),
     "pass", None),
    ([], {}, "unknown", None),
    # list price above НМЦ: our cost (default 15% vendor discount: 8 500) within it -> pass, КП at the НМЦ
    ([item()], dict(nmc=D("9999.99")), "pass", "цена снижена до НМЦ"),
    ([item()], dict(nmc=D("8499.99")), "fail", None),
    ([item()], dict(nmc=D("10000.00")), "pass", None),
    ([item()], dict(nmc=None), "unknown", None),
    # 22% VAT, НМЦ basis known: compare on the same basis
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("12200"), nmc_with_vat=True), "pass", None),
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("12199.99"), nmc_with_vat=True), "pass",
     "цена снижена до НМЦ"),
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("10369.99"), nmc_with_vat=True), "fail", None),
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("10000"), nmc_with_vat=False), "pass", None),
    # basis unknown: with-VAT total within -> pass; ex-VAT total above -> fail; in between unknown
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("12200"), nmc_with_vat=None), "pass", None),
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("9999.99"), nmc_with_vat=None), "fail", None),
    ([item(vat=D("0.22"), price=D("1220.00"))], dict(nmc=D("11000"), nmc_with_vat=None), "unknown", None),
    # one bad line spoils the lot, a fail beats an unknown
    ([item(), item(none=True), item(conf=D("0.5"))], {}, "fail", None),
])
def test_c5_catalogue_fit(items, lot, state, flag):
    c = crit(items=items, lot=lot)["C5"]
    assert c.state == state, c.why
    if flag:
        assert flag in c.flags


# ---------------------------------------------------------------- margin, VAT, rounding

VENDOR_VAT = {"доктор веб": D("0")}


@pytest.mark.parametrize("off,vat,inferred", [
    (offer(vat=D("0.22")), D("0.22"), False),
    (offer(vat=D("0")), D("0"), False),
    (offer(vat=D("0.22"), vendor="Доктор Веб"), D("0.22"), False),  # the offer's own VAT wins
    (offer(vat=None, vendor=" Доктор Веб "), D("0"), True),  # vendor-level VAT stated by the catalog
    # a Cyrillic vendor name says nothing about VAT: most such rows in the catalog are 22%
    (offer(vat=None, vendor="Группа Астра"), D("0.22"), True),
    (offer(vat=None, vendor="Kaspersky"), D("0.22"), True),
    (offer(vat=None, vendor=None), D("0.22"), True),
])
def test_vat_fraction(off, vat, inferred):
    assert vat_fraction(off, VENDOR_VAT) == (vat, inferred)


def test_vat_fraction_without_vendor_map_defaults_to_22():
    assert vat_fraction(offer(vat=None, vendor="Доктор Веб")) == (D("0.22"), True)


@pytest.mark.parametrize("rows,expected", [
    ([("Доктор Веб", D("0"))] * 9 + [("Доктор Веб", D("0.22"))], {"доктор веб": D("0")}),  # 90% agree
    ([("A", D("0"))] * 8 + [("A", D("0.22"))] * 1 + [("A", D("0.1"))], {}),  # 80%: no vendor VAT
    ([("A", D("0.22")), ("A", None), ("A", None)], {"a": D("0.22")}),  # only stated rows vote
    ([("A", None), (None, D("0")), ("  ", D("0"))], {}),
    ([("Группа Астра", 0.22), ("группа астра", "0.22")], {"группа астра": D("0.22")}),
    ([("K", D("0.22"))] * 28 + [("K", D("0"))] * 24, {}),  # a real split vendor
])
def test_vendor_vat_from_rows(rows, expected):
    assert vendor_vat_from_rows(rows) == expected


@pytest.mark.parametrize("qty,off,disc,ex,vat,total,cost,margin", [
    (D("50"), offer(price=D("3150.00")), D("15"), "157500.00", "0.00", "157500.00", "133875.00", "23625.00"),
    (D("3"), offer(price=D("1220.00"), vat=D("0.22")), D("15"), "3000.00", "660.00", "3660.00", "2550.00", "450.00"),
    # 100 / 1.22 = 81.9672 -> 81.97; x3 = 245.91; VAT 54.1002 -> 54.10; cost 209.0235 -> 209.02
    (D("3"), offer(price=D("100.00"), vat=D("0.22")), D("15"), "245.91", "54.10", "300.01", "209.02", "36.89"),
    # half-up, not banker's: 10.10 * 0.85 = 8.585 -> 8.59
    (D("1"), offer(price=D("10.10"), price_includes_vat=False), D("15"), "10.10", "0.00", "10.10", "8.59", "1.51"),
    # price ex VAT, VAT on top
    (D("2"), offer(price=D("1000.00"), vat=D("0.22"), price_includes_vat=False), D("10"),
     "2000.00", "440.00", "2440.00", "1800.00", "200.00"),
])
def test_price_line_rounding(qty, off, disc, ex, vat, total, cost, margin):
    line = price_line(qty, off, disc)
    assert (line.line_ex_vat, line.line_vat, line.line_total, line.cost_ex_vat, line.margin) == (
        D(ex), D(vat), D(total), D(cost), D(margin))
    assert all(isinstance(v, D) for v in (line.unit_ex_vat, line.line_ex_vat, line.margin))


def test_price_line_flags_inferred_vat_and_basis():
    line = price_line(D("1"), offer(vat=None, price_includes_vat=None, vendor="Altova"), D("15"))
    assert line.vat == D("0.22") and line.vat_inferred and line.basis_inferred


def test_margin_totals_are_sums_of_rounded_lines_and_headroom_on_same_basis():
    lines = [price_line(D("3"), offer(price=D("100.00"), vat=D("0.22")), D("15")),
             price_line(D("3"), offer(price=D("100.00"), vat=D("0.22")), D("15")),
             price_line(D("1"), offer(price=D("1000.00"), vat=D("0")), D("20"))]
    m = compute_margin(lines, complete=True, nmc=D("2000.00"), nmc_with_vat=False)
    assert m.offer_ex_vat == D("1491.82")  # 245.91 * 2 + 1000.00
    assert m.vat_total == D("108.20")
    assert m.offer_with_vat == D("1600.02")
    assert m.cost_ex_vat == D("1218.04")  # 209.02 * 2 + 800.00
    assert m.margin == D("273.78")
    assert m.nmc_ex_vat == D("2000.00") and m.headroom == D("508.18")


@pytest.mark.parametrize("nmc,with_vat,nmc_ex,headroom", [
    # lines: 3000 ex + 660 VAT, 1000 ex exempt -> 4000 ex / 4660 with VAT
    (D("9320.00"), True, "8000.00", "4000.00"),  # НМЦ with VAT, ex-VAT share by the offer's VAT mix
    (D("5000.00"), False, "5000.00", "1000.00"),
    (D("5000.00"), None, None, None),  # VAT basis unknown -> headroom unknown
    (None, True, None, None),
])
def test_headroom_vat_mix(nmc, with_vat, nmc_ex, headroom):
    lines = [price_line(D("3"), offer(price=D("1220.00"), vat=D("0.22")), D("15")),
             price_line(D("1"), offer(price=D("1000.00"), vat=D("0")), D("15"))]
    m = compute_margin(lines, complete=True, nmc=nmc, nmc_with_vat=with_vat)
    assert m.nmc_ex_vat == (D(nmc_ex) if nmc_ex else None)
    assert m.headroom == (D(headroom) if headroom else None)


@pytest.mark.parametrize("off,with_vat,headroom", [
    # basis of a 22% store price not stated -> the offer ex VAT is not established -> headroom unknown
    (offer(price=D("1220.00"), vat=D("0.22"), price_includes_vat=None), False, None),
    (offer(price=D("1220.00"), vat=D("0.22"), price_includes_vat=None), True, None),
    # exempt line: both bases give the same totals
    (offer(price=D("1000.00"), vat=D("0"), price_includes_vat=None), False, "4000.00"),
])
def test_headroom_needs_an_established_basis(off, with_vat, headroom):
    m = compute_margin([price_line(D("1"), off, D("15"))], complete=True, nmc=D("5000.00"), nmc_with_vat=with_vat)
    assert m.headroom == (D(headroom) if headroom else None)


def test_margin_json_carries_inferred_flags():
    inferred = evaluate(view(), GOOD_FACTS, [item(vat=None, price_includes_vat=None)], NOW, CFG).margin.to_json()
    assert inferred["vat_inferred"] is True and inferred["basis_inferred"] is True
    stated = evaluate(view(), GOOD_FACTS, [item()], NOW, CFG).margin.to_json()
    assert stated["vat_inferred"] is False and stated["basis_inferred"] is False


def test_inferred_vat_goes_to_review_and_vendor_vat_clears_it():
    result = evaluate(view(), GOOD_FACTS, [item(vat=None, vendor="Доктор Веб")], NOW, CFG)
    assert "проверка НДС" in result.criteria["C5"].flags and result.review_required
    # vendor-level VAT is still inferred for this offer: the check stays
    known = evaluate(view(), GOOD_FACTS, [item(vat=None, vendor="Доктор Веб")], NOW, CFG,
                     vendor_vat={"Доктор Веб": D("0")})
    assert known.margin.lines[0].vat == D("0") and known.review_required
    assert "проверка НДС" in known.criteria["C5"].flags


@pytest.mark.parametrize("bad", [dict(qty=D("0")), dict(qty=D("-1")), dict(price=D("0")), dict(price=D("-3"))])
def test_unpriceable_line_gives_no_totals_and_no_error(bad):
    result = evaluate(view(), GOOD_FACTS, [item(), item(**bad)], NOW, CFG)
    assert result.margin.offer_ex_vat is None and result.margin.margin is None and result.margin.headroom is None
    assert result.criteria["C5"].state == "unknown" and "проверка SKU" in result.criteria["C5"].flags
    with pytest.raises(ValueError):
        price_line(bad.get("qty", D("1")), offer(price=bad.get("price", D("1"))), D("15"))


def test_non_rub_nmc_has_no_headroom():
    result = evaluate(view(currency="USD", nmc=D("5000")), GOOD_FACTS, [item()], NOW, CFG)
    assert result.margin.headroom is None and result.margin.nmc_ex_vat is None
    assert result.criteria["C5"].state == "unknown" and "USD" in result.criteria["C5"].why
    assert result.margin.margin == D("1500.00")  # the store-side estimate stays


@pytest.mark.parametrize("classify,read_docs,ptype,days", [
    ({"payment_type": "cash", "payment_days": -3}, {"payment_type": "postpay", "payment_days": 5}, "postpay", 5),
    ({"payment_type": "postpay", "payment_days": "10 дней"}, {"payment_days": 10}, "postpay", 10),
    ({"payment_type": "Postpay", "payment_days": 7.0}, None, "postpay", 7),
    ({"payment_days": -1}, None, None, None),
    ({"payment_days": True}, None, None, None),
    ({"payment_days": 2.5}, None, None, None),
])
def test_llm_facts_are_validated_before_merging(classify, read_docs, ptype, days):
    f = Facts.from_analyses(classify, read_docs)
    assert (f.payment_type, f.payment_days) == (ptype, days)


@pytest.mark.parametrize("field,raw,expected", [
    ("contract_format", "свой договор", None), ("contract_format", "supplier_template", "supplier_template"),
    ("tz_complexity", "medium", None), ("tz_complexity", "complex", "complex"),
    ("delivery_days", -2, None), ("kp_validity_min_days", 30, 30),
])
def test_llm_enums_and_counts_are_validated(field, raw, expected):
    assert getattr(Facts.from_result({field: raw}), field) == expected


def test_incomplete_offer_has_no_totals():
    m = compute_margin([price_line(D("1"), offer(), D("15"))], complete=False, nmc=D("5000"), nmc_with_vat=False)
    assert m.offer_ex_vat is None and m.margin is None and m.headroom is None


def test_vendor_discount_from_settings_table():
    cfg = RuleConfig.from_settings(Settings(_env_file=None), {"vendor_discounts": {"доктор веб": 25}})
    assert cfg.discount_for("Доктор Веб") == D("25") and cfg.discount_for("Altova") == D("15")


# ---------------------------------------------------------------- priority and ordering

@pytest.mark.parametrize("hours,u", [
    (None, "0"), (D("24.5"), "1"), (D("48"), "1"), (D("48.01"), "0.6"), (D("96"), "0.6"), (D("96.01"), "0.3"),
])
def test_urgency_steps(hours, u):
    assert urgency(hours) == D(u)


@pytest.mark.parametrize("met,margin,hours,expected", [
    (5, D("30000"), D("40"), "1.0000"),
    (5, D("90000"), D("40"), "1.0000"),  # margin share capped at 1
    (4, D("15000"), D("100"), "0.6200"),  # 0.4 + 0.175 + 0.045
    (3, None, None, "0.3000"),
    (0, D("-500"), D("200"), "0.0450"),  # negative margin counts as 0
    (2, D("10000"), D("60"), "0.4067"),  # 0.2 + 0.11667 + 0.09 = 0.40667 -> 0.4067
])
def test_priority_formula(met, margin, hours, expected):
    assert priority(met, margin, hours, CFG) == D(expected)


def test_rank_order_priority_then_nearest_deadline_then_margin():
    rows = [
        ("low", D("0.5"), NOW + 10 * H, D("100")),
        ("tie-far", D("0.8"), NOW + 90 * H, D("9000")),
        ("tie-near-small", D("0.8"), NOW + 30 * H, D("100")),
        ("tie-near-big", D("0.8"), NOW + 30 * H, D("5000")),
        ("tie-no-deadline", D("0.8"), None, D("99999")),
        ("tie-near-no-margin", D("0.8"), NOW + 30 * H, None),
        ("top", D("0.9"), NOW + 200 * H, None),
    ]
    ordered = [r[0] for r in sorted(rows, key=lambda r: rank_key(r[1], r[2], r[3]))]
    assert ordered == ["top", "tie-near-big", "tie-near-small", "tie-near-no-margin", "tie-far",
                       "tie-no-deadline", "low"]


# ---------------------------------------------------------------- whole evaluation and reason

def test_reason_line_is_deterministic():
    facts = Facts(is_software=True, payment_type="postpay", payment_days=30, contract_format="invoice_only",
                  kp_only=True, msp_only=False, tz_complexity="simple")
    result = evaluate(view(), facts, [item()], NOW, CFG)
    assert result.met == 4
    assert result.reason == "4/5: постоплата 30 дней"
    assert reason_line(result.criteria, result.hard) == result.reason


def test_five_of_five_and_unknowns_listed():
    full = evaluate(view(), GOOD_FACTS, [item()], NOW, CFG)
    assert full.met == 5 and full.reason == "5/5: все условия выполнены" and not full.review_required
    assert full.margin.margin == D("1500.00") and full.margin.headroom == D("190000.00")
    partial = evaluate(view(), Facts(is_software=True, kp_only=True, msp_only=False), [item()], NOW, CFG)
    assert partial.met == 2
    assert partial.reason == ("2/5: условия оплаты не раскрыты; формат договора не раскрыт; "
                              "сложность ТЗ не оценена")


def test_evaluate_hard_fail_excludes_and_hard_unknown_goes_to_review():
    failed = evaluate(view(msp_only=None), Facts(msp_only=True), [item()], NOW, CFG)
    assert failed.excluded_reason and "МСП" in failed.excluded_reason
    review = evaluate(view(procedure_type=None), replace(GOOD_FACTS, kp_only=None),
                      [item()], NOW, CFG)
    assert review.excluded_reason is None and review.review_required
    assert "на проверку" in review.reason


def test_on_request_price_sets_manual_flag_and_review():
    result = evaluate(view(), GOOD_FACTS, [item(), item(on_request=True, price=None)], NOW, CFG)
    assert result.criteria["C5"].state == "unknown" and "ручная цена" in result.criteria["C5"].flags
    assert result.review_required and "ручная цена" in result.reason
    assert result.met == 4


def test_an_out_of_band_tier_keeps_five_of_five_and_shows_the_price_check():
    tiered = replace(item(), tier_out_of_band=True)
    result = evaluate(view(), GOOD_FACTS, [item(), tiered], NOW, CFG)
    c5 = result.criteria["C5"]
    assert c5.state == "pass" and result.met == 5 and not result.review_required
    assert "тир вне прайса - проверьте цену" in c5.why
    assert "тир по количеству вне прайса - проверьте цену" in c5.flags
    assert result.reason == "5/5: все условия выполнены"


# ---------------------------------------------------------------- stage handlers on the real schema

async def _seed(session, *, nmc=D("200000.00"), msp_only=False, deadline=NOW + 100 * H, classify=None,
                offer_kw=None, conf=D("0.95")):
    from mprobot.db.models import Analysis, CatalogSku, Lot, LotItem, Match, Platform

    session.add(Platform(name="fixture", title="F", transport="direct"))
    await session.flush()
    lot = Lot(platform="fixture", external_id="L1", url="https://f/1", title="Лицензии Kaspersky Endpoint Security",
              nmc=nmc, nmc_with_vat=False, currency="RUB", kp_deadline=deadline,
              procedure_type="Запрос котировок", msp_only=msp_only, content_hash="h1", stage=stages.COLLECTED,
              evidence={"payment_text": {"quote": "Предоплата 100%", "source": "listing"}})
    session.add(lot)
    await session.flush()
    li = LotItem(lot_id=lot.id, position=0, name="KES 1 год", qty=D("10"), unit="шт")
    sku = CatalogSku(offer_id="O1", sku="KL1", sku_norm="KL1", vendor="«Лаборатория Касперского»", name="KES",
                     **({"price": D("1000.00"), "vat": D("0"), "price_includes_vat": True} | (offer_kw or {})))
    session.add_all([li, sku])
    await session.flush()
    session.add(Match(lot_item_id=li.id, offer_id="O1", sku="KL1", confidence=conf, method="llm",
                      needs_check=False))
    if classify is not None:
        session.add(Analysis(lot_id=lot.id, task="classify", result=classify, prompt_version="v1", lot_hash="h1"))
    await session.flush()
    return lot


CLASSIFY_OK = {"is_software": True, "payment_type": "prepay", "contract_format": "invoice_only",
               "kp_only": True, "msp_only": False}


async def test_prefilter_stage_writes_hard_checks_and_excludes(db_session):
    from mprobot.core.stage_rules import prefilter_stage

    lot = await _seed(db_session, nmc=D("1200000.00"))
    await prefilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.EXCLUDED and "выше лимита" in lot.excluded_reason
    assert lot.hard_checks["H2"] == "fail" and lot.hard_checks["H1"] == "pass"
    await db_session.flush()  # the excluded_has_reason CHECK holds


async def test_prefilter_stage_passes_unknowns_on(db_session):
    from mprobot.core.stage_rules import prefilter_stage

    lot = await _seed(db_session, nmc=None, msp_only=None)
    await prefilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.PREFILTERED and lot.excluded_reason is None
    assert lot.hard_checks["H2"] == "unknown" and lot.hard_checks["H4"] == "unknown"


async def test_score_stage_writes_one_deal_and_is_idempotent(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal

    lot = await _seed(db_session, classify={**CLASSIFY_OK, "payment_type": "postpay", "payment_days": 30})
    settings = Settings(_env_file=None)
    await score_stage(db_session, lot, settings, now=NOW)
    lot.stage = stages.MATCHED
    await score_stage(db_session, lot, settings, now=NOW)
    await db_session.flush()
    deals = (await db_session.execute(select(Deal))).scalars().all()
    assert len(deals) == 1
    deal = deals[0]
    assert lot.stage == stages.SCORED  # an unknown criterion lowers x/5, it is not a review reason
    assert deal.met == 3 and deal.criteria["C1"]["state"] == "fail"
    assert deal.criteria["C1"]["evidence"]["quote"] == "Предоплата 100%"
    assert deal.offer_ex_vat == D("10000.00") and deal.cost_ex_vat == D("8500.00") and deal.margin == D("1500.00")
    assert deal.headroom == D("190000.00")
    assert deal.reason.startswith("3/5: постоплата 30 дней; сложность ТЗ не оценена")
    assert deal.priority == priority(3, D("1500.00"), D("100"), CFG)
    assert deal.lot_hash == "h1"


async def test_score_stage_clean_lot_is_scored_not_review(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Analysis, Deal

    lot = await _seed(db_session, classify=CLASSIFY_OK)
    docs = {"tz_complexity": "simple", "payment_type": "postpay"}
    db_session.add(Analysis(lot_id=lot.id, task="read_docs", result=docs, prompt_version="v1", lot_hash="h1"))
    await db_session.flush()
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert lot.stage == stages.SCORED and deal.met == 5 and not deal.review_required
    assert deal.criteria["C1"]["state"] == "pass"  # read_docs only fills gaps, never overrides classify


async def test_score_stage_out_of_band_tier_match_stays_five_of_five_and_scored(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Analysis, Deal, Match

    lot = await _seed(db_session, classify=CLASSIFY_OK)
    db_session.add(Analysis(lot_id=lot.id, task="read_docs", result={"tz_complexity": "simple"},
                            prompt_version="v1", lot_hash="h1"))
    match = (await db_session.execute(select(Match))).scalar_one()
    match.shortlist = [{"offer_id": "O1", "sku": "KL1", "tier_out_of_band": True}]
    await db_session.flush()
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert lot.stage == stages.SCORED and deal.met == 5 and not deal.review_required
    c5 = deal.criteria["C5"]
    assert c5["state"] == "pass" and "тир вне прайса - проверьте цену" in c5["why"]
    assert c5["flags"] == ["тир по количеству вне прайса - проверьте цену"]


async def test_score_stage_on_request_offer_is_manual_price(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal

    lot = await _seed(db_session, classify=CLASSIFY_OK, offer_kw={"price": None, "on_request": True})
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert deal.criteria["C5"]["state"] == "unknown" and "ручная цена" in deal.criteria["C5"]["flags"]
    assert deal.review_required and lot.stage == stages.REVIEW and deal.margin is None


async def _deal_with_quote(db_session, lot):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal, Quote

    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    db_session.add(Quote(deal_id=deal.id, revision=1, lot_hash="h1"))
    await db_session.flush()
    return deal


async def test_score_stage_hard_fail_excludes_the_lot_and_keeps_deal_and_quotes(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal, Quote

    lot = await _seed(db_session, classify=CLASSIFY_OK)
    await _deal_with_quote(db_session, lot)
    lot.stage = stages.MATCHED
    lot.msp_only = True
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    await db_session.flush()
    assert lot.stage == stages.EXCLUDED and "МСП" in lot.excluded_reason
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert deal.met is None and deal.priority is None and not deal.review_required
    assert "МСП" in deal.reason
    assert (await db_session.execute(select(func.count()).select_from(Quote))).scalar_one() == 1


async def test_score_stage_hard_fail_without_a_deal_creates_none(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal

    lot = await _seed(db_session, classify=CLASSIFY_OK, msp_only=True)
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    await db_session.flush()
    assert lot.stage == stages.EXCLUDED
    assert (await db_session.execute(select(func.count()).select_from(Deal))).scalar_one() == 0


async def test_prefilter_stage_exclusion_keeps_an_existing_deal(db_session):
    from mprobot.core.stage_rules import prefilter_stage
    from mprobot.db.models import Deal, Quote

    lot = await _seed(db_session, classify=CLASSIFY_OK)
    await _deal_with_quote(db_session, lot)
    lot.nmc = D("1200000.00")
    await prefilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    await db_session.flush()
    assert lot.stage == stages.EXCLUDED
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert deal.met is None and deal.priority is None and "выше лимита" in deal.reason
    assert (await db_session.execute(select(func.count()).select_from(Quote))).scalar_one() == 1


async def test_score_stage_uses_vendor_vat_stated_by_the_catalog(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import CatalogSku, Deal

    lot = await _seed(db_session, classify=CLASSIFY_OK, offer_kw={"vat": None, "price_includes_vat": None})
    db_session.add_all([CatalogSku(offer_id=f"K{i}", sku=f"K{i}", sku_norm=f"K{i}", vendor="«Лаборатория Касперского»",
                                   name="KES", price=D("10"), vat=D("0")) for i in range(3)])
    await db_session.flush()
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    # vendor VAT 0 -> the basis does not matter, offer ex VAT = 10 000; the VAT is still inferred -> review
    assert deal.offer_ex_vat == D("10000.00") and deal.headroom == D("190000.00")
    assert deal.criteria["_margin"]["vat_inferred"] is True and "проверка НДС" in deal.criteria["C5"]["flags"]
    assert lot.stage == stages.REVIEW and deal.review_required


async def test_score_stage_ignores_analyses_of_an_older_lot_version(db_session):
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Deal

    lot = await _seed(db_session, classify={**CLASSIFY_OK, "payment_type": "postpay", "payment_days": 60})
    lot.content_hash = "h2"
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert deal.criteria["C1"]["state"] == "unknown"


async def test_handlers_plug_into_the_worker(session_factory):
    from sqlalchemy import update

    from mprobot.core.stage_rules import prefilter_stage
    from mprobot.db.models import Lot, Platform
    from mprobot.sources.registry import load_descriptors
    from mprobot.worker import Worker

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": prefilter_stage},
                    descriptors={"fixture": load_descriptors()["fixture"]})
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    async with session_factory() as s:
        lots = (await s.execute(select(Lot))).scalars().all()
    assert lots and all(lot.stage_error is None for lot in lots)
    assert all(lot.stage in (stages.PREFILTERED, stages.EXCLUDED) and "H1" in lot.hard_checks for lot in lots)


def test_okpd2_norm_structure():
    from mprobot.core.score import okpd2_norm

    for good in ("58", "58.2", "58.29", "58.29.3", "58.29.31", "58.29.31.000", "62.01.11.000"):
        assert okpd2_norm(good) == good
    for bad in ("17.123", "58.29.31.00", "5829", "58..29", "00.00", "-", ""):
        assert okpd2_norm(bad) is None


# ---------------------------------------------------------------- hard filters again before matching (docs_read)

async def _docs_read_lot(session, **kw):
    lot = await _seed(session, **kw)
    lot.stage = stages.DOCS_READ
    await session.flush()
    return lot


async def test_hardfilter_excludes_on_a_fact_read_from_docs(db_session):
    from mprobot.core.stage_rules import hardfilter_stage
    from mprobot.db.models import Analysis

    lot = await _docs_read_lot(db_session, msp_only=None, classify=CLASSIFY_OK | {"msp_only": None, "kp_only": None})
    db_session.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="v1", lot_hash="h1",
                            result={"msp_only": True}))
    await db_session.flush()
    await hardfilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.EXCLUDED and "только для МСП" in lot.excluded_reason
    assert lot.hard_checks["H4"] == "fail"
    await db_session.flush()


async def test_hardfilter_excludes_when_the_procedure_needs_more_than_a_kp(db_session):
    from mprobot.core.stage_rules import hardfilter_stage

    lot = await _docs_read_lot(db_session, classify=CLASSIFY_OK | {"kp_only": False})
    await hardfilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.EXCLUDED and lot.hard_checks["H3"] == "fail"


async def test_hardfilter_lets_passes_and_unknowns_go_on_to_matching(db_session):
    from mprobot.core.stage_rules import hardfilter_stage

    lot = await _docs_read_lot(db_session, msp_only=None, classify=CLASSIFY_OK | {"msp_only": None})
    await hardfilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.DOCS_READ and lot.excluded_reason is None
    assert lot.hard_checks["H4"] == "unknown" and lot.hard_checks["H3"] == "pass"


async def test_hardfilter_ignores_analyses_of_an_older_lot_version(db_session):
    from mprobot.core.stage_rules import hardfilter_stage

    lot = await _docs_read_lot(db_session, classify=CLASSIFY_OK | {"kp_only": False})
    lot.content_hash = "h2"
    await hardfilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.DOCS_READ


async def test_the_worker_runs_hardfilter_before_match_and_skips_match_on_exclusion(session_factory):
    from mprobot.core.stage_rules import hardfilter_stage
    from mprobot.db.models import Lot
    from mprobot.worker import PRE_STEP_HOOKS, Worker, chain_hook

    assert PRE_STEP_HOOKS == {"match": "mprobot.core.stage_rules:hardfilter_stage"}
    matched = []

    async def match(session, lot, settings):
        matched.append(lot.id)
        lot.stage = stages.MATCHED

    future = datetime.now(UTC) + timedelta(days=5)
    async with session_factory() as s, s.begin():
        bad = await _docs_read_lot(s, deadline=future, classify=CLASSIFY_OK | {"kp_only": False})
        bad_id = bad.id
    async with session_factory() as s, s.begin():
        from mprobot.db.models import Lot as LotRow
        good = LotRow(platform="fixture", external_id="L2", url="https://f/2", title="Лицензии Kaspersky",
                      nmc=D("1000.00"), currency="RUB", kp_deadline=future, content_hash="g1",
                      stage=stages.DOCS_READ)
        s.add(good)
        await s.flush()
        good_id = good.id

    worker = Worker(Settings(_env_file=None), session_factory, descriptors={},
                    handlers={"match": chain_hook(hardfilter_stage, match)})
    await worker.run_step(stages.STEP_BY_NAME["match"])
    async with session_factory() as s:
        assert (await s.get(Lot, bad_id)).stage == stages.EXCLUDED
        assert (await s.get(Lot, good_id)).stage == stages.MATCHED
    assert matched == [good_id]


def test_build_handlers_puts_the_hardfilter_in_front_of_match(tmp_path, monkeypatch):
    import sys

    from mprobot.worker import build_handlers

    (tmp_path / "lane_match_x.py").write_text("async def match_stage(session, lot, settings): ...\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        handlers = build_handlers({"match": "lane_match_x:match_stage"})
    finally:
        sys.modules.pop("lane_match_x", None)
    assert handlers["match"].__wrapped_hook__ == "mprobot.core.stage_rules:hardfilter_stage"


async def test_score_stage_reads_read_docs_facts_in_the_stage_shape(db_session):
    """read_docs_stage stores {"facts": {...}, "docs": [...], "status": ...}: scoring must read the nested facts."""
    from mprobot.core.stage_rules import score_stage
    from mprobot.db.models import Analysis, Deal

    lot = await _seed(db_session, classify={**CLASSIFY_OK, "contract_format": None})
    docs = {"status": "ok", "docs": [], "filled_from_docs": ["contract_format"],
            "facts": {"tz_complexity": "simple", "contract_format": "supplier_template", "payment_type": "prepay"}}
    db_session.add(Analysis(lot_id=lot.id, task="read_docs", result=docs, prompt_version="v1", lot_hash="h1"))
    await db_session.flush()
    await score_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert deal.criteria["C3"]["state"] == "pass"
    assert deal.criteria["C2"]["state"] == "pass" and deal.met == 5
