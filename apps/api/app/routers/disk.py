"""Disk usage: the Docker images on each machine and the cleanup of old ones. Admin only."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from redcell_core.logs import get_logger
from redcell_core.repositories import runs as runs_repo
from redcell_core.repositories import servers as servers_repo
from redcell_core.repositories import settings as settings_repo
from redcell_core.repositories import system_updates as updates_repo
from redcell_core.schemas import Camel, ExecutionSettings
from redcell_core.security import User, current_user
from sqlalchemy.ext.asyncio import AsyncSession

from .. import disk_usage as du
from .. import updater
from ..deps import db
from .system import current_version


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Only an admin can see disk usage.")
    return user


router = APIRouter(tags=["system"], dependencies=[Depends(require_admin)])
_cleaning: set[str] = set()


class DiskSpace(Camel):
    total: int
    used: int
    free: int


class DiskImage(Camel):
    id: str
    repository: str
    tags: list[str] = []
    version: str | None = None
    size: int
    created_at: str | None = None
    state: str
    reason: str


class DiskUsage(Camel):
    machine: str
    reachable: bool
    error: str | None = None
    note: str | None = None
    disk: DiskSpace | None = None
    images: list[DiskImage] = []
    cleanup_blocked: str | None = None


class CleanupRequest(Camel):
    images: list[str]


class CleanupFailure(Camel):
    image: DiskImage
    reason: str


class CleanupResult(Camel):
    removed: list[DiskImage] = []
    failed: list[CleanupFailure] = []
    reclaimed: int | None = None


def _image(image: du.Image) -> DiskImage:
    return DiskImage(**asdict(image))


async def _machine(s: AsyncSession, machine: str) -> du.Machine:
    if machine == du.HOST:
        return du.LocalMachine()
    row = await servers_repo.get(s, machine)
    if row is None:
        raise HTTPException(404, "server not found")
    return du.RemoteMachine(row.host, row.username, await servers_repo.get_secret(s, machine))


async def _release(s: AsyncSession) -> du.Release:
    cfg = await settings_repo.get(s)
    return du.release(current_version(), ExecutionSettings(**(cfg.execution or {})))


async def _blocked(s: AsyncSession, machine: str) -> str | None:
    live = await runs_repo.live_on_machine(s, None if machine == du.HOST else machine)
    if live:
        return ("A run is using this machine. Clean up after it ends." if live == 1
                else f"{live} runs are using this machine. Clean up after they end.")
    if machine == du.HOST:
        await updater.reconcile(s, current_version())
        if await updates_repo.running(s) is not None:
            return "An update is in progress. Clean up after it ends."
    return None


@router.get("/system/disk/{machine}", response_model=DiskUsage)
async def disk_usage(machine: str, s: AsyncSession = Depends(db)) -> DiskUsage:
    target = await _machine(s, machine)
    rel = await _release(s)
    out = DiskUsage(machine=machine, reachable=True, cleanup_blocked=await _blocked(s, machine))
    await s.commit()
    try:
        async with target:
            space = await target.disk()
            out.disk = DiskSpace(**asdict(space)) if space else None
            out.images = [_image(i) for i in await du.images(target, rel)]
    except du.DockerMissing:
        out.note = "Docker is not installed here yet. It is installed the first time a session uses this server."
    except du.Unreachable as exc:
        out.reachable = False
        out.error = str(exc)
    return out


@router.post("/system/disk/{machine}/cleanup", response_model=CleanupResult)
async def clean_up(machine: str, body: CleanupRequest, user: User = Depends(require_admin),
                   s: AsyncSession = Depends(db)) -> CleanupResult:
    target = await _machine(s, machine)
    rel = await _release(s)
    blocked = await _blocked(s, machine)
    if blocked:
        raise HTTPException(409, blocked)
    if machine in _cleaning:
        raise HTTPException(409, "A cleanup is already running on this machine.")
    _cleaning.add(machine)
    try:
        await s.commit()
        async with target:
            result = await du.clean_up(target, rel, set(body.images))
    except du.DockerMissing:
        raise HTTPException(409, "Docker is not installed on this machine, so there is nothing to clean up.") from None
    except du.Unreachable as exc:
        raise HTTPException(502, f"Could not reach this machine: {exc}") from None
    finally:
        _cleaning.discard(machine)
    get_logger("system").info("%s removed %d old images on %s", user.username, len(result.removed), machine)
    return CleanupResult(
        removed=[_image(i) for i in result.removed],
        failed=[CleanupFailure(image=_image(i), reason=why) for i, why in result.failed],
        reclaimed=result.reclaimed)
