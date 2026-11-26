"""BaseSource contract: parse error accounting, drift threshold, probe, the fixture plugin."""

import pytest

from mprobot.config import Settings
from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError
from mprobot.sources.platforms.fixture import DESCRIPTOR, FixtureSource


class _Rows(BaseSource):
    name = "rows"

    def __init__(self, rows):
        self.rows = rows

    async def iter_pages(self, cursor):
        yield SourcePage(payload=b"", page_number=1)

    def parse(self, page):
        return self.parse_rows(self.rows, self._one)

    def _one(self, row):
        if row == "bad":
            raise ValueError("bad row")
        return LotCandidate(platform="rows", external_id=row, url=f"https://e.test/{row}", title=row)


def test_parse_rows_counts_errors_below_threshold():
    result = _Rows(["a", "b", "c", "bad"]).parse(None)  # 25% errors
    assert isinstance(result, ParsedLots)
    assert [lot.external_id for lot in result] == ["a", "b", "c"]
    assert result.errors == 1


def test_parse_rows_raises_drift_above_30_percent():
    with pytest.raises(ParseDriftError):
        _Rows(["a", "bad", "bad"]).parse(None)


def test_missing_name_fails_at_class_definition():
    with pytest.raises(TypeError, match="name"):

        class _NoName(BaseSource):
            async def iter_pages(self, cursor):
                yield None

            def parse(self, page):
                return []


async def test_probe_reports_instead_of_raising():
    result = await _Rows(["bad"]).probe()
    assert result.ok is False and "ParseDriftError" in result.detail
    assert (await _Rows(["a"]).probe()).ok is True


async def test_fixture_plugin_yields_three_lots_with_items():
    source = DESCRIPTOR.factory(Settings(_env_file=None), None)
    assert isinstance(source, FixtureSource)
    pages = [page async for page in source.iter_pages({})]
    assert len(pages) == 1 and pages[0].next_cursor == {"page": 1}
    lots = source.parse(pages[0])
    assert len(lots) == 3
    assert all(lot.kp_deadline.utcoffset().total_seconds() == 0 for lot in lots)
    assert sum(len(lot.items) for lot in lots) >= 3
    assert any(lot.nmc is None for lot in lots), "one fixture lot keeps НМЦ undisclosed"


async def test_fetch_card_default_returns_the_lot_unchanged():
    source = DESCRIPTOR.factory(Settings(_env_file=None), None)
    lot = source.parse(await anext(source.iter_pages({})))[0]
    assert await source.fetch_card(lot) is lot
