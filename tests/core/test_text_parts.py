"""One helper drops repeated parts of a joined card field («адрес | адрес»), at the join and at display time."""

import pytest

from mprobot.core.text_parts import dedupe_parts, join_unique


@pytest.mark.parametrize(("raw", "clean"), [
    ("г Калининград, пл Гуськова, д 1 | г Калининград, пл Гуськова, д 1", "г Калининград, пл Гуськова, д 1"),
    ("АО «Янтарь» | ао  «ЯНТАРЬ» | ООО Ромашка", "АО «Янтарь» | ООО Ромашка"),
    ("г Томск, пр Мира 70; Г ТОМСК,  пр Мира 70.; в течение 5 дней", "г Томск, пр Мира 70; в течение 5 дней"),
    ("г Москва; г Москва, ул Ленина 1", "г Москва; г Москва, ул Ленина 1"),  # different parts stay
    ("Оплата 100% | в течение 10 рабочих дней", "Оплата 100% | в течение 10 рабочих дней"),
    ("одна часть", "одна часть"),
])
def test_dedupe_parts(raw, clean):
    assert dedupe_parts(raw) == clean


def test_dedupe_parts_keeps_empty_values():
    assert dedupe_parts(None) is None
    assert dedupe_parts("") == ""


def test_join_unique_skips_empty_and_repeated_parts():
    assert join_unique(["г Калининград, д 1", None, " г  калининград, д 1 ", "", "5 дней"], "; ") == \
        "г Калининград, д 1; 5 дней"
    assert join_unique([None, ""], "; ") is None


def test_sberb2b_delivery_lists_a_repeated_delivery_point_once():
    from mprobot.sources.platforms._sberb2b import _delivery

    point = {"builded_string": "г Калининград, пл Гуськова, д 1", "timing_type": "relative",
             "relative_days_type": "working", "days_from": 5, "days_to": 5}
    text, days = _delivery({"builded_string_from_deliveries": "г Калининград, пл Гуськова, д 1",
        "condition_deliveries": [point, {**point, "builded_string": "Г КАЛИНИНГРАД, пл Гуськова, д 1"}]})
    assert (text, days) == ("г Калининград, пл Гуськова, д 1, в течение 5 рабочих дней", 5)
