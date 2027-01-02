"""Merging findings and binding traffic reject ids that are not in the session."""

import asyncio

import pytest
from app.main import app
from fastapi.testclient import TestClient
from redcell_core import seed
from redcell_core.db import engine, session_scope
from redcell_core.models import ProxyEntry

TS = "2027-01-01T00:00:00+00:00"


async def _boot():
    await seed.bootstrap()
    await engine.dispose()


async def _add(*rows):
    async with session_scope() as s:
        for row in rows:
            s.add(row)


@pytest.fixture
def api():
    asyncio.run(_boot())
    with TestClient(app, base_url="http://testserver/api/v1/") as c:
        assert c.post("auth/login", json={"username": "admin", "password": "admin"}).status_code == 200
        sid = c.post("sessions", json={"name": "Unknown ids", "client": "QA", "scope": ["*.t"],
                                       "targets": ["https://t"]}).json()["id"]
        c.sid = sid
        yield c
        c.delete(f"sessions/{sid}")


def _create_finding(api, **overrides):
    payload = {"title": "SQL injection", "severity": "high", "location": "/login"}
    payload.update(overrides)
    r = api.post(f"sessions/{api.sid}/findings", json=payload)
    assert r.status_code == 200
    return r.json()


def _create_session(api, name):
    r = api.post("sessions", json={"name": name, "client": "QA", "scope": ["*.t"], "targets": ["https://t"]})
    assert r.status_code == 200
    return r.json()["id"]


def _entry(api, sid, entry_id):
    api.portal.call(_add, ProxyEntry(id=entry_id, session_id=sid, method="GET", url="https://t/login", ts=TS))


def test_merge_rejects_unknown_duplicate_and_changes_nothing(api):
    primary = _create_finding(api)
    dup = _create_finding(api, title="SQL injection reflected")
    r = api.post(f"findings/{primary['id']}/merge", json={"duplicateIds": [dup["id"], "RC-nope"]})
    assert r.status_code == 422
    assert "RC-nope" in r.json()["detail"]
    assert api.get(f"findings/{dup['id']}").json()["status"] == "candidate"

    ok = api.post(f"findings/{primary['id']}/merge", json={"duplicateIds": [dup["id"]]})
    assert ok.status_code == 200
    assert api.get(f"findings/{dup['id']}").json()["status"] == "dismissed"
    again = api.post(f"findings/{primary['id']}/merge", json={"duplicateIds": [dup["id"]]})
    assert again.status_code == 200


def test_merge_rejects_a_finding_from_another_session(api):
    primary = _create_finding(api)
    other_sid = _create_session(api, "Other")
    other = api.post(f"sessions/{other_sid}/findings",
                     json={"title": "XSS", "severity": "low", "location": "/search"}).json()
    r = api.post(f"findings/{primary['id']}/merge", json={"duplicateIds": [other["id"]]})
    assert r.status_code == 422
    assert other["id"] in r.json()["detail"]
    assert api.get(f"findings/{other['id']}").json()["status"] == "candidate"
    api.delete(f"sessions/{other_sid}")


def test_bind_rejects_unknown_entry_and_leaves_valid_entry_unchanged(api):
    finding = _create_finding(api)
    _entry(api, api.sid, "px-valid")
    r = api.post(f"sessions/{api.sid}/findings/{finding['id']}/evidence/bind",
                 json={"entryIds": ["px-valid", "px-nope"]})
    assert r.status_code == 422
    assert "px-nope" in r.json()["detail"]
    assert api.get(f"sessions/{api.sid}/findings/{finding['id']}/evidence").json() == []

    ok = api.post(f"sessions/{api.sid}/findings/{finding['id']}/evidence/bind",
                  json={"entryIds": ["px-valid"]})
    assert ok.status_code == 200
    assert [e["id"] for e in ok.json()] == ["px-valid"]
    again = api.post(f"sessions/{api.sid}/findings/{finding['id']}/evidence/bind",
                     json={"entryIds": ["px-valid"]})
    assert again.status_code == 200
    assert [e["id"] for e in again.json()] == ["px-valid"]


def test_bind_rejects_an_entry_from_another_session(api):
    finding = _create_finding(api)
    other_sid = _create_session(api, "Other")
    _entry(api, other_sid, "px-other")
    r = api.post(f"sessions/{api.sid}/findings/{finding['id']}/evidence/bind",
                 json={"entryIds": ["px-other"]})
    assert r.status_code == 422
    assert "px-other" in r.json()["detail"]
    assert api.get(f"sessions/{api.sid}/findings/{finding['id']}/evidence").json() == []
    api.delete(f"sessions/{other_sid}")
