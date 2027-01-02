"""API tests for POST /api/v1/sessions name and kind validation (issue #1635)."""

import asyncio

import pytest
from app.main import app
from fastapi.testclient import TestClient
from redcell_core import seed
from redcell_core.db import engine


async def _boot():
    await seed.bootstrap()
    await engine.dispose()


@pytest.fixture
def api():
    asyncio.run(_boot())
    with TestClient(app) as c:
        assert c.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"}).status_code == 200
        yield c


def test_create_session_rejects_blank_name(api):
    r = api.post("/api/v1/sessions", json={"name": "   ", "client": "QA"})
    assert r.status_code == 422
    assert r.json()["detail"] == "The session needs a name."


def test_create_session_rejects_unknown_kind(api):
    r = api.post("/api/v1/sessions", json={"name": "Valid", "client": "QA", "kind": "webapp"})
    assert r.status_code == 422
    assert r.json()["detail"] == "Type must be one of general, network, osint, code, mobile, not 'webapp'."


def test_create_session_trims_name_and_accepts_valid_kind(api):
    r = api.post("/api/v1/sessions", json={"name": "  Trimmed Session  ", "client": "QA", "kind": "general"})
    assert r.status_code == 200
    data = r.json()
    try:
        assert data["name"] == "Trimmed Session"
        assert data["kind"] == "general"
    finally:
        assert api.delete(f"/api/v1/sessions/{data['id']}").status_code == 204
