"""КП terms: classify facts, gaps filled from read_docs facts of the SAME lot version."""

from mprobot.db.models import Analysis, Lot, Platform
from mprobot.kp.quote import lot_classification


async def _lot(session):
    session.add(Platform(name="fixture", title="F", transport="direct"))
    await session.flush()
    lot = Lot(platform="fixture", external_id="L1", url="https://f/1", title="ПО", content_hash="h2")
    session.add(lot)
    await session.flush()
    return lot


def _docs(**facts):
    return {"status": "ok", "docs": [], "facts": facts}


async def test_document_terms_fill_classify_unknowns(db_session):
    lot = await _lot(db_session)
    db_session.add_all([
        Analysis(lot_id=lot.id, task="classify", lot_hash="h2", prompt_version="v1",
                 result={"payment_type": "unknown", "delivery_days": None, "kp_only": True}),
        Analysis(lot_id=lot.id, task="read_docs", lot_hash="h2", prompt_version="v1",
                 result=_docs(payment_type="postpay", payment_days=10, delivery_days=5, kp_only=False)),
    ])
    await db_session.flush()
    cls = await lot_classification(db_session, lot.id, "h2")
    assert cls["payment_type"] == "postpay" and cls["payment_days"] == 10 and cls["delivery_days"] == 5
    assert cls["kp_only"] is True  # a known classify value is never overridden


async def test_terms_of_another_lot_version_are_not_used(db_session):
    lot = await _lot(db_session)
    db_session.add_all([
        Analysis(lot_id=lot.id, task="classify", lot_hash="h2", prompt_version="v1", result={"delivery_days": None}),
        Analysis(lot_id=lot.id, task="read_docs", lot_hash="h1", prompt_version="v1", result=_docs(delivery_days=5)),
    ])
    await db_session.flush()
    assert (await lot_classification(db_session, lot.id, "h2")).get("delivery_days") is None
