import asyncio
import datetime as dt
import os
import subprocess
from types import SimpleNamespace

import pytest
from app import kali as kali_mod
from app import tool_images, updater
from redcell_core.repositories import system_updates as updates_repo

KALI = "ghcr.io/martian56/redcell-kali:latest"
MOBILE = "ghcr.io/martian56/redcell-mobile:latest"
GIB = 1024 ** 3


class Docker:
    def __init__(self):
        self.versions = {}
        self.published = {KALI: "1.3.5", MOBILE: "1.2.5"}
        self.pull_error = None
        self.reachable = True
        self.size = 10_700_000_000
        self.free = 100 * GIB
        self.pulled = []

    async def inspect(self, image):
        if not self.reachable:
            return None
        if image not in self.versions:
            return {}
        kind = kali_mod.MOBILE if "mobile" in image else kali_mod.KALI
        version = self.versions[image]
        return {"Size": self.size, "Config": {"Labels": {kind.label: version} if version else {}}}

    async def exec(self, *cmd, timeout=60.0):
        assert cmd[:2] == ("docker", "pull")
        self.pulled.append(cmd[2])
        if self.pull_error:
            return 1, f"latest: Pulling from martian56\n{self.pull_error}\n"
        self.versions[cmd[2]] = self.published[cmd[2]]
        return 0, "Status: Downloaded newer image"


@pytest.fixture
def docker(monkeypatch):
    fake = Docker()
    images = [(kali_mod.KALI, KALI), (kali_mod.MOBILE, MOBILE)]

    async def configured():
        return images

    fake.images = images
    monkeypatch.setenv("REDCELL_KALI_VERSION", "1.3.5")
    monkeypatch.setenv("REDCELL_MOBILE_VERSION", "1.2.5")
    monkeypatch.setattr(kali_mod, "inspect_image", fake.inspect)
    monkeypatch.setattr(tool_images, "_exec", fake.exec)
    monkeypatch.setattr(tool_images, "free_bytes", lambda: fake.free)
    monkeypatch.setattr(tool_images, "configured_images", configured)
    return fake


def _run(capsys):
    code = asyncio.run(tool_images.refresh_all())
    return code, capsys.readouterr().out.splitlines()


def test_older_images_on_the_server_are_pulled(docker, capsys):
    docker.versions = {KALI: "1.3.0", MOBILE: "1.2.0"}
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_OK and docker.pulled == [KALI, MOBILE]
    assert lines == ["The Kali image was updated from 1.3.0 to 1.3.5.",
                     "The mobile image was updated from 1.2.0 to 1.2.5."]


@pytest.mark.parametrize(("kali", "mobile"), [("1.3.5", "1.2.5"), ("1.4.0", "1.3.0")])
def test_current_or_newer_images_are_left_alone(docker, capsys, kali, mobile):
    docker.versions = {KALI: kali, MOBILE: mobile}
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_SKIPPED and docker.pulled == []
    assert lines == [f"The Kali image is already at {kali}.", f"The mobile image is already at {mobile}."]


def test_images_the_server_never_had_are_not_pulled(docker, capsys):
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_SKIPPED and docker.pulled == []
    assert lines == ["The Kali image is not on this server, so it was not downloaded.",
                     "The mobile image is not on this server, so it was not downloaded."]


@pytest.mark.parametrize(("present", "version"), [(KALI, "1.3.0"), (MOBILE, "1.2.0")])
def test_only_the_image_the_server_has_is_pulled(docker, capsys, present, version):
    docker.versions = {present: version}
    code, _ = _run(capsys)
    assert code == tool_images.EXIT_OK and docker.pulled == [present]


def test_a_failed_pull_is_reported_and_the_other_image_is_still_tried(docker, capsys):
    docker.versions = {KALI: "1.3.0", MOBILE: "1.2.0"}
    docker.pull_error = "Error response from daemon: TLS handshake timeout"
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_FAILED and docker.pulled == [KALI, MOBILE]
    assert lines[0] == ("The Kali image could not be downloaded and stays at 1.3.0: "
                        "Error response from daemon: TLS handshake timeout")


def test_a_pull_that_brings_no_newer_version_is_not_called_a_success(docker, capsys):
    docker.versions = {KALI: "1.3.0"}
    docker.published[KALI] = "1.3.0"
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_FAILED
    assert lines[0] == "The Kali image was pulled but is still at 1.3.0. Version 1.3.5 may not be published yet."


def test_an_image_that_does_not_fit_is_skipped_with_the_space_it_needs(docker, capsys):
    docker.versions = {KALI: "1.3.0"}
    docker.free = 9 * GIB
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_SKIPPED and docker.pulled == []
    assert "needs about 15 GB of free disk space and this server has 9.0 GB" in lines[0]
    assert f"docker image rm {KALI}, then run docker pull {KALI}" in lines[0]


def test_a_larger_copy_raises_the_space_needed():
    assert tool_images.needed_bytes({"Size": 20 * GIB}) == 29 * GIB
    assert tool_images.needed_bytes({"Size": 3 * GIB}) == tool_images.needed_bytes({})


