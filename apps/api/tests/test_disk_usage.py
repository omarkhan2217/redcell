import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import disk_usage as du
from app.deps import db
from app.main import app
from app.routers import disk as disk_router
from fastapi.testclient import TestClient
from redcell_core.repositories.runs import machines_of
from redcell_core.schemas import ExecutionSettings, User
from redcell_core.security import current_user

GB = 1024 ** 3
KALI = "ghcr.io/martian56/redcell-kali"
API = "ghcr.io/martian56/redcell-api"


def sha(n: int) -> str:
    return f"sha256:{n:064x}"


def image(n, tags=(), digests=(), size=GB, labels=None, **extra):
    return {"Id": sha(n), "RepoTags": list(tags), "RepoDigests": list(digests), "Size": size,
            "Created": "2026-12-01T10:00:00Z", "Config": {"Labels": labels or {}}, **extra}


CURRENT_KALI = image(1, [f"{KALI}:latest"], [f"{KALI}@{sha(101)}"], 6 * GB, {"io.redcell.kali.version": "1.4.0"})
OLD_KALI = image(2, [], [f"{KALI}@{sha(102)}"], 5 * GB, {"io.redcell.kali.version": "1.3.0"})
OLD_API = image(3, [f"{API}:0.22.0"], [f"{API}@{sha(103)}"])
CURRENT_API = image(4, [f"{API}:latest"], [f"{API}@{sha(104)}"])
REDIS = image(5, ["redis:7-alpine"], [f"redis@{sha(105)}"])
FOREIGN = image(6, ["nginx:latest"], [f"nginx@{sha(106)}"])
FOREIGN_UNTAGGED = image(7, [], [], labels={"io.redcell.kali.version": "1.3.0"})
ALL = {sha(n) for n in range(1, 21)}
OLD = {"images": [sha(2)]}


@pytest.fixture(autouse=True)
def _versions(monkeypatch):
    monkeypatch.setenv("REDCELL_VERSION", "0.24.0")
    monkeypatch.setenv("REDCELL_KALI_VERSION", "1.4.0")
    monkeypatch.setenv("REDCELL_MOBILE_VERSION", "1.2.0")


def rel(**execution):
    return du.release("0.24.0", ExecutionSettings(**execution))


def states(images, used=(), release=None):
    return {i.id: i.state for i in du.classify(images, used, release or rel())}


def test_classifies_current_old_and_foreign_images():
    found = du.classify([CURRENT_KALI, OLD_KALI, OLD_API, CURRENT_API, REDIS, FOREIGN, FOREIGN_UNTAGGED], [], rel())
    assert {i.id: i.state for i in found} == {
        sha(1): "in_use", sha(2): "old", sha(3): "old", sha(4): "in_use", sha(5): "in_use"}
    old = found[0]
    assert (old.repository, old.tags, old.version, old.size) == (KALI, [], "1.3.0", 5 * GB)
    assert found[-1].reason == "Expected by this release"


@pytest.mark.parametrize("used", [(sha(2), f"{KALI}:latest"), (sha(2), sha(2)), (sha(999), f"{KALI}@{sha(102)}")])
def test_an_image_any_container_uses_is_in_use(used):
    found = {i.id: i for i in du.classify([CURRENT_KALI, OLD_KALI], [used], rel())}
    assert found[sha(2)].state == "in_use" and found[sha(2)].reason == "Used by 1 container"
    assert found[sha(1)].reason == "Expected by this release"


def test_an_image_pinned_in_settings_is_never_old():
    pinned_tag = image(8, [f"{KALI}:1.2.0"], [f"{KALI}@{sha(108)}"])
    assert states([pinned_tag]) == {sha(8): "old"}
    assert states([pinned_tag], release=rel(docker_image=f"{KALI}:1.2.0")) == {sha(8): "in_use"}
    assert states([OLD_KALI], release=rel(docker_image=f"{KALI}@{sha(102)}")) == {sha(2): "in_use"}
    custom = image(9, ["me/kali:custom"])
    assert states([custom]) == {}
    assert states([custom], release=rel(docker_image="docker.io/me/kali:custom")) == {sha(9): "in_use"}


