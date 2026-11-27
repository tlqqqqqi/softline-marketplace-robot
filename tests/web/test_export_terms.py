"""The Excel payment / ТЗ columns read the same merged facts as scoring (card facts over the model's reading)."""

from mprobot.db.models import Analysis, Lot, Platform
from mprobot.web import export


async def _lot(session, raw):
    session.add(Platform(name="fx", title="FX", transport="direct"))
    await session.flush()
    lot = Lot(platform="fx", external_id="E-1", url="https://p.example/1", title="Лицензии", content_hash="h" * 64,
              raw=raw, docs=[])
    session.add(lot)
    await session.flush()
    session.add(Analysis(lot_id=lot.id, task="classify", prompt_version="t", lot_hash=lot.content_hash,
                         result={"payment_type": "unknown", "payment_days": None, "tz_complexity": None}))
    await session.flush()
    return lot


async def test_card_prepay_wins_over_an_unknown_llm_payment(db_session):
    lot = await _lot(db_session, {"card_facts": {"payment_type": "prepay", "payment_days": None}})
    terms = await export._lot_terms(db_session, [lot.id])
    assert terms[lot.id][1] == "предоплата"


async def test_without_card_facts_the_llm_reading_stays(db_session):
    lot = await _lot(db_session, {})
    assert (await export._lot_terms(db_session, [lot.id]))[lot.id][1] == "не раскрыто"
