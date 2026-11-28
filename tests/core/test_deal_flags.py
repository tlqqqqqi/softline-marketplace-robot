"""Three «Дополнительные условия» chips: the lot card where a platform states them, else the read documents
(only with a verbatim quote), else «не раскрыто»."""

from __future__ import annotations

import pytest

from mprobot.core.deal_flags import NO, UNKNOWN, YES, derive


def _by(flags):
    return {f.key: f for f in flags}


def _read(*quotes, facts=None, status="ok", field_quotes=()):
    return {"status": status, "facts": facts or {},
            "conditions": [{"text": "условие", "quote": q, "name": "Договор.docx", "url": "https://fixture.example/d"}
                           for q in quotes],
            "quotes": [{"field": f, "quote": q, "name": "ТЗ.pdf", "url": "https://fixture.example/t"}
                       for f, q in field_quotes]}


def test_nothing_known_is_unknown_in_order():
    flags = derive({}, None)
    assert [f.key for f in flags] == ["delivery_included", "no_counter_terms", "extra_requirements"]
    assert [f.label for f in flags] == ["Доставка включена", "Без встречных условий", "Дополнительные требования"]
    assert all(f.state == UNKNOWN and f.source is None and f.quote is None and f.hint for f in flags)


def test_card_values_win_over_documents():
    raw = {"card_conditions": {"delivery_included": {"value": False, "quote": "самовывоз"},
                               "extra_requirements": {"value": True, "quote": "Установка"}}}
    flags = _by(derive(raw, _read("Цена включает стоимость доставки")))
    assert (flags["delivery_included"].state, flags["delivery_included"].source) == (NO, "card")
    assert flags["delivery_included"].quote == "самовывоз"
    assert (flags["extra_requirements"].state, flags["extra_requirements"].quote) == (YES, "Установка")
    assert flags["no_counter_terms"].state == UNKNOWN


@pytest.mark.parametrize(("quote", "state"), [
    ("Цена договора включает стоимость доставки до места поставки", YES),
    ("Доставка товара осуществляется силами и за счёт Поставщика", YES),
    ("Стоимость доставки не включена в цену и оплачивается отдельно", NO),
    ("Самовывоз со склада Поставщика", NO),
    ("Поставка в течение 10 рабочих дней", UNKNOWN),
])
def test_delivery_from_document_quotes(quote, state):
    f = _by(derive({}, _read(quote)))["delivery_included"]
    assert f.state == state
    if state != UNKNOWN:
        assert f.source == "docs" and f.quote == quote and f.source_name == "Договор.docx"


@pytest.mark.parametrize(("quote", "state"), [
    ("Встречные предложения участников не допускаются", YES),
    ("КП принимается только на условиях заказчика", YES),
    ("Участник вправе предложить встречные условия поставки", NO),
    ("Оплата в течение 7 дней", UNKNOWN),
])
def test_counter_terms_from_document_quotes(quote, state):
    assert _by(derive({}, _read(quote)))["no_counter_terms"].state == state


def test_extra_requirements_from_tz_flags_with_their_quote():
    read = _read(facts={"training": True, "onsite_work": False},
                 field_quotes=[("training", "Обучение 10 сотрудников заказчика")])
    f = _by(derive({}, read))["extra_requirements"]
    assert (f.state, f.source, f.quote, f.source_name) == (YES, "docs", "Обучение 10 сотрудников заказчика", "ТЗ.pdf")


def test_extra_requirements_flag_without_a_quote_is_not_trusted():
    assert _by(derive({}, _read(facts={"training": True})))["extra_requirements"].state == UNKNOWN


def test_extra_requirements_from_a_certificate_condition():
    f = _by(derive({}, _read("Наличие сертификата ФСТЭК России на поставляемое ПО")))["extra_requirements"]
    assert f.state == YES and f.quote.startswith("Наличие сертификата ФСТЭК")


def test_all_tz_flags_false_after_a_read_is_no():
    facts = dict.fromkeys(("onsite_work", "training", "integration", "custom_development",
                           "extra_requirements_over_5_pages"), False)
    assert _by(derive({}, _read(facts=facts)))["extra_requirements"].state == NO
    # the same facts without a successful read are not a «нет»
    assert _by(derive({}, _read(facts=facts, status="failed")))["extra_requirements"].state == UNKNOWN


@pytest.mark.parametrize(("quotes", "state"), [
    (("Монтаж не требуется",), NO),
    (("Пусконаладочные работы не предусмотрены",), NO),
    (("Поставка без монтажа",), NO),
    (("Обучение персонала не нужно",), NO),
    (("Монтаж не требуется", "Наличие сертификата ФСТЭК России на поставляемое ПО"), YES),
    (("Монтаж оборудования силами поставщика",), YES),
])
def test_negated_extra_requirements_are_no(quotes, state):
    assert _by(derive({}, _read(*quotes)))["extra_requirements"].state == state


@pytest.mark.parametrize("quote", ["Доставка не требуется", "Поставка без доставки"])
def test_negated_delivery_is_no(quote):
    assert _by(derive({}, _read(quote)))["delivery_included"].state == NO


def test_supplier_delivery_on_the_card_says_nothing_about_the_price():
    """A stored СберB2B card «доставка поставщиком» is the delivery method, not «included in the price»."""
    raw = {"card_conditions": {"delivery_included": {"value": True, "quote": "способ получения: доставка поставщиком"}}}
    assert _by(derive(raw, None))["delivery_included"].state == UNKNOWN
    assert _by(derive(raw, _read("Цена договора включает стоимость доставки")))["delivery_included"].state == YES
