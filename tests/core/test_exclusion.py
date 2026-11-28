"""Exclusion categories for the archive and the manager's «вернуть в сделки» override."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.exclusion import CATEGORIES, category, restore_lot, waived_codes
from mprobot.core.prefilter import prefilter
from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import Facts, LotView, evaluate, hard_checks_json

NOW = datetime(2030, 3, 1, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)


@pytest.mark.parametrize("reason,hard,expected", [
    ("НМЦ 1 200 000 ₽ выше лимита 1 000 000 ₽", {"H2": "fail"}, "nmc"),
    ("НМЦ 1 200 000 ₽ выше лимита 1 000 000 ₽", {}, "nmc"),
    ("дедлайн прошёл", {"H5": "fail"}, "deadline"),
    ("дедлайн через 5 ч, нужен запас 24 ч", {}, "deadline"),
    ("не ПО: ОКПД2 26.20.11, признаков ПО нет", {"H1": "fail"}, "not_software"),
    ("не ПО по классификации", {}, "not_software"),
    ("H1: не ПО", {}, "not_software"),
    ("нужны документы сверх КП (конкурсная процедура)", {"H3": "fail"}, "tender"),
    ("нужны документы сверх КП (конкурсная процедура)", {}, "tender"),
    ("закупка только для МСП", {"H4": "fail"}, "msp"),
    ("закупка только для МСП", {}, "msp"),
    ("что-то ещё", {}, "other"),
    ("", None, "other"),
    # two fails: the hard check order decides (H1 first)
    ("не ПО по классификации; НМЦ 2 000 000 ₽ выше лимита 1 000 000 ₽", {"H1": "fail", "H2": "fail"},
     "not_software"),
])
def test_category_from_real_reasons(reason, hard, expected):
    assert category(reason, hard) == expected


def test_categories_have_the_archive_labels_in_order():
    assert [c.label for c in CATEGORIES] == [
        "НМЦ больше лимита", "Дедлайн / не успеваем", "Не ПО", "Конкурс, не КП", "Только МСП", "Убрано вручную",
        "Другое"]


def _view(**kw) -> LotView:
    base = dict(title="Поставка лицензий Kaspersky Endpoint Security", nmc=D("1200000.00"), nmc_with_vat=True,
                currency="RUB", kp_deadline=NOW + 100 * H, procedure_type="Запрос КП", msp_only=False,
                items=(("Kaspersky Endpoint Security, 1 год", D("10"), None),))
    return LotView.build(**(base | kw))


def test_waived_fail_does_not_exclude_but_stays_a_fail():
    cfg = RuleConfig()
    assert prefilter(_view(), NOW, cfg).excluded
    pre = prefilter(_view(), NOW, cfg, waived=frozenset({"H2"}))
    assert not pre.excluded and pre.checks["H2"].state == "fail"
    assert pre.hard_checks["_manual"] == ["H2"]
    # a fail the manager did not waive still excludes
    assert prefilter(_view(msp_only=True), NOW, cfg, waived=frozenset({"H2"})).excluded

    facts = Facts(is_software=True, kp_only=True, msp_only=False)
    res = evaluate(_view(), facts, [], NOW, cfg, waived=frozenset({"H2"}))
    assert res.excluded_reason is None and res.review_required
    assert "возвращено вручную" in res.reason
    assert hard_checks_json(res.hard, frozenset({"H2"}))["H2"] == "fail"


def test_waived_codes_reads_the_raw_override():
    assert waived_codes({"manual_restore": {"codes": ["H2", "bogus"]}}) == frozenset({"H2"})
    assert waived_codes({}) == frozenset() and waived_codes(None) == frozenset()


async def _lot(session, **kw):
    from mprobot.db.models import Lot, LotItem, Platform

    session.add(Platform(name="fixture", title="F", transport="direct"))
    await session.flush()
    lot = Lot(platform="fixture", external_id="L1", url="https://f/1", title="Лицензии Kaspersky Endpoint Security",
              nmc=D("1200000.00"), nmc_with_vat=False, currency="RUB", kp_deadline=NOW + 100 * H,
              procedure_type="Запрос котировок", msp_only=False, content_hash="h1", stage=stages.COLLECTED,
              raw={"card": 1}, **kw)
    session.add(lot)
    await session.flush()
    session.add(LotItem(lot_id=lot.id, position=0, name="KES 1 год", qty=D("10"), unit="шт"))
    await session.flush()
    return lot


async def test_restore_then_rescore_keeps_the_lot_in_the_pipeline(db_session):
    from mprobot.core.stage_rules import prefilter_stage, score_stage
    from mprobot.db.models import Deal

    settings = Settings(_env_file=None)
    lot = await _lot(db_session)
    await prefilter_stage(db_session, lot, settings, now=NOW)
    assert lot.stage == stages.EXCLUDED

    assert await restore_lot(db_session, lot, by="jury", now=NOW) is True
    assert lot.stage == stages.COLLECTED and lot.excluded_reason is None
    mr = lot.raw["manual_restore"]
    assert mr["by"] == "jury" and mr["codes"] == ["H2"] and "выше лимита" in mr["reason"]
    assert lot.raw["card"] == 1
    assert await restore_lot(db_session, lot, by="jury", now=NOW) is False  # idempotent: nothing to do
    await db_session.flush()

    await prefilter_stage(db_session, lot, settings, now=NOW)
    assert lot.stage == stages.PREFILTERED
    assert lot.hard_checks["H2"] == "fail" and lot.hard_checks["_manual"] == ["H2"]

    lot.stage = stages.MATCHED
    await score_stage(db_session, lot, settings, now=NOW)
    await db_session.flush()
    assert lot.stage == stages.REVIEW and lot.excluded_reason is None
    deal = (await db_session.execute(select(Deal))).scalar_one()
    assert "возвращено вручную" in deal.reason and deal.review_required

    # a new fail the manager did not waive still excludes
    lot.stage = stages.MATCHED
    lot.msp_only = True
    await score_stage(db_session, lot, settings, now=NOW)
    assert lot.stage == stages.EXCLUDED and "МСП" in lot.excluded_reason


async def test_restore_goes_to_score_when_the_lot_was_matched(db_session):
    from mprobot.db.models import LotItem, Match

    lot = await _lot(db_session, )
    item = (await db_session.execute(select(LotItem).where(LotItem.lot_id == lot.id))).scalar_one()
    db_session.add(Match(lot_item_id=item.id, offer_id=None, confidence=D("0"), method="llm", needs_check=True))
    lot.stage, lot.excluded_reason, lot.hard_checks = stages.EXCLUDED, "закупка только для МСП", {"H4": "fail"}
    await db_session.flush()
    await restore_lot(db_session, lot, by="jury", now=NOW)
    assert lot.stage == stages.MATCHED and lot.raw["manual_restore"]["codes"] == ["H4"]


def test_manual_removal_category_wins_over_old_hard_fails():
    assert category("Убрано вручную: Не наш профиль - только МСП", {"H2": "fail"}) == "manual"


async def test_dismiss_then_restore_keeps_earlier_waivers_and_adds_none(db_session):
    from mprobot.core.exclusion import dismiss_lot

    lot = await _lot(db_session)
    lot.stage, lot.hard_checks = stages.SCORED, {"H2": "fail", "H4": "fail", "_manual": ["H2"]}
    lot.raw = {**lot.raw, "manual_restore": {"by": "jury", "at": NOW.isoformat(), "reason": "x", "codes": ["H2"]}}
    await db_session.flush()
    assert await dismiss_lot(db_session, lot, by="jury", reason="not_ours", note=None, now=NOW) is True
    assert lot.stage == stages.EXCLUDED and lot.excluded_reason == "Убрано вручную: Не наш профиль"
    assert category(lot.excluded_reason, lot.hard_checks) == "manual"
    assert await dismiss_lot(db_session, lot, by="jury", reason="other", note=None, now=NOW) is False
    assert await restore_lot(db_session, lot, by="jury", now=NOW) is True
    assert lot.raw["manual_restore"]["codes"] == ["H2"] and "manual_dismiss" not in lot.raw


async def test_a_dismissed_lot_stays_dismissed_when_its_card_changes(db_session):
    from mprobot.core.exclusion import dismiss_lot
    from mprobot.core.stage_rules import prefilter_stage

    lot = await _lot(db_session)
    lot.nmc = D("100000.00")
    lot.stage = stages.SCORED
    await dismiss_lot(db_session, lot, by="jury", reason="no_time", note="горит", now=NOW)
    lot.stage, lot.excluded_reason = stages.COLLECTED, None  # the collector saw a new card version
    await prefilter_stage(db_session, lot, Settings(_env_file=None), now=NOW)
    assert lot.stage == stages.EXCLUDED and lot.excluded_reason == "Убрано вручную: Не успеваем - горит"


async def test_restore_without_hard_checks_uses_the_reason_category(db_session):
    lot = await _lot(db_session)
    lot.stage, lot.excluded_reason = stages.EXCLUDED, "H1: не ПО"
    await db_session.flush()
    await restore_lot(db_session, lot, by="jury", now=NOW)
    assert lot.raw["manual_restore"]["codes"] == ["H1"]
