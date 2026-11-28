"""The daily mail carries the deal list, the Excel and the КП files only: no purchase conditions, no document
summaries (those live on the deal page «Дополнительные условия»)."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from mprobot.config import Settings
from mprobot.notify.daily import render_body, render_html, render_test_body

DELIVERY = "г Калининград, пл Гуськова, д 1, в течение 5 рабочих дней"
VALIDITY = "КП действует не ранее чем до 30.12.2026"
REQUIREMENTS = "Требуется сертификат ФСТЭК России"
CONDITION = "Пени 0,1% в день за просрочку"
SUMMARY = "Проект договора поставки: пени за просрочку."


def _pair():
    lot = SimpleNamespace(id=1, title="Kaspersky для интернет-шлюзов", platform="sberb2b", external_id="43005583",
                          url="https://sberb2b.example/43005583", nmc=Decimal("491167.50"), delivery_text=DELIVERY,
                          kp_validity_text=VALIDITY, requirements_text=REQUIREMENTS,
                          payment_text="предоплата 100%", contract_text="по договору", customer_name='АО "Янтарь" & Co',
                          kp_deadline=datetime(2026, 10, 14, 12, tzinfo=UTC), raw={"feed_title": "СберB2B"})
    deal = SimpleNamespace(id=7, met=5, margin=Decimal("12000"), reason="5/5: все условия выполнены",
                           extra_conditions={"conditions": [{"text": CONDITION}],
                                             "doc_summaries": [{"summary": SUMMARY}]})
    return lot, deal


def test_daily_body_lists_deals_without_conditions_or_summaries():
    settings = Settings(_env_file=None)
    body = render_body(settings, datetime(2026, 11, 28, tzinfo=UTC), [_pair()], [])
    assert "Kaspersky для интернет-шлюзов" in body and "5/5" in body
    for text in (DELIVERY, VALIDITY, REQUIREMENTS, CONDITION, SUMMARY, "Гуськова", "ФСТЭК", "Дополнительные условия"):
        assert text not in body


def test_test_mail_body_has_no_conditions_either():
    body = render_test_body(Settings(_env_file=None), [_pair()], [])
    for text in (DELIVERY, VALIDITY, REQUIREMENTS, CONDITION, SUMMARY):
        assert text not in body


def test_daily_html_has_a_block_per_deal_with_escaped_values_and_no_conditions():
    settings = Settings(_env_file=None, public_base_url="https://stand.test")
    page = render_html(settings, datetime(2026, 11, 28, tzinfo=UTC), [_pair()], [])
    assert "Сводка робота за 28.11.2026" in page and "<b>1</b>" in page
    assert "5/5</span>" in page and "СберB2B, № 430\u2060055\u206083" in page
    assert "АО &quot;Янтарь&quot; &amp; Co" in page and "<b>491 167,50 ₽</b>" in page
    assert 'href="https://stand.test/deals/7"' in page and ">Источник</a>" in page
    for text in (DELIVERY, VALIDITY, REQUIREMENTS, CONDITION, SUMMARY):
        assert text not in page