@pytest.mark.parametrize("pin", [sha(2), sha(2).removeprefix("sha256:"), sha(2)[:-1]])
def test_an_image_pinned_by_its_id_is_never_old(pin):
    found = du.classify([OLD_KALI], [], rel(docker_image=pin))
    assert [(i.repository, i.state) for i in found] == [(KALI, "in_use")]
    assert states([OLD_KALI], release=rel(docker_image=sha(999))) == {sha(2): "old"}
    assert states([FOREIGN], release=rel(docker_image=sha(6))) == {sha(6): "in_use"}


@pytest.mark.parametrize("tags", [
    [f"{API}:0.25.0"], [f"{API}:edge"], [f"{API}:0.24"], [f"{API}:0.22.0", "me/backup:api"], [f"{API}:0.22.0", f"{API}:mine"],
])
def test_an_image_that_is_not_clearly_superseded_is_kept(tags):
    assert states([image(10, tags)]) == {sha(10): "unused"}


@pytest.mark.parametrize(("version", "state"), [("1.3.9", "old"), ("1.4.0", "unused"), ("1.5.0", "unused")])
def test_an_untagged_image_is_old_only_below_the_expected_version(version, state):
    untagged = image(14, [], [f"{KALI}@{sha(114)}"], labels={"io.redcell.kali.version": version})
    assert states([untagged]) == {sha(14): state}


@pytest.mark.parametrize("labels", [{}, {"io.redcell.kali.version": "unknown"}])
def test_an_untagged_image_of_an_unknown_version_is_not_old(labels):
    found = du.classify([image(15, [], [f"{KALI}@{sha(115)}"], labels=labels)], [], rel())
    assert [(i.state, i.reason) for i in found] == [
        ("unused", "Its version could not be compared with this release")]


def test_an_untagged_image_is_not_old_when_the_expected_version_is_unknown():
    untagged = image(16, [], [f"{API}@{sha(116)}"], labels={"io.redcell.api.version": "0.22.0"})
    assert states([untagged]) == {sha(16): "old"}
    assert states([untagged], release=du.release("dev", ExecutionSettings())) == {sha(16): "unused"}


def test_a_development_build_does_not_call_tagged_app_images_old():
    dev = du.release("dev", ExecutionSettings())
    assert states([OLD_API, OLD_KALI], release=dev) == {sha(3): "unused", sha(2): "old"}


def test_untagged_images_in_the_containerd_store():
    label = {"io.redcell.kali.version": "1.3.0"}
    pulled = image(11, labels=label, Descriptor={"size": 1}, Identity={"Pull": [{"Repository": KALI}]})
    built = image(12, labels=label, Descriptor={"size": 1}, Identity={"Build": [{"Ref": "x"}]})
    unknown = image(13, labels=label, Descriptor={"size": 1})
    assert states([pulled, built, unknown]) == {sha(11): "old", sha(13): "unused"}


