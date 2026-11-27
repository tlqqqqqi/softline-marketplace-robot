from sqlalchemy import func, select, update

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Lot, Platform
from mprobot.sources.registry import load_descriptors
from mprobot.worker import Worker


def _offline():
    """Only the offline fixture plugin: real platform plugins would hit the network."""
    return {"fixture": load_descriptors()["fixture"]}


async def test_run_once_collects_enabled_platforms_and_runs_registered_steps(session_factory):
    seen = []

    async def prefilter(session, lot, settings):
        seen.append(lot.external_id)
        lot.stage = stages.PREFILTERED

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": prefilter},
                    descriptors=_offline())
    await worker.run_once()  # fixture platform is seeded disabled: nothing collected
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Lot))).scalar_one() == 0
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    assert sorted(seen) == ["FX-1001", "FX-1002", "FX-1003"]
    async with session_factory() as s:
        stages_now = (await s.execute(select(Lot.stage))).scalars().all()
    assert set(stages_now) == {stages.PREFILTERED}
    await worker.run_once()  # not due again, and nothing left in `collected`
    assert len(seen) == 3


async def test_step_failure_is_recorded_on_the_lot(session_factory):
    async def boom(session, lot, settings):
        raise RuntimeError("bad")

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": boom},
                    descriptors=_offline())
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    async with session_factory() as s:
        lot = (await s.execute(select(Lot).limit(1))).scalar_one()
    assert lot.stage == stages.COLLECTED and lot.stage_attempts == 1 and "bad" in lot.stage_error


async def test_gov_platform_without_proxy_fails_closed_and_others_continue(session_factory):
    from mprobot.db.models import Run
    from mprobot.sources.base import SourceDescriptor
    from mprobot.sources.platforms.fixture import DESCRIPTOR

    built = []
    gov = SourceDescriptor(id="state_etp", title="Гос", transport="gov", allowlist=frozenset({"etp.example.ru"}),
                           factory=lambda s, c: built.append(c))
    worker = Worker(Settings(_env_file=None, gov_proxy_url=""), session_factory,
                    descriptors={"state_etp": gov, "fixture": DESCRIPTOR})
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).values(enabled=True))
    await worker.run_once()
    assert built == []  # the plugin was never built, so it never made a request
    async with session_factory() as s:
        runs = {r.platform: r for r in (await s.execute(select(Run))).scalars()}
        gov_platform = (await s.execute(select(Platform).where(Platform.name == "state_etp"))).scalar_one()
    assert runs["state_etp"].status == "failed" and "GOV_PROXY_URL" in runs["state_etp"].error
    assert "GOV_PROXY_URL" in gov_platform.last_error
    assert runs["fixture"].status == "ok" and runs["fixture"].new == 3


async def test_handler_logging_an_llm_call_does_not_deadlock(session_factory):
    """The step holds the lot row lock while DbCallLog inserts llm_calls (FK -> lots) in another
    transaction. FOR UPDATE would block that insert forever; FOR NO KEY UPDATE must not."""
    import asyncio

    import httpx
    import respx

    from mprobot.db.models import LlmCall
    from mprobot.llm.calllog import DbCallLog
    from mprobot.llm.chain import LlmChain, ModelSpec
    from mprobot.llm.providers import OPENROUTER_URL, OpenRouterProvider

    chain = LlmChain(OpenRouterProvider(httpx.AsyncClient(), api_key="k"), primary=ModelSpec("m"), fallback=None,
                     call_log=DbCallLog(session_factory), attempts_per_model=1)
    ok = httpx.Response(200, json={"model": "m", "choices": [
        {"finish_reason": "stop", "message": {"content": '{"x": true}'}}], "usage": {}})

    async def classify(session, lot, settings):
        await chain.run(stage="classify", task="classify", lot_id=lot.id, messages=[], schema={},
                        schema_name="s", parse=lambda d: d["x"])
        lot.stage = stages.PREFILTERED

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": classify},
                    descriptors=_offline())
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    with respx.mock:
        respx.post(OPENROUTER_URL).mock(return_value=ok)
        await asyncio.wait_for(worker.run_once(), timeout=15)
    async with session_factory() as s:
        calls = (await s.execute(select(LlmCall))).scalars().all()
        stages_now = set((await s.execute(select(Lot.stage))).scalars())
    assert len(calls) == 3 and all(c.ok and c.lot_id for c in calls)
    assert stages_now == {stages.PREFILTERED}


async def test_stage_error_redacts_the_bot_token(session_factory):
    async def boom(session, lot, settings):
        raise RuntimeError("leak 777:tok-SECRET and https://x/bot777:tok-SECRET/send")

    settings = Settings(_env_file=None, telegram_bot_token="777:tok-SECRET", telegram_chat_id="1")
    worker = Worker(settings, session_factory, handlers={"prefilter": boom})
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    async with session_factory() as s:
        lot = (await s.execute(select(Lot).limit(1))).scalar_one()
    assert "tok-SECRET" not in lot.stage_error and "leak" in lot.stage_error


async def test_client_build_crash_fails_that_platform_only(session_factory, monkeypatch):
    """A broken transport setup (e.g. a missing CA bundle in the image) must not stop the tick."""
    import mprobot.worker as worker_mod
    from mprobot.db.models import Run
    from mprobot.sources.base import SourceDescriptor
    from mprobot.sources.platforms.fixture import DESCRIPTOR

    real = worker_mod.build_client

    def build(settings, descriptor):
        if descriptor.id == "ru_etp":
            raise FileNotFoundError("russian_trusted_root_ca.pem")
        return real(settings, descriptor)

    monkeypatch.setattr(worker_mod, "build_client", build)
    ru = SourceDescriptor(id="ru_etp", title="RU", transport="ru", allowlist=frozenset({"etp.example.ru"}),
                          factory=lambda s, c: None)
    worker = Worker(Settings(_env_file=None), session_factory, descriptors={"ru_etp": ru, "fixture": DESCRIPTOR})
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).values(enabled=True))
    await worker.run_once()
    async with session_factory() as s:
        runs = {r.platform: r for r in (await s.execute(select(Run))).scalars()}
    assert runs["ru_etp"].status == "failed" and "russian_trusted_root_ca" in runs["ru_etp"].error
    assert runs["fixture"].status == "ok" and runs["fixture"].new == 3
