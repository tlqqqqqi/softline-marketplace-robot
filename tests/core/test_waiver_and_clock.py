"""A restored lot's waiver in the document gate and the archive category; the retro clock in worker-driven reruns
of the three rule stages (prefilter, hardfilter, score)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from mprobot.config import Settings
from mprobot.core import docs_read, exclusion, stages
from mprobot.core.stage_rules import hardfilter_stage
from mprobot.db.models import Analysis, Lot, LotItem, Platform
from mprobot.worker import build_handlers

SETTINGS = Settings(_env_file=None)
DOCS = [{"name": "Договор.docx", "url": "https://p.example/d"}]
CLS = {"is_software": False, "payment_type": "prepay", "contract_format": "invoice_only", "kp_only": True,
       "msp_only": False, "status": "ok"}  # the LLM says «не ПО»: H1 fails
RULE_STAGES = {"prefilter": "mprobot.core.stage_rules:prefilter_stage",
               "hardfilter": "mprobot.core.stage_rules:hardfilter_stage",
               "score": "mprobot.core.stage_rules:score_stage"}


async def _lot(session, *, stage, deadline, raw=None, cls=CLS) -> Lot:
    session.add(Platform(name="fixture", title="F", transport="direct"))
    await session.flush()
    lot = Lot(platform="fixture", external_id="L1", url="https://f/1", title="Лицензии Kaspersky Endpoint Security",
              nmc=D("100000.00"), nmc_with_vat=True, currency="RUB", kp_deadline=deadline,
              procedure_type="Запрос КП", msp_only=False, content_hash="h1", stage=stage, docs=DOCS, raw=raw or {})
    session.add(lot)
    await session.flush()
    session.add(LotItem(lot_id=lot.id, position=0, name="KES 1 год", qty=D("10"), unit="шт"))
    session.add(Analysis(lot_id=lot.id, task="classify", result=cls, prompt_version="classify_v1", lot_hash="h1"))
    await session.flush()
    return lot


# ---------------------------------------------------------------- finding: waiver honoured by consumers

def test_gate_ignores_a_waived_fail():
    hard = {"H1": "fail", "H2": "pass", "H3": "pass", "H4": "pass", "H5": "pass"}
    crit = {c: "unknown" for c in ("C1", "C2", "C3", "C4", "C5")}
    assert docs_read.is_promising(hard, crit, True) is False
    assert docs_read.is_promising(hard, crit, True, waived=frozenset({"H1"})) is True
    assert docs_read.is_promising({**hard, "H2": "fail"}, crit, True, waived=frozenset({"H1"})) is False


async def test_restored_h1_lot_is_read_and_later_h5_exclusion_is_categorised_as_deadline(db_session):
    now = datetime.now(UTC)
    lot = await _lot(db_session, stage=stages.CLASSIFIED, deadline=now + timedelta(days=5))
    await hardfilter_stage(db_session, lot, SETTINGS)
    assert lot.stage == stages.EXCLUDED and exclusion.category(lot.excluded_reason, lot.hard_checks) == "not_software"

    assert await exclusion.restore_lot(db_session, lot, by="jury") is True
    assert lot.raw["manual_restore"]["codes"] == ["H1"]
    lot.stage = stages.CLASSIFIED
    assert await docs_read.lot_is_promising(db_session, lot, SETTINGS) is True  # the waived H1 does not block

    lot.kp_deadline = now + timedelta(hours=2)  # the customer moved the deadline in: H5 now fails
    await hardfilter_stage(db_session, lot, SETTINGS)
    assert lot.stage == stages.EXCLUDED and "дедлайн" in lot.excluded_reason
    assert lot.hard_checks["H1"] == "fail" and lot.hard_checks["_manual"] == ["H1"]
    assert exclusion.category(lot.excluded_reason, lot.hard_checks) == "deadline"  # not the waived H1


def test_category_skips_manually_waived_fails():
    hard = {"H1": "fail", "H5": "fail", "_manual": ["H1"]}
    assert exclusion.category("дедлайн прошёл", hard) == "deadline"


# ---------------------------------------------------------------- finding: the retro clock in worker reruns

async def test_worker_driven_reruns_of_a_retro_lot_judge_h5_at_the_replay_clock(db_session):
    deadline = datetime.now(UTC) - timedelta(days=30)  # long past by wall time
    replay = deadline - timedelta(days=3)
    raw = {"retro": True, "retro_clock": replay.isoformat()}
    cls = {**CLS, "is_software": True}
    lot = await _lot(db_session, stage=stages.COLLECTED, deadline=deadline, raw=raw, cls=cls)
    handlers = build_handlers(RULE_STAGES, strict=True)

    await handlers["prefilter"](db_session, lot, SETTINGS)  # the worker's call: no explicit clock
    assert lot.stage == stages.PREFILTERED, lot.excluded_reason
    lot.stage = stages.DOCS_READ
    await handlers["hardfilter"](db_session, lot, SETTINGS)
    assert lot.stage == stages.DOCS_READ, lot.excluded_reason
    assert lot.hard_checks["H5"] == "pass"
    lot.stage = stages.MATCHED
    await handlers["score"](db_session, lot, SETTINGS)
    assert lot.stage in (stages.SCORED, stages.REVIEW), lot.excluded_reason
    assert lot.hard_checks["H5"] == "pass"
