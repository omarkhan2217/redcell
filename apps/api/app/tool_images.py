"""Update step that pulls newer versions of the tool images this server already has.

The updater runs it in the new api image, so the expected versions are those of the new release.
"""

from __future__ import annotations

import asyncio
import shutil
import sys

from redcell_core.db import session_scope
from redcell_core.repositories import settings as settings_repo
from redcell_core.schemas import DEFAULT_KALI_IMAGE, DEFAULT_MOBILE_IMAGE

from . import kali as kali_mod
from .releases import bare, norm
from .updater import _exec

PULLED = "pulled"
SKIPPED = "skipped"
FAILED = "failed"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_SKIPPED = 3

PULL_TIMEOUT = 3600.0
GIB = 1024 ** 3
MIN_UNPACKED_BYTES = 10_700_000_000
DOWNLOAD_RATIO = 0.35
SPARE_BYTES = 2 * GIB


def free_bytes() -> int:
    return shutil.disk_usage("/").free


def needed_bytes(data: dict) -> int:
    unpacked = max(int(data.get("Size") or 0), MIN_UNPACKED_BYTES)
    return int(unpacked * (1 + DOWNLOAD_RATIO)) + SPARE_BYTES


async def configured_images() -> list[tuple[kali_mod.ExecutionImage, str]]:
    async with session_scope() as s:
        execution = (await settings_repo.get(s)).execution or {}
        return [
            (kali_mod.KALI, str(execution.get("docker_image") or DEFAULT_KALI_IMAGE)),
            (kali_mod.MOBILE, str(execution.get("mobile_docker_image") or DEFAULT_MOBILE_IMAGE)),
        ]


async def refresh_image(kind: kali_mod.ExecutionImage, image: str) -> tuple[str, str]:
    name = f"The {kind.name} image"
    repo, tag, digest = kali_mod.split_image(image)
    data = await kali_mod.inspect_image(image)
    if data is None:
        return FAILED, f"Docker could not be asked about the {kind.name} image."
    if not data:
        return SKIPPED, f"{name} is not on this server, so it was not downloaded."
    if digest or (tag and tag != "latest"):
        return SKIPPED, f"Settings pin the {kind.name} image to {digest or tag}, so it was left as it is."
    in_use = kali_mod.version_from_inspect(kind, repo, data)
    expected = bare(kali_mod.expected_version(kind))
    if not in_use or not expected:
        return SKIPPED, f"{name} could not be compared with this release, because a version is not recorded."
    if norm(in_use) >= norm(expected):
        return SKIPPED, f"{name} is already at {in_use}."
    need, free = needed_bytes(data), free_bytes()
    if free < need:
        return SKIPPED, (
            f"{name} stays at {in_use}. Downloading {expected} needs about {need / GIB:.0f} GB of free disk space "
            f"and this server has {free / GIB:.1f} GB. When no run is using the old image, remove it with "
            f"docker image rm {image}, then run docker pull {image}.")
    code, out = await _exec("docker", "pull", image, timeout=PULL_TIMEOUT)
    print(out, file=sys.stderr)
    if code != 0:
        lines = out.strip().splitlines()
        reason = lines[-1] if lines else f"docker pull exited with {code}"
        return FAILED, f"{name} could not be downloaded and stays at {in_use}: {reason}"
    now = kali_mod.version_from_inspect(kind, repo, await kali_mod.inspect_image(image) or {})
    if now and norm(now) < norm(expected):
        return FAILED, f"{name} was pulled but is still at {now}. Version {expected} may not be published yet."
    return PULLED, f"{name} was updated from {in_use} to {now or expected}."


async def refresh_all() -> int:
    states = []
    for kind, image in await configured_images():
        try:
            state, message = await refresh_image(kind, image)
        except Exception as exc:
            state, message = FAILED, f"The {kind.name} image could not be refreshed: {exc}"
        states.append(state)
        print(message, flush=True)
    if FAILED in states:
        return EXIT_FAILED
    return EXIT_OK if PULLED in states else EXIT_SKIPPED


if __name__ == "__main__":
    sys.exit(asyncio.run(refresh_all()))