def test_stack_images_match_the_compose_file():
    compose = (Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text(encoding="utf8")
    used = {i for i in re.findall(r"^\s+image: (\S+)$", compose, re.M) if "redcell-" not in i}
    assert used == set(du.STACK_IMAGES)


def test_parse_df():
    text = ("Filesystem     1024-blocks     Used Available Capacity Mounted on\n"
            "/dev/mapper/a b   39350000 30000000   7350000      81% /\n")
    assert du.parse_df(text) == du.Disk(total=39350000 * 1024, used=30000000 * 1024, free=7350000 * 1024)
    assert du.parse_df("df: /x: No such file or directory") is None


class FakeDocker:
    def __init__(self, images, containers=(), refuse=()):
        self.images = {i["Id"]: i for i in images}
        self.containers = list(containers)
        self.refuse = set(refuse)
        self.calls = []
        self.free = 10 * GB

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def disk(self):
        return du.Disk(total=80 * GB, used=70 * GB, free=self.free)

    async def run(self, *args, timeout=60.0):
        self.calls.append(args)
        assert args[0] == "docker"
        match args[1:3]:
            case ("image", "ls"):
                return 0, "\n".join(self.images)
            case ("image", "inspect"):
                return 0, "\n".join(json.dumps(self.images[self.find(i)]) for i in args[5:])
            case ("container", "ls"):
                return 0, "\n".join(f"{n:064x}" for n in range(1, len(self.containers) + 1))
            case ("container", "inspect"):
                return 0, "\n".join(f"{i} {name}" for i, name in self.containers)
            case ("image", "rm"):
                for target in args[3:]:
                    found = self.find(target)
                    if found in self.refuse:
                        return 1, f"Error response from daemon: conflict: unable to delete {target}"
                    self.free += self.images.pop(found)["Size"] // 2
                return 0, "Deleted"
        raise AssertionError(args)

    def find(self, target):
        return next(k for k, v in self.images.items() if target == k or target in v["RepoTags"])

    @property
    def removed(self):
        return [c[3:] for c in self.calls if c[1:3] == ("image", "rm")]


def test_cleanup_removes_only_old_images_without_force():
    docker = FakeDocker([CURRENT_KALI, OLD_KALI, OLD_API, CURRENT_API, REDIS, FOREIGN, FOREIGN_UNTAGGED])
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert sorted(docker.removed) == [(f"{API}:0.22.0",), (sha(2),)]
    assert {i.id for i in result.removed} == {sha(2), sha(3)} and result.failed == []
    assert result.reclaimed == 3 * GB
    assert not any(a in ("-f", "--force", "prune", "volume") for c in docker.calls for a in c)


def test_cleanup_leaves_an_old_image_nobody_confirmed():
    docker = FakeDocker([CURRENT_KALI, OLD_KALI, OLD_API])
    result = asyncio.run(du.clean_up(docker, rel(), {sha(2)}))
    assert docker.removed == [(sha(2),)] and [i.id for i in result.removed] == [sha(2)] and result.failed == []


def test_cleanup_keeps_an_old_image_a_stopped_container_uses():
    docker = FakeDocker([CURRENT_KALI, OLD_KALI], containers=[(sha(2), f"{KALI}:latest")])
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == [] and result.removed == [] and result.reclaimed == 0
    assert ("docker", "container", "ls", "--all", "--quiet", "--no-trunc") in docker.calls


def test_cleanup_reports_what_docker_refused():
    docker = FakeDocker([OLD_KALI, OLD_API], refuse=[sha(2)])
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert [i.id for i in result.removed] == [sha(3)]
    assert [(i.id, "conflict" in why) for i, why in result.failed] == [(sha(2), True)]


def change_after_listing(docker, change):
    answer = docker.run

    async def run(*args, **kw):
        out = await answer(*args, **kw)
        if args[1:3] == ("container", "ls"):
            change(docker.images)
        return out

    docker.run = run


def test_cleanup_leaves_a_tag_that_moved_to_another_image():
    docker = FakeDocker([OLD_API, OLD_KALI])

    def move(images):
        images[sha(3)] = {**OLD_API, "RepoTags": []}
        images[sha(20)] = image(20, [f"{API}:0.22.0"])

    change_after_listing(docker, move)
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == [(sha(2),)] and sha(20) in docker.images
    assert [(i.id, why) for i, why in result.failed] == [
        (sha(3), f"{API}:0.22.0 now points to another image, so it was left alone.")]


def test_cleanup_leaves_an_untagged_image_that_got_a_tag():
    docker = FakeDocker([OLD_KALI])
    change_after_listing(docker, lambda images: images.update({sha(2): {**OLD_KALI, "RepoTags": [f"{KALI}:mine"]}}))
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == [] and "given a tag" in result.failed[0][1]


@pytest.mark.parametrize("answer", [(1, "Error response from daemon: No such image"), (0, "{"), (0, "")])
def test_cleanup_leaves_an_image_it_cannot_check_again(answer):
    docker = FakeDocker([OLD_API])
    listed = docker.run

    async def run(*args, **kw):
        return answer if args[-1] == f"{API}:0.22.0" else await listed(*args, **kw)

    docker.run = run
    result = asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == [] and "could not be checked again" in result.failed[0][1]


def test_nothing_is_removed_when_the_container_list_is_incomplete():
    docker = FakeDocker([OLD_KALI], containers=[(sha(2), "x")])
    answer = docker.run

    async def short(*args, **kw):
        return (0, "") if args[1:3] == ("container", "inspect") else await answer(*args, **kw)

    docker.run = short
    with pytest.raises(du.Unreachable):
        asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == []


@pytest.mark.parametrize("change", [
    {"Id": "--force"}, {"Id": f"{sha(2)}\n"}, {"Id": "$(reboot)"}, {"Id": None}, {"Size": "big"}, {"Config": "x"}])
def test_nothing_is_removed_when_docker_answers_with_bad_image_data(change):
    docker = FakeDocker([OLD_KALI])
    docker.images[sha(2)] = {**OLD_KALI, **change}
    with pytest.raises(du.Unreachable):
        asyncio.run(du.clean_up(docker, rel(), ALL))
    assert docker.removed == []


def test_a_server_that_never_answers_does_not_hang_the_request(monkeypatch):
    class Stuck:
        def __init__(self, *args, **kw):
            pass

        async def start(self):
            return None

        async def run(self, command):
            await asyncio.Event().wait()

        async def close(self):
            await asyncio.Event().wait()

    monkeypatch.setattr(du, "SSHBackend", Stuck)
    monkeypatch.setattr(du, "CLOSE_TIMEOUT", 0.01)

    async def go():
        async with du.RemoteMachine("203.0.113.9", "root", "pw") as m:
            return await m.run("docker", "info", timeout=0.01)

    assert asyncio.run(asyncio.wait_for(go(), 3)) == (124, "timed out")


def test_remote_machine_runs_quoted_commands_over_ssh(monkeypatch):
    sent = []

    class FakeSSH:
        def __init__(self, host, user, password=None, private_key=None):
            self.who = (host, user, password, private_key)

        async def start(self):
            return None

        async def close(self):
            sent.append("closed")

        async def run(self, command):
            sent.append(command)
            if command.startswith("docker info"):
                return SimpleNamespace(exit_code=0, output="/var/lib/docker [[driver-type io.containerd.snapshotter.v1]]")
            return SimpleNamespace(exit_code=0, output="h\n/dev/sda1 100 60 40 60% /\n")

    monkeypatch.setattr(du, "SSHBackend", FakeSSH)

    async def go():
        async with du.RemoteMachine("203.0.113.9", None, "pw") as m:
            assert m._ssh.who == ("203.0.113.9", "root", "pw", None)
            return await m.disk()

    assert asyncio.run(go()).free == 40 * 1024
    assert sent == ["docker info --format '{{.DockerRootDir}} {{.DriverStatus}}'", "df -Pk /var/lib/containerd", "closed"]


@pytest.mark.parametrize(("info", "present", "measured"), [
    ((0, "/mnt/big/docker [[Backing Filesystem extfs]]"), {"/mnt/big/docker", "/"}, "/mnt/big/docker"),
    ((0, "/var/lib/docker [[driver-type io.containerd.snapshotter.v1]]"), {"/var/lib/containerd", "/"},
     "/var/lib/containerd"),
    ((0, "/var/lib/docker [[Backing Filesystem extfs]]"), {"/"}, "/"),
    ((1, "Cannot connect to the Docker daemon"), {"/"}, "/"),
    (FileNotFoundError("docker"), {"/"}, "/"),
])
def test_this_host_measures_the_disk_docker_stores_images_on(monkeypatch, info, present, measured):
    seen = []

    async def answer(*args, timeout):
        if isinstance(info, Exception):
            raise info
        return info

    def usage(path):
        if path not in present:
            raise FileNotFoundError(path)
        seen.append(path)
        return SimpleNamespace(total=3, used=1, free=2)

    monkeypatch.setattr(du.updater, "_exec", answer)
    monkeypatch.setattr(du.shutil, "disk_usage", usage)
    assert asyncio.run(du.LocalMachine().disk()) == du.Disk(total=3, used=1, free=2)
    assert seen == [measured]


@pytest.mark.parametrize(("kind", "server", "attached", "expected"), [
    ("network", None, [], {None}),
    ("network", "a", [("a", "execution"), ("b", "pivot")], {"a", "b"}),
    ("network", None, [("b", "pivot")], {None, "b"}),
    ("mobile", None, [("c", "mobile")], {"c"}),
])
def test_machines_a_session_uses(kind, server, attached, expected):
    assert machines_of(kind, server, attached) == expected


@pytest.fixture
def api(monkeypatch):
    state = SimpleNamespace(docker=FakeDocker([CURRENT_KALI, OLD_KALI, FOREIGN]), live={}, updating=None,
                            update_ended=False, role="admin")

    class Session:
        async def commit(self):
            return None

    async def get_settings(s):
        return SimpleNamespace(execution={})

    async def live(s, server_id):
        return state.live.get(server_id, 0)

    async def running(s):
        return state.updating

    async def reconcile(s, current):
        if state.update_ended:
            state.updating = None

    async def get_server(s, sid):
        return SimpleNamespace(host="203.0.113.9", username="root") if sid == "srv-1" else None

    async def get_secret(s, sid):
        return "pw"

    monkeypatch.setattr(disk_router.settings_repo, "get", get_settings)
    monkeypatch.setattr(disk_router.runs_repo, "live_on_machine", live)
    monkeypatch.setattr(disk_router.updater, "reconcile", reconcile)
    monkeypatch.setattr(disk_router.updates_repo, "running", running)
    monkeypatch.setattr(disk_router.servers_repo, "get", get_server)
    monkeypatch.setattr(disk_router.servers_repo, "get_secret", get_secret)
    monkeypatch.setattr(du, "LocalMachine", lambda: state.docker)
    monkeypatch.setattr(du, "RemoteMachine", lambda *a: state.docker)
    monkeypatch.setitem(app.dependency_overrides, current_user,
                        lambda: User(id="u", username="ana", role=state.role))
    monkeypatch.setitem(app.dependency_overrides, db, lambda: Session())
    state.client = TestClient(app)
    return state


def test_api_lists_images_and_disk(api):
    body = api.client.get("/api/v1/system/disk/host").json()
    assert body["reachable"] is True and body["disk"]["free"] == 10 * GB and body["cleanupBlocked"] is None
    assert [(i["repository"], i["state"]) for i in body["images"]] == [(KALI, "old"), (KALI, "in_use")]


def test_api_cleanup_removes_only_confirmed_images_that_are_old(api):
    url = "/api/v1/system/disk/srv-1/cleanup"
    r = api.client.post(url, json={"images": [sha(1), sha(6)]})
    assert r.status_code == 200 and r.json()["removed"] == [] and api.docker.removed == []
    r = api.client.post(url, json={"images": [sha(1), sha(2), sha(6)]})
    assert r.status_code == 200 and [i["id"] for i in r.json()["removed"]] == [sha(2)]
    assert api.docker.removed == [(sha(2),)]


def test_api_cleanup_needs_the_confirmed_images(api):
    assert api.client.post("/api/v1/system/disk/host/cleanup").status_code == 422
    assert api.docker.calls == []


@pytest.mark.parametrize(("machine", "live"), [("host", None), ("srv-1", "srv-1")])
def test_api_cleanup_refuses_during_a_live_run_on_that_machine(api, machine, live):
    api.live = {live: 1}
    assert "run is using" in api.client.get(f"/api/v1/system/disk/{machine}").json()["cleanupBlocked"]
    assert api.client.post(f"/api/v1/system/disk/{machine}/cleanup", json=OLD).status_code == 409
    assert api.docker.removed == []
    other = "srv-1" if machine == "host" else "host"
    assert api.client.post(f"/api/v1/system/disk/{other}/cleanup", json=OLD).status_code == 200


def test_api_cleanup_refuses_during_an_update(api):
    api.updating = object()
    r = api.client.post("/api/v1/system/disk/host/cleanup", json=OLD)
    assert r.status_code == 409 and "update" in r.json()["detail"] and api.docker.removed == []


def test_api_cleanup_works_after_an_update_nobody_watched_to_the_end(api):
    api.updating, api.update_ended = object(), True
    assert api.client.get("/api/v1/system/disk/host").json()["cleanupBlocked"] is None
    assert api.client.post("/api/v1/system/disk/host/cleanup", json=OLD).status_code == 200


def test_api_is_admin_only(api):
    api.role = "operator"
    assert api.client.get("/api/v1/system/disk/host").status_code == 403
    assert api.client.post("/api/v1/system/disk/host/cleanup", json=OLD).status_code == 403
    assert api.docker.calls == []


def test_api_unreachable_and_unknown_server(api, monkeypatch):
    class Down(FakeDocker):
        async def __aenter__(self):
            raise du.Unreachable("The SSH connection timed out.")

    api.docker = Down([])
    body = api.client.get("/api/v1/system/disk/srv-1").json()
    assert body["reachable"] is False and body["error"] == "The SSH connection timed out." and body["images"] == []
    assert api.client.post("/api/v1/system/disk/srv-1/cleanup", json=OLD).status_code == 502
    assert api.client.get("/api/v1/system/disk/srv-gone").status_code == 404


def test_api_server_without_docker(api):
    async def missing(*args, **kw):
        return 127, "docker: command not found"

    api.docker.run = missing
    body = api.client.get("/api/v1/system/disk/srv-1").json()
    assert body["reachable"] is True and "not installed" in body["note"] and body["disk"]["free"] == 10 * GB
