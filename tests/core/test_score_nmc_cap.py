"""Owner decisions on scoring: C5 passes when our cost after the vendor discount fits the НМЦ even though the
catalog list price does not (the КП is then priced at the НМЦ), and H4 passes for СберB2B small-volume purchases."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from mprobot.core.margin import Offer
from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import (
    FLAG_NMC_CAPPED,
    INFO_FLAGS,
    PASS,
    Facts,
    ItemMatch,
    LotView,
    evaluate,
    hard_filters,
)

NOW = datetime(2030, 3, 1, 12, 0, tzinfo=UTC)
FACTS = Facts(is_software=True, payment_type="prepay", contract_format="invoice_only", kp_only=True,
              msp_only=False, tz_complexity="simple")

# СберB2B lot 43005583: Kaspersky KL4413RATFR x750, 542,21 ₽ ex VAT + 22% = 496 122,15 ₽ vs НМЦ 491 167,50 ₽ with VAT
JURY_NMC = D("491167.50")


def jury_lot(**kw) -> LotView:
    base = dict(title="Kaspersky Endpoint Security для бизнеса", nmc=JURY_NMC, nmc_with_vat=True, currency="RUB",
                kp_deadline=NOW + timedelta(days=5), msp_only=False,
                items=(("Kaspersky Endpoint Security KL4413RATFR", D("750"), None),))
    base.update(kw)
    return LotView.build(**base)


def jury_items() -> list[ItemMatch]:
    off = Offer(offer_id="kl", sku="KL4413RATFR", vendor="Kaspersky", price=D("542.21"), vat=D("0.22"),
                price_includes_vat=False)
    return [ItemMatch(name="KES", qty=D("750"), matched=True, offer=off, confidence=D("0.95"), needs_check=False)]


def test_jury_lot_list_above_nmc_but_cost_within_passes_c5_with_remark():
    res = evaluate(jury_lot(), FACTS, jury_items(), NOW, RuleConfig())
    c5 = res.criteria["C5"]
    assert c5.state == PASS, c5.why
    assert "цена каталога выше НМЦ - КП по НМЦ" in c5.why
    assert FLAG_NMC_CAPPED in c5.flags and FLAG_NMC_CAPPED in INFO_FLAGS
    assert res.review_required is False  # the flag is informational
    m = res.margin
    assert m.capped_to_nmc is True
    assert m.offer_with_vat == JURY_NMC  # revenue is the НМЦ, not the list price
    assert m.cost_ex_vat == D("345658.88")  # 406 657,50 ex VAT minus the default 15%
    assert m.margin == m.offer_ex_vat - m.cost_ex_vat and m.offer_ex_vat < D("406657.50")
    assert m.headroom == 0


def test_cost_above_nmc_still_fails_c5():
    res = evaluate(jury_lot(), FACTS, jury_items(), NOW, RuleConfig(default_discount_pct=D("0")))
    c5 = res.criteria["C5"]
    assert c5.state == "fail"
    assert "выше НМЦ" in c5.why and FLAG_NMC_CAPPED not in c5.flags
    assert res.margin.capped_to_nmc is False


def test_vendor_discount_from_settings_decides_the_cost():
    cfg = RuleConfig(default_discount_pct=D("0"), vendor_discount_pct={"kaspersky": D("20")})
    assert evaluate(jury_lot(), FACTS, jury_items(), NOW, cfg).criteria["C5"].state == PASS


def test_unknown_nmc_vat_basis_keeps_todays_fail():
    res = evaluate(jury_lot(nmc=D("400000"), nmc_with_vat=None), FACTS, jury_items(), NOW, RuleConfig())
    assert res.criteria["C5"].state == "fail" and res.margin.capped_to_nmc is False


def test_unknown_store_basis_keeps_todays_behaviour():
    off = Offer(offer_id="kl", sku="KL", vendor="Kaspersky", price=D("661.50"), vat=D("0.22"),
                price_includes_vat=None)
    items = [ItemMatch(name="KES", qty=D("750"), matched=True, offer=off, confidence=D("0.95"), needs_check=False)]
    res = evaluate(jury_lot(nmc=D("400000")), FACTS, items, NOW, RuleConfig())
    assert res.criteria["C5"].state != PASS and res.margin.capped_to_nmc is False


# ---------------------------------------------------------------- H4 on СберB2B

@pytest.mark.parametrize("feed,msp,raw_msp,facts,state", [
    ("sberb2b", None, None, None, "pass"),
    ("sberb2b", True, None, None, "fail"),
    ("sberb2b", None, True, None, "fail"),  # raw is_smp / msp_only from the listing or card
    ("sberb2b", None, None, Facts(msp_only=True), "fail"),
    ("sberb2b", False, None, None, "pass"),
    ("utp", None, None, None, "unknown"),
    (None, None, None, None, "unknown"),
    (None, None, True, None, "unknown"),  # other platforms do not read raw flags
])
def test_h4_sberb2b(feed, msp, raw_msp, facts, state):
    lot = jury_lot(msp_only=msp, feed=feed, raw_msp_only=raw_msp)
    h4 = hard_filters(lot, facts, NOW, RuleConfig())["H4"]
    assert h4.state == state, h4.why
    if feed == "sberb2b" and state == "pass" and msp is None:
        assert h4.why == "СберB2B: закупка малого объёма, открыта любым поставщикам"
        assert h4.evidence["source"] == "card"


class _Row:
    def __init__(self, raw):
        self.title, self.nmc, self.nmc_with_vat, self.currency = "Лицензии", None, None, "RUB"
        self.kp_deadline = self.procedure_type = self.msp_only = None
        self.evidence, self.raw = {}, raw


@pytest.mark.parametrize("raw,state", [
    ({"feed": "sberb2b"}, "pass"),
    ({"feed": "sberb2b", "is_smp": True}, "fail"),
    ({"feed": "sberb2b", "msp_only": True}, "fail"),
    ({"feed": "utp"}, "unknown"),
    (None, "unknown"),
])
def test_h4_reads_the_lot_row_raw(raw, state):
    view = LotView.from_row(_Row(raw), [])
    assert hard_filters(view, None, NOW, RuleConfig())["H4"].state == state
