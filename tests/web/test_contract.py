"""The UI lane codes against tests/fixtures/api/*.json: they must validate against mprobot.web.schemas."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mprobot.web.app import create_app
from mprobot.web.schemas import DealDetail, DealList

API = Path(__file__).resolve().parents[1] / "fixtures" / "api"


def _load(name):
    return json.loads((API / name).read_text())


def test_sample_deal_list_validates():
    deals = DealList.model_validate(_load("deals.json"))
    assert deals.total == len(deals.items) and deals.items[0].met == 5


def test_sample_deal_detail_validates_and_round_trips():
    raw = _load("deal_detail.json")
    detail = DealDetail.model_validate(raw)
    assert len(detail.criteria) == 5 and len(detail.hard_checks) == 5
    assert detail.items[0].match.sku == detail.quote.lines[0].sku
    # money stays exact through JSON
    assert detail.model_dump(mode="json")["quote"]["total_ex_vat"] == raw["quote"]["total_ex_vat"]


def test_unknown_fields_are_rejected():
    raw = _load("deals.json")
    raw["items"][0]["surprise"] = 1
    with pytest.raises(ValidationError):
        DealList.model_validate(raw)


def test_health():
    client = TestClient(create_app())
    resp = client.get("/api/health")
    assert resp.status_code == 200 and resp.json() == {"ok": True}  # no version for anonymous callers


def test_api_schema_and_docs_are_not_served():
    client = TestClient(create_app())
    for path in ("/api/docs", "/api/redoc", "/api/openapi.json"):
        assert client.get(path).status_code == 404, path
