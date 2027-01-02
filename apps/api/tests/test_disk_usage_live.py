import asyncio

from redcell_core.db import engine, session_scope
from redcell_core.models import Run, Session, SessionServer
from redcell_core.repositories import runs as runs_repo
from sqlalchemy import delete

AT = "2027-01-01T00:00:00+00:00"


async def _counts(status: str) -> dict:
    try:
        async with session_scope() as s:
            s.add(Session(id="ses-disk", name="disk", server_id="srv-disk-a", created_at=AT))
            s.add(SessionServer(id="ssv-disk", session_id="ses-disk", server_id="srv-disk-b", role="pivot", created_at=AT))
            s.add(Run(id="run-disk", session_id="ses-disk", name="disk", status=status, started_at=AT, model="m"))
            await s.flush()
            return {sid: await runs_repo.live_on_machine(s, sid) for sid in ("srv-disk-a", "srv-disk-b", "srv-disk-c")}
    finally:
        async with session_scope() as s:
            await s.execute(delete(Run).where(Run.id == "run-disk"))
            await s.execute(delete(SessionServer).where(SessionServer.id == "ssv-disk"))
            await s.execute(delete(Session).where(Session.id == "ses-disk"))
        await engine.dispose()


def test_a_live_run_counts_on_every_server_its_session_uses():
    assert asyncio.run(_counts("paused")) == {"srv-disk-a": 1, "srv-disk-b": 1, "srv-disk-c": 0}


def test_a_finished_run_does_not_count():
    assert asyncio.run(_counts("completed")) == {"srv-disk-a": 0, "srv-disk-b": 0, "srv-disk-c": 0}
