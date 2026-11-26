"""Inactive platforms: a static list and an upsert into `platforms` with enabled=false."""

from sqlalchemy import select

from mprobot.db.models import Platform
from mprobot.sources.inactive import INACTIVE, upsert_inactive

EXPECTED_IDS = {
    "rts_tender", "rts_tender_poisk", "rts_market", "utp_sbast", "sberb2b", "tenderpro", "zakupki360",
    "agregatoreat", "uptrade", "maksmart", "industrial_market", "vesna", "cpp",
}


def test_list_shape():
    assert {p.id for p in INACTIVE} == EXPECTED_IDS
    for p in INACTIVE:
        assert p.title and p.url.startswith("https://") and p.reason
        assert any("а" <= ch <= "я" for ch in p.reason.lower())  # Russian reason
        assert len(p.reason) <= 120


async def test_upsert_inserts_disabled_rows(db_session):
    written = await upsert_inactive(db_session)
    assert set(written) == EXPECTED_IDS
    rows = {p.name: p for p in (await db_session.execute(select(Platform))).scalars()}
    assert set(rows) == EXPECTED_IDS
    berezka = rows["agregatoreat"]
    assert berezka.enabled is False and berezka.title == "ЕАТ «Берёзка»"
    assert berezka.last_error.startswith("неактивна: ")
    assert berezka.transport == "direct"


async def test_upsert_is_idempotent_and_disables_again(db_session):
    await upsert_inactive(db_session)
    row = (await db_session.execute(select(Platform).where(Platform.name == "vesna"))).scalar_one()
    row.enabled = True
    await db_session.flush()
    await upsert_inactive(db_session)
    rows = (await db_session.execute(select(Platform).where(Platform.name == "vesna"))).scalars().all()
    assert len(rows) == 1 and rows[0].enabled is False


async def test_upsert_skips_ids_that_have_a_plugin(db_session):
    db_session.add(Platform(name="agregatoreat", title="Берёзка (plugin)", enabled=True, transport="ru", cursor={}))
    await db_session.flush()
    written = await upsert_inactive(db_session, skip_ids={"agregatoreat"})
    assert "agregatoreat" not in written
    row = (await db_session.execute(select(Platform).where(Platform.name == "agregatoreat"))).scalar_one()
    assert row.enabled is True and row.title == "Берёзка (plugin)"
