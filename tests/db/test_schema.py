"""Schema contract after `alembic upgrade head` from empty."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


async def test_pg_trgm_and_catalog_indexes(db_session):
    ext = (await db_session.execute(text("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'"))).scalar()
    assert ext == "pg_trgm"
    defs = dict((await db_session.execute(text(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'catalog_skus'"))).all())
    assert "gin_trgm_ops" in defs["ix_catalog_skus_name_trgm"]
    assert "btree (sku_norm)" in defs["ix_catalog_skus_sku_norm"]


async def test_fuzzy_name_search_works(db_session):
    await db_session.execute(text(
        "INSERT INTO catalog_skus (sku, sku_norm, name) VALUES "
        "('KL4867RAKFR', 'KL4867RAKFR', 'Kaspersky Endpoint Security для бизнеса Расширенный'),"
        "('DW-1', 'DW1', 'Dr.Web Desktop Security Suite')"))
    best = (await db_session.execute(text(
        "SELECT sku FROM catalog_skus ORDER BY similarity(name, 'касперский endpoint расширенный') DESC LIMIT 1"
    ))).scalar()
    assert best == "KL4867RAKFR"


async def _platform(s):
    await s.execute(text("INSERT INTO platforms (name, title, transport) VALUES ('p', 'P', 'direct')"))


async def _lot(s, ext="1", stage="collected", reason=None):
    await s.execute(text(
        "INSERT INTO lots (platform, external_id, url, title, content_hash, stage, excluded_reason) "
        "VALUES ('p', :e, 'https://x', 't', 'h', :st, :r)"), {"e": ext, "st": stage, "r": reason})


async def test_lot_identity_is_unique(db_session):
    await _platform(db_session)
    await _lot(db_session)
    with pytest.raises(IntegrityError):
        await _lot(db_session)


@pytest.mark.parametrize(("stage", "reason"), [("bogus", None), ("excluded", None)])
async def test_lot_stage_checks(db_session, stage, reason):
    await _platform(db_session)
    with pytest.raises(IntegrityError):
        await _lot(db_session, stage=stage, reason=reason)


async def test_transport_check(db_session):
    with pytest.raises(IntegrityError):
        await db_session.execute(text("INSERT INTO platforms (name, title, transport) VALUES ('q', 'Q', 'tor')"))


async def test_notification_idempotency_key_is_unique(db_session):
    sql = text("INSERT INTO notifications (channel, idempotency_key, recipient, event) "
               "VALUES ('telegram', 'deal:1:qualified_5of5', 'chat', 'qualified_5of5')")
    await db_session.execute(sql)
    with pytest.raises(IntegrityError):
        await db_session.execute(sql)


async def test_quote_revisions_are_unique_per_deal(db_session):
    await _platform(db_session)
    await _lot(db_session)
    await db_session.execute(text("INSERT INTO deals (lot_id) SELECT id FROM lots"))
    sql = text("INSERT INTO quotes (deal_id, revision, lot_hash) SELECT id, 1, 'h' FROM deals")
    await db_session.execute(sql)
    with pytest.raises(IntegrityError):
        await db_session.execute(sql)
