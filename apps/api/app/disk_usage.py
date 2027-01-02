"""Disk space and REDCELL's Docker images on this host or on an attached server, and the cleanup of old ones."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import shutil
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field

from redcell_core.engine.execution import SSHBackend, _looks_like_private_key
from redcell_core.schemas import DEFAULT_KALI_IMAGE, DEFAULT_MOBILE_IMAGE, ExecutionSettings

from . import kali as kali_mod
from . import updater
from .releases import norm

HOST = "host"
IN_USE, OLD, UNUSED = "in_use", "old", "unused"
REDCELL_REPO = re.compile(r"^ghcr\.io/martian56/redcell-([a-z0-9-]+)$")
SEMVER = re.compile(r"^v?\d+\.\d+\.\d+$")
VERSION_LABEL = re.compile(r"^io\.redcell\.([a-z0-9-]+)\.version$")
STACK_IMAGES = ("pgvector/pgvector:pg16", "redis:7-alpine", "chrislusf/seaweedfs:3.97", "caddy:2-alpine")
APPS = ("api", "worker", "web")
CONNECT_TIMEOUT = 15.0
CLOSE_TIMEOUT = 5.0
COMMAND_TIMEOUT = 60.0
REMOVE_TIMEOUT = 300.0
NOT_FOUND = 127
DIGEST = re.compile(r"(sha256:)?[0-9a-f]{64}")
IMAGE_ID = re.compile(r"(?:sha256:)?([0-9a-f]{1,64})")

Run = Callable[..., Awaitable[tuple[int, str]]]


class Unreachable(Exception):
    """The machine, or Docker on it, did not answer."""


class DockerMissing(Exception):
    """The machine answered but has no Docker."""


@dataclass
class Disk:
    total: int
    used: int
    free: int


@dataclass
class Image:
    id: str
    repository: str
    tags: list[str]
    version: str | None
    size: int
    created_at: str | None
    state: str
    reason: str


@dataclass
class Removal:
    removed: list[Image] = field(default_factory=list)
    failed: list[tuple[Image, str]] = field(default_factory=list)
    reclaimed: int | None = None


@dataclass(frozen=True)
class Release:
    versions: dict[str, str | None]
    keep: frozenset[str]
    keep_ids: tuple[str, ...] = ()


def _repo(name: str) -> str:
    for prefix in ("index.docker.io/", "docker.io/", "library/"):
        name = name.removeprefix(prefix)
    return name


def _ref(image: str) -> str:
    repo, tag, digest = kali_mod.split_image(image)
    return f"{_repo(repo)}@{digest}" if digest else f"{_repo(repo)}:{tag or 'latest'}"


def _repo_of(ref: str) -> str:
    return kali_mod.split_image(ref)[0]


def release(current: str, execution: ExecutionSettings) -> Release:
    """The versions this release expects and the image references it runs."""
    app = None if current == "dev" else current.lstrip("vV")
    versions = {**dict.fromkeys(APPS, app), "kali": kali_mod.expected_version(kali_mod.KALI),
                "mobile": kali_mod.expected_version(kali_mod.MOBILE)}
    wanted = [i for i in (*STACK_IMAGES, updater.updater_image(), DEFAULT_KALI_IMAGE, DEFAULT_MOBILE_IMAGE,
                          execution.docker_image, execution.mobile_docker_image, execution.redroid_image) if i]
    keep = {_ref(i) for i in wanted}
    keep_ids = tuple(m[1] for m in map(IMAGE_ID.fullmatch, wanted) if m)
    for name, version in versions.items():
        repo = f"ghcr.io/martian56/redcell-{name}"
        keep.add(f"{repo}:latest")
        if version:
            keep.update({f"{repo}:{version}", f"{repo}:v{version}"})
    return Release(versions=versions, keep=frozenset(keep), keep_ids=keep_ids)


def _version(labels: dict, repo: str, tags: list[str]) -> str | None:
    match = REDCELL_REPO.match(repo)
    if not match:
        return None
    label = str(labels.get(f"io.redcell.{match[1]}.version") or "").strip()
    if label:
        return label.lstrip("vV")
    found = [t.lstrip("vV") for t in tags if SEMVER.match(t)]
    return max(found, key=norm) if found else None


def _superseded(tag: str, expected: str | None) -> bool:
    return bool(expected and SEMVER.match(tag) and norm(tag) < norm(expected))


def _created(value: object) -> str | None:
    text = str(value or "")
    return text if text[:4].isdigit() and int(text[:4]) > 1980 else None


def _classify_one(data: dict, containers: int, rel: Release) -> Image | None:
    names = [str(t) for t in data.get("RepoTags") or [] if t and "<none>" not in str(t)]
    refs = [_ref(t) for t in names if "@" not in t]
    digests = [_ref(d) for d in [*(data.get("RepoDigests") or []), *(t for t in names if "@" in t)]
               if "<none>" not in str(d)]
    identity = data.get("Identity") or {}
    pulled = [_repo(str(p.get("Repository") or "")) for p in identity.get("Pull") or [] if isinstance(p, dict)]
    labels = (data.get("Config") or {}).get("Labels") or {}

    repos = list(dict.fromkeys([*map(_repo_of, refs), *map(_repo_of, digests), *pulled]))
    ours = [r for r in repos if REDCELL_REPO.match(r)]
    kept = [r for r in [*refs, *digests] if r in rel.keep]
    pinned = bool(rel.keep_ids) and str(data["Id"]).removeprefix("sha256:").startswith(rel.keep_ids)
    others = [r for r in repos if r not in ours]
    unproven = False
    if kept:
        repo = _repo_of(kept[0])
    elif ours:
        repo = ours[0]
    elif pinned and repos:
        repo = repos[0]
    else:
        apps = [m[1] for m in map(VERSION_LABEL.match, labels) if m]
        if repos or identity or not data.get("Descriptor") or not apps:
            return None
        unproven = True
        repo = f"ghcr.io/martian56/redcell-{'mobile' if 'mobile' in apps else apps[0]}"

    tags = [kali_mod.split_image(r)[1] or "latest" for r in refs if _repo_of(r) == repo]
    match = REDCELL_REPO.match(repo)
    expected = rel.versions.get(match[1]) if match else None
    version = _version(labels, repo, tags)
    if containers:
        state, reason = IN_USE, f"Used by {containers} container{'s' if containers != 1 else ''}"
    elif kept or pinned:
        state, reason = IN_USE, "Expected by this release"
    elif unproven:
        state, reason = UNUSED, "Docker did not record where it came from"
    elif others:
        state, reason = UNUSED, f"Also stored as {others[0]}"
    elif not refs and not (version and expected and SEMVER.match(version)):
        state, reason = UNUSED, "Its version could not be compared with this release"
    elif not refs and not _superseded(version, expected):
        state, reason = UNUSED, "Not older than this release"
    elif not refs:
        state, reason = OLD, "Left over from an earlier version"
    elif len(ours) == 1 and all(_superseded(t, expected) for t in tags):
        state, reason = OLD, "Older than this release"
    else:
        state, reason = UNUSED, "Not used by this release"
    return Image(id=str(data["Id"]), repository=repo, tags=sorted(set(tags)), version=version,
                 size=int(data.get("Size") or 0), created_at=_created(data.get("Created")), state=state, reason=reason)


def classify(images: Iterable[dict], used: Iterable[tuple[str, str]], rel: Release) -> list[Image]:
    """REDCELL's and the stack's images, each with its state. `used` holds the image id and name of every container."""
    images = list(images)
    known = {str(data["Id"]) for data in images}
    by_id: Counter[str] = Counter()
    by_name: Counter[str] = Counter()
    for image_id, name in used:
        if image_id in known:
            by_id[image_id] += 1
        else:
            by_name[name if name.startswith("sha256:") else _ref(name)] += 1
    out = []
    for data in images:
        names = {str(data["Id"]), *(_ref(str(t)) for t in [*(data.get("RepoTags") or []),
                                                           *(data.get("RepoDigests") or [])])}
        containers = by_id[str(data["Id"])] or sum(by_name[n] for n in names)
        image = _classify_one(data, containers, rel)
        if image:
            out.append(image)
    order = {OLD: 0, UNUSED: 1, IN_USE: 2}
    return sorted(out, key=lambda i: (order[i.state], -i.size, i.repository))


async def _docker_root(run: Run) -> str:
    """Where Docker on that machine stores its images, or an empty string when it does not say."""
    code, out = await run("docker", "info", "--format", "{{.DockerRootDir}} {{.DriverStatus}}")
    line = next((x for x in out.splitlines() if x.startswith("/")), "") if code == 0 else ""
    return "/var/lib/containerd" if "io.containerd.snapshotter" in line else line.split(" ", 1)[0]


class LocalMachine:
    where = "this host"

    async def __aenter__(self) -> LocalMachine:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def run(self, *args: str, timeout: float = COMMAND_TIMEOUT) -> tuple[int, str]:
        try:
            return await updater._exec(*args, timeout=timeout)
        except OSError as exc:
            raise Unreachable("The API can't reach Docker on this host.") from exc

    async def disk(self) -> Disk | None:
        try:
            root = await _docker_root(self.run)
        except Unreachable:
            root = ""
        for path in (p for p in (root, "/", updater.DATA_ROOT) if p):
            try:
                usage = shutil.disk_usage(path)
            except OSError:
                continue
            return Disk(total=usage.total, used=usage.used, free=usage.free)
        return None


class RemoteMachine:
    def __init__(self, host: str, username: str | None, secret: str | None) -> None:
        key = secret if _looks_like_private_key(secret) else None
        self.where = host
        self._ssh = SSHBackend(host, username or "root", password=None if key else (secret or None), private_key=key)

    async def __aenter__(self) -> RemoteMachine:
        try:
            await asyncio.wait_for(self._ssh.start(), CONNECT_TIMEOUT)
        except TimeoutError as exc:
            await self._close()
            raise Unreachable("The SSH connection timed out.") from exc
        except Exception as exc:
            await self._close()
            raise Unreachable((str(exc) or type(exc).__name__)[:220]) from exc
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        try:
            await asyncio.wait_for(self._ssh.close(), CLOSE_TIMEOUT)
        except Exception:
            return

    async def run(self, *args: str, timeout: float = COMMAND_TIMEOUT) -> tuple[int, str]:
        try:
            result = await asyncio.wait_for(self._ssh.run(shlex.join(args)), timeout)
        except TimeoutError:
            return 124, "timed out"
        except Exception as exc:
            raise Unreachable((str(exc) or type(exc).__name__)[:220]) from exc
        return result.exit_code, result.output

    async def disk(self) -> Disk | None:
        root = await _docker_root(self.run)
        for path in dict.fromkeys(p for p in (root, "/") if p):
            code, out = await self.run("df", "-Pk", path)
            disk = parse_df(out) if code == 0 else None
            if disk:
                return disk
        return None


Machine = LocalMachine | RemoteMachine


def parse_df(text: str) -> Disk | None:
    for line in text.splitlines():
        match = re.search(r"\s(\d+)\s+(\d+)\s+(\d+)\s+\d+%\s", line)
        if match:
            total, used, free = (int(n) * 1024 for n in match.groups())
            return Disk(total=total, used=used, free=free)
    return None


async def _docker(run: Run, *args: str, partial: str | None = None) -> str:
    code, out = await run("docker", *args)
    if code == NOT_FOUND:
        raise DockerMissing
    if code != 0 and not (partial and any(x.startswith(partial) for x in out.splitlines())):
        raise Unreachable(f"Docker did not answer: {out.strip()[-200:] or f'exit code {code}'}")
    return out


def _ids(text: str) -> list[str]:
    return list(dict.fromkeys(x for x in text.split() if DIGEST.fullmatch(x)))


async def _read(run: Run, rel: Release) -> list[Image]:
    image_ids = _ids(await _docker(run, "image", "ls", "--all", "--quiet", "--no-trunc"))
    if not image_ids:
        return []
    rows = await _docker(run, "image", "inspect", "--format", "{{json .}}", *image_ids, partial="{")
    container_ids = _ids(await _docker(run, "container", "ls", "--all", "--quiet", "--no-trunc"))
    used: list[tuple[str, str]] = []
    if container_ids:
        out = await _docker(run, "container", "inspect", "--format", "{{.Image}} {{.Config.Image}}", *container_ids)
        used = [(x.split(" ", 1)[0], x.partition(" ")[2].strip()) for x in out.splitlines() if x.startswith("sha256:")]
        if len(used) != len(container_ids):
            raise Unreachable("Docker gave an incomplete list of containers.")
    try:
        found = [json.loads(x) for x in rows.splitlines() if x.startswith("{")]
        if not all(DIGEST.fullmatch(data["Id"]) for data in found):
            raise ValueError("bad image id")
        return classify(found, used, rel)
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as exc:
        raise Unreachable("Docker gave an answer that could not be read.") from exc


async def images(machine: Machine, rel: Release) -> list[Image]:
    try:
        return await _read(machine.run, rel)
    except Unreachable:
        return await _read(machine.run, rel)


def _failure(out: str) -> str:
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    return (lines[-1] if lines else "Docker refused to remove it")[:220]


async def _changed(run: Run, image: Image, targets: list[str]) -> str | None:
    """Why an image must stay after all: a name it had now belongs to another image, or it got a name."""
    for target in targets:
        code, out = await run("docker", "image", "inspect", "--format", "{{json .}}", target)
        try:
            data = json.loads(next(x for x in out.splitlines() if x.startswith("{"))) if code == 0 else {}
            found, names = data.get("Id"), data.get("RepoTags") or []
        except (AttributeError, StopIteration, ValueError):
            found, names = None, []
        if not found:
            return f"{target} could not be checked again before removal, so it was left alone."
        if found != image.id:
            return f"{target} now points to another image, so it was left alone."
        if not image.tags and any("<none>" not in str(n) and "@" not in str(n) for n in names):
            return "It was given a tag after the check, so it was left alone."
    return None


async def clean_up(machine: Machine, rel: Release, confirmed: Collection[str]) -> Removal:
    """Remove the confirmed images that are still old. Docker itself refuses any that a container still uses."""
    result = Removal()
    old = [i for i in await images(machine, rel) if i.state == OLD and i.id in confirmed]
    if not old:
        result.reclaimed = 0
        return result
    before = await machine.disk()
    try:
        for image in old:
            targets = [f"{image.repository}:{t}" for t in image.tags] or [image.id]
            changed = await _changed(machine.run, image, targets)
            if changed:
                result.failed.append((image, changed))
                continue
            code, out = await machine.run("docker", "image", "rm", *targets, timeout=REMOVE_TIMEOUT)
            if code == 0:
                result.removed.append(image)
            else:
                result.failed.append((image, _failure(out)))
        after = await machine.disk()
    except Unreachable as exc:
        done = len(result.removed) + len(result.failed)
        result.failed += [(i, str(exc)) for i in old[done:]]
        return result
    if before and after:
        result.reclaimed = min(max(after.free - before.free, 0), sum(i.size for i in result.removed))
    return result
