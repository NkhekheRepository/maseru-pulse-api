"""End-to-end API tests against the synthetic demo evidence pack."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from maseru_pulse import importer, integrity, mwep
from maseru_pulse.api import create_app
from tests.conftest import EVENT_ID


@pytest.fixture
def client(demo):
    con, settings = demo["con"], demo["settings"]
    integrity.run_integrity(con, settings, EVENT_ID, actor="pytest")
    mwep.build_mwep(con, settings, event_id=EVENT_ID, actor="pytest")
    with TestClient(create_app(settings)) as c:
        yield c, con, settings


def test_health_and_meta(client):
    c, _, _ = client
    h = c.get("/health").json()
    assert h["status"] == "ok" and h["audit_chain_valid"] is True
    m = c.get("/api/v1/meta").json()
    assert m["platform"] == "Maseru Pulse"
    assert m["policy"] == "aggregates_only" and m["row_level_api"] is False
    assert m["events"] == 1


def test_dashboard_served(client):
    c, _, _ = client
    r = c.get("/")
    assert r.status_code == 200
    assert "Maseru Pulse" in r.text and "renderOverview" in r.text


def test_events_match_store(client):
    c, con, _ = client
    events = c.get("/api/v1/events").json()["events"]
    assert [e["id"] for e in events] == [EVENT_ID]
    assert events[0]["kpis"] == importer.event_kpis(con, EVENT_ID)
    detail = c.get(f"/api/v1/events/{EVENT_ID}").json()
    assert detail["registers"] and detail["tenders"]
    assert c.get("/api/v1/events/no-such-event").status_code == 404


def test_integrity_and_indicators(client):
    c, _, _ = client
    integ = c.get(f"/api/v1/events/{EVENT_ID}/integrity").json()
    assert 0 <= integ["score"] <= 100
    assert integ["grade"] in ("A", "B", "C", "D")
    assert integ["findings"]
    ind = c.get(f"/api/v1/events/{EVENT_ID}/indicators").json()
    assert isinstance(ind, dict) and ind


def test_top_items_sorted(client):
    c, _, _ = client
    body = c.get("/api/v1/top-items?limit=5").json()
    items = body["items"]
    assert 1 <= len(items) <= 5
    revenues = [i["revenue_ls"] for i in items]
    assert revenues == sorted(revenues, reverse=True)
    assert body["total_revenue_ls"] > 0
    ev = c.get(f"/api/v1/events/{EVENT_ID}/top-items?limit=3").json()
    assert len(ev["items"]) <= 3


def test_mwep_outputs_and_latest(client):
    c, _, _ = client
    outs = c.get("/api/v1/mwep/outputs").json()["outputs"]
    assert outs and outs[0]["period"]
    period = outs[0]["period"]
    latest = c.get("/api/v1/mwep/latest", params={"period": period}).json()
    assert latest["period"] == period
    assert c.get("/api/v1/mwep/latest", params={"period": "1999-01-01/1999-01-02"}).status_code == 404


def test_governance_ontology_lineage(client):
    c, _, _ = client
    pol = c.get("/api/v1/governance/policy").json()
    assert pol["external_surface"] == "aggregates_only" and pol["row_level_api"] is False
    ret = c.get("/api/v1/governance/retention").json()
    assert "raw_extract_days" in ret
    assert isinstance(c.get("/api/v1/ontology").json(), dict)
    assert isinstance(c.get("/api/v1/lineage").json(), dict)
    assert isinstance(c.get("/api/v1/approvals").json()["approvals"], list)
    assert c.get("/api/v1/indicators/latest").status_code == 200


def test_read_only_surface(client):
    c, _, _ = client
    for method in ("post", "put", "patch", "delete"):
        assert getattr(c, method)("/api/v1/events").status_code == 405
    schema = c.get("/api/openapi.json").json()
    for path, ops in schema["paths"].items():
        assert set(ops.keys()) <= {"get"}, path


def test_market_snapshot_from_seed(client):
    c, _, _ = client
    r = c.get("/api/v1/market/index")
    assert r.status_code == 200
    body = r.json()
    assert body["basis"] == "asking prices"
    assert body["cells"] and all(cell.get("status") == "publishable" for cell in body["cells"])
    fresh = c.get("/api/v1/market/freshness").json()
    assert "stale" in fresh and "max_age_days" in fresh