def test_pinned_and_unlabelled_images_are_left_alone(docker, capsys):
    pinned = "ghcr.io/martian56/redcell-kali:1.3.0"
    docker.images[0] = (kali_mod.KALI, pinned)
    docker.versions = {pinned: "1.3.0", MOBILE: None}
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_SKIPPED and docker.pulled == []
    assert "pin the Kali image to 1.3.0" in lines[0] and "could not be compared" in lines[1]


def test_docker_out_of_reach_is_a_failure(docker, capsys):
    docker.reachable = False
    code, lines = _run(capsys)
    assert code == tool_images.EXIT_FAILED and "Docker could not be asked" in lines[0]


FAKE_DOCKER = """#!/bin/sh
case "$*" in
  *app.tool_images) echo "what happened"; echo noise >&2; exit "$TOOLS_EXIT" ;;
esac
"""


@pytest.mark.parametrize(("code", "mark"), [(0, "ok"), (3, "skip"), (1, "fail"), (125, "fail")])
def test_the_script_finishes_whatever_the_tools_step_does(tmp_path, code, mark):
    checkout, bin_dir = tmp_path / "checkout", tmp_path / "bin"
    checkout.mkdir()
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER, newline="\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"]]),
           "RC_STATE": (tmp_path / "state").as_posix(), "RC_UPDATE_ID": "upd-0123abcd",
           "RC_COMPOSE_DIR": checkout.as_posix(), "TOOLS_EXIT": str(code)}
    subprocess.run(["sh", "-c", updater.SCRIPT], cwd=checkout, env=env, check=True)
    state = tmp_path / "state/upd-0123abcd"
    marks = [line.split()[1:] for line in (state / "steps").read_text().splitlines()]
    assert marks[-5:] == [["restart", "start"], ["restart", "ok"], ["tools", "start"], ["tools", mark], ["done", "ok"]]
    assert (state / "tools.log").read_text() == "what happened\n"


def _reconcile(monkeypatch, tmp_path, marks, logs, alive=None):
    monkeypatch.setenv("REDCELL_UPDATE_STATE_DIR", str(tmp_path))
    row = SimpleNamespace(id="upd-0123abcd", from_version="0.24.0", to_version="0.25.0", started_at=None,
                          status="running", error=None, steps=[])
    folder = tmp_path / row.id
    folder.mkdir()
    (folder / "steps").write_text("".join(f"2027-01-02T10:00:00Z {key} {state}\n" for key, state in marks))
    for name, text in logs.items():
        (folder / f"{name}.log").write_text(text)

    async def running(s):
        return row

    async def finish(s, row, *, status, error=None, steps=None):
        row.status, row.error, row.steps = status, error, steps

    async def is_alive(update_id):
        return alive

    async def flush():
        return None

    monkeypatch.setattr(updates_repo, "running", running)
    monkeypatch.setattr(updates_repo, "finish", finish)
    monkeypatch.setattr(updater, "updater_running", is_alive)
    now = dt.datetime(2027, 1, 2, 10, 10, tzinfo=dt.UTC)
    asyncio.run(updater.reconcile(SimpleNamespace(flush=flush), "0.25.0", now=now))
    return row


STACK = [("files", "ok"), ("pull", "ok"), ("migrate", "ok"), ("restart", "ok")]


@pytest.mark.parametrize(("mark", "state"), [("ok", "done"), ("skip", "skipped"), ("fail", "failed")])
def test_the_update_succeeds_and_keeps_the_reason_of_the_tools_step(monkeypatch, tmp_path, mark, state):
    row = _reconcile(monkeypatch, tmp_path, [*STACK, ("tools", "start"), ("tools", mark), ("done", "ok")],
                     {"tools": "The Kali image says why.\n"})
    assert (row.status, row.error) == ("succeeded", None)
    assert (row.steps[-1]["key"], row.steps[-1]["state"]) == ("tools", state)
    assert row.steps[-1]["detail"] == "The Kali image says why."


def test_a_tools_step_that_could_not_start_shows_the_last_output_line(monkeypatch, tmp_path):
    row = _reconcile(monkeypatch, tmp_path, [*STACK, ("tools", "start"), ("tools", "fail"), ("done", "ok")],
                     {"tools": "", "tools-output": "noise\nno such service: api\n"})
    assert row.status == "succeeded" and row.steps[-1]["detail"] == "no such service: api"


def test_an_update_by_an_older_updater_has_no_tools_step(monkeypatch, tmp_path):
    row = _reconcile(monkeypatch, tmp_path, [*STACK, ("done", "ok")], {})
    assert row.status == "succeeded" and [s["key"] for s in row.steps] == ["files", "pull", "migrate", "restart"]


@pytest.mark.parametrize(("alive", "status", "state"), [(False, "succeeded", "failed"), (True, "running", "active")])
def test_a_stopped_updater_only_fails_the_tools_step(monkeypatch, tmp_path, alive, status, state):
    row = _reconcile(monkeypatch, tmp_path, [*STACK, ("tools", "start")], {}, alive=alive)
    assert row.status == status and row.steps[-1]["state"] == state
