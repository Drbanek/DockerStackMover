import asyncio
import json
import logging

import httpx
import pytest

from app import backups, core, updates
from app.routes import updates as routes
from test_stacks import api as _api, finish  # noqa: F401

OLD, NEW = "a" * 40, "b" * 40
REPO = "services:\n  web:\n    image: ghcr.io/itsit-cz/is:${IS_VERSION:-latest}\n"
OPTIONS = {"repo": "itsit-cz/IS", "variable": "IS_VERSION", "path": "deploy/docker-compose.yml", "channel": "dev", "snapshot": False}
BASE = "/api/deploy/stacks/10/updates"


class GitHub:
    no_actions = False
    def __init__(self):
        self.head, self.compare, self.compose, self.fail, self.calls = NEW, "ahead", {OLD: REPO, NEW: REPO, "v1.2.0": REPO, "v1.1.0": REPO}, None, []
        self.releases = [("v1.1.0", False), ("v1.2.0", False), ("v2.0.0", True), ("nightly", False)]

    def __call__(self, request):
        path = request.url.path
        if path.endswith("/actions/workflows") and self.no_actions:
            return httpx.Response(403)
        self.calls.append((path, request.headers.get("authorization")))
        if self.fail:
            return httpx.Response(self.fail)
        if path.endswith("/runs"):
            assert request.url.params["status"] == "success"
            return httpx.Response(200, json={"workflow_runs": [{"head_sha": self.head, "created_at": "2026-12-27T10:00:00Z", "head_commit": {"message": "Head", "timestamp": "2026-12-27T10:00:00Z"}}]})
        if "/compare/" in path:
            return httpx.Response(200, json={"status": self.compare, "commits": [{"commit": {"message": m, "author": {"date": "2026-12-26T10:00:00Z"}}} for m in ("First\n\nbody", "Merge x", "Second")]})
        if path.endswith("/releases"):
            return httpx.Response(200, json=[{"tag_name": t, "name": None, "body": "Popis", "draft": False, "prerelease": p, "published_at": "2026-12-01T10:00:00Z"} for t, p in self.releases])
        if path.count("/") == 3 or path.endswith(("/contents/", "/workflows")):
            return httpx.Response(200, json={})
        text = self.compose.get(request.url.params["ref"])
        return httpx.Response(200, text=text) if text else httpx.Response(404)


@pytest.fixture
def github(world):
    gh, portainer = GitHub(), world.handle
    world.handle = lambda request: gh(request) if request.url.host == "api.github.com" else portainer(request)
    return gh


@pytest.fixture
def api(world, github, _api, monkeypatch):
    with core.db() as conn:
        conn.execute("DELETE FROM stack_updates"); conn.execute("DELETE FROM backup_runs"); conn.execute("DELETE FROM github_repos"); conn.execute("DELETE FROM app_settings WHERE key LIKE 'github_token:%'")
    core.setting_set("github_token", "gh-secret"); core.setting_set("app_api_url", "http://192.168.46.9:8082")
    monkeypatch.setattr(updates, "start_job", _api.start_job)
    monkeypatch.setattr(routes, "start_job", _api.start_job)

    async def tool(*_a, **_k): return 0, '{"status":"ok"}', {}
    monkeypatch.setattr(routes, "run_tool", tool)

    async def measure(*_a): return 10, 10000
    monkeypatch.setattr(backups, "_measure", measure)
    world.files[10] = REPO + "    ports:\n      - 10.200.1.11:20001:80\n"
    world.stacks[10]["Env"] = [{"name": "IS_VERSION", "value": OLD}, {"name": "SECRET", "value": "s"}]
    return _api


def setup(api, **extra):
    r = api.put(BASE, json={**OPTIONS, **extra}); assert r.status_code == 200, r.text
    return r.json()["check"]


def env(world):
    return {e["name"]: e["value"] for e in world.stacks[10]["Env"]}


def run(api, target=NEW):
    return api.post(BASE + "/run", json={"target": target})


def key(api, world):
    assert finish(api, api.post(BASE + "/key"))["status"] == "ok"
    return env(world)["DSM_UPDATE_TOKEN"]


def call(api, method, token, **kw):
    # An application has no session: neither cookie nor CSRF token.
    from fastapi.testclient import TestClient
    client = TestClient(core.app)
    return client.request(method, "/api/app/update", headers={"Authorization": "Bearer " + token}, **kw)


def test_dev_channel_offers_last_finished_build(api, github):
    check = setup(api)
    assert check["available"]["target"] == NEW and check["error"] is None and not check["customised"]
    assert [n["title"] for n in check["available"]["notes"]] == ["Second", "First"]
    assert all(auth == "Bearer gh-secret" for _, auth in github.calls)
    github.compare = "behind"
    assert api.post(BASE + "/check").json()["check"]["available"] is None
    github.head = OLD
    assert api.post(BASE + "/check").json()["check"]["available"] is None


def test_release_channel_ignores_prereleases_and_older(world, api, github):
    check = setup(api, channel="release")
    assert check["available"]["target"] == "1.2.0"
    world.stacks[10]["Env"][0]["value"] = "1.2.0"
    assert api.post(BASE + "/check").json()["check"]["available"] is None
    world.stacks[10]["Env"][0]["value"] = "1.0.9"
    assert [n["title"] for n in api.post(BASE + "/check").json()["check"]["available"]["notes"]] == ["1.2.0", "1.1.0"]


def test_overview_lists_offered_version(api):
    setup(api)
    assert api.get("/api/deploy").json()["updates"] == {"shop": "bbbbbbb"}


def test_update_replaces_compose_keeps_ports_and_variables(world, api, github):
    github.compose[NEW] = REPO + "    environment:\n      NEW: 1\n"
    setup(api)
    job = finish(api, run(api))
    assert job["status"] == "ok" and "bbbbbbb" in job["message"], job
    assert "NEW: 1" in world.files[10] and "10.200.1.11:20001:80" in world.files[10]
    assert env(world) == {"IS_VERSION": NEW, "SECRET": "s"}
    assert api.get("/api/deploy").json()["updates"] == {}
    check = api.get(BASE).json()["check"]
    assert check["current"] == NEW and check["available"] is None, "the deployed version is not offered again"


def test_manual_compose_change_is_reported_and_can_be_kept(world, api, github):
    world.files[10] += "    restart: always\n"
    assert setup(api)["customised"]
    assert not setup(api, path="")["customised"]
    assert finish(api, run(api))["status"] == "ok"
    assert "restart: always" in world.files[10]


def test_only_offered_version_can_be_deployed(world, api):
    setup(api)
    r = run(api, "c" * 40)
    assert r.status_code == 409 and "nenabízí" in r.text and not core.active_backups


def test_failed_deploy_returns_old_version_and_names_snapshot(world, api, github):
    setup(api, snapshot=True); before = world.files[10]
    github.compose[NEW] = REPO.replace("ghcr.io", "broken.io")
    world.deploy_error = "broken.io"
    job = finish(api, run(api))
    assert job["status"] == "failed" and "Vrátil jsem" in job["message"] and "lokálním snapshotu" in job["message"]
    assert world.files[10] == before and env(world)["IS_VERSION"] == OLD and world.stacks[10]["Status"] == 1
    assert len([v for v in world.volumes[1] if v.startswith("dsm-backup-")]) == 1


def test_unhealthy_version_is_rolled_back(world, api, monkeypatch):
    from app import stacks
    setup(api)
    results = [["shop-web-1 (Restarting)"], []]

    async def problems(*_a): return results.pop(0)
    monkeypatch.setattr(stacks, "container_problems", problems)
    job = finish(api, run(api))
    assert job["status"] == "failed" and "Restarting" in job["message"] and env(world)["IS_VERSION"] == OLD


def test_failed_snapshot_stops_update(world, api, monkeypatch):
    setup(api, snapshot=True)

    async def full(*_a): return 1000, 10
    monkeypatch.setattr(backups, "_measure", full)
    before = len([c for c in world.calls if c.startswith("PUT /api/stacks")])
    job = finish(api, run(api))
    assert job["status"] == "failed" and "málo místa" in job["message"]
    assert len([c for c in world.calls if c.startswith("PUT /api/stacks")]) == before and world.stacks[10]["Status"] == 1


def test_only_two_update_snapshots_are_kept(world, api, github):
    setup(api, snapshot=True)
    for version in ("b", "c", "d"):
        github.head = version * 40; github.compose[github.head] = REPO
        assert finish(api, run(api, github.head))["status"] == "ok"
    assert len([v for v in world.volumes[1] if v.startswith("dsm-backup-")]) == 2


def test_change_during_snapshot_cancels_update(world, api, monkeypatch):
    setup(api, snapshot=True); snapshot = updates.local_snapshot

    async def slow(name):
        result = await snapshot(name); world.files[10] += "# edited\n"
        return result
    monkeypatch.setattr(updates, "local_snapshot", slow)
    job = finish(api, run(api))
    assert job["status"] == "failed" and "mezitím" in job["message"] and world.files[10].endswith("# edited\n")


def test_application_reads_and_starts_only_its_own_update(world, api):
    setup(api); token = key(api, world)
    state = call(api, "GET", token).json()
    assert state["available"]["target"] == NEW and not state["running"]
    assert "SECRET" not in json.dumps(state) and "gh-secret" not in json.dumps(state)
    assert call(api, "POST", token, json={"target": "c" * 40}).status_code == 409
    r = call(api, "POST", token, json={"target": NEW})
    assert r.status_code == 202 and r.json()["label"] == "bbbbbbb"
    assert call(api, "GET", token).json()["running"]
    assert call(api, "POST", token, json={}).status_code == 409, "already running"
    for job in api.jobs:
        asyncio.run(job)
    api.jobs.clear()
    assert env(world)["IS_VERSION"] == NEW and call(api, "GET", token).json()["last"]["status"] == "ok"


def test_key_gives_no_other_access_and_can_be_revoked(world, api):
    from fastapi.testclient import TestClient
    setup(api); token = key(api, world)
    client = TestClient(core.app, headers={"Authorization": "Bearer " + token})
    assert client.get("/api/deploy").status_code == 401 and client.get("/api/deploy/stacks/10").status_code == 401
    with core.db() as conn:
        assert token not in conn.execute("SELECT token_hash FROM stack_updates").fetchone()[0]
    for bad in ("", "x", token + "x"):
        assert call(api, "GET", bad).status_code == 401
    assert api.delete(BASE + "/key").status_code == 200
    assert call(api, "GET", token).status_code == 401


def test_channel_needs_permission(world, api):
    setup(api); token = key(api, world)
    assert call(api, "GET", token, params={"channel": "release"}).status_code == 403
    setup(api, app_channel=True)
    assert call(api, "GET", token, params={"channel": "release"}).json()["available"]["target"] == "1.2.0"
    assert updates.get_config("shop")["check"]["channel"] == "dev", "DSM keeps showing its own channel"


def test_webhook_compatible_with_portainer(world, api):
    from fastapi.testclient import TestClient
    setup(api); key(api, world)
    url = env(world)["UPDATE_WEBHOOK_URL"].removeprefix("http://192.168.46.9:8082")
    client = TestClient(core.app)
    assert client.post(url + "x?IS_VERSION=" + NEW).status_code == 401
    assert client.post(url + "?IS_VERSION=" + "c" * 40).status_code == 409
    assert client.post(url + "?IS_VERSION=" + NEW).status_code == 202
    for job in api.jobs:
        asyncio.run(job)
    api.jobs.clear()
    assert env(world)["IS_VERSION"] == NEW


def test_failed_key_deploy_keeps_old_key(world, api):
    setup(api); token = key(api, world)
    world.deploy_error = "ghcr.io"
    assert finish(api, api.post(BASE + "/key"))["status"] == "failed"
    world.deploy_error = None
    assert env(world)["DSM_UPDATE_TOKEN"] == token and call(api, "GET", token).status_code == 200


def test_unreachable_dsm_does_not_touch_stack(world, api, monkeypatch):
    setup(api)

    async def refused(*_a, **_k): return 1, "wget: can't connect", {}
    monkeypatch.setattr(routes, "run_tool", refused)
    r = api.post(BASE + "/key")
    assert r.status_code == 409 and "není DSM dostupné" in r.text and "DSM_UPDATE_TOKEN" not in env(world)


def test_github_errors_are_readable(api, github):
    for code, text in ((401, "odmítl token"), (403, "oprávnění"), (404, "nenalezeno"), (500, "500")):
        github.fail = code
        assert text in setup(api)["error"]
    assert run(api).status_code == 502


@pytest.mark.parametrize("change", [{"repo": "a/b/c"}, {"repo": "../x"}, {"path": "../../etc"}, {"workflow": "a/b"}, {"variable": "A B"}, {"channel": "x"}, {"branch": "a b"}])
def test_invalid_options(api, change):
    r = api.put(BASE, json={**OPTIONS, **change})
    assert r.status_code == 400


def test_webhook_key_is_not_logged():
    record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4", "POST", "/api/app/webhook/SECRETKEY?IS_VERSION=1", "1.1", 202), None)
    assert all(f.filter(record) for f in logging.getLogger("uvicorn.access").filters)
    assert "SECRETKEY" not in record.getMessage() and "IS_VERSION=1" in record.getMessage()


OWN = "github_pat_" + "o" * 30


def test_own_token_wins_and_stays_with_its_stack(api, github):
    assert setup(api, github_token=OWN)["available"]
    assert {auth for _, auth in github.calls} == {"Bearer " + OWN}
    detail = api.get(BASE)
    assert detail.json()["github_token"] == "app" and OWN not in detail.text
    assert updates.github_token("other", "a/b") == ("gh-secret", "global")
    setup(api)  # an empty field keeps the token
    assert updates.github_token("shop", "itsit-cz/IS") == (OWN, "app")
    github.calls.clear()
    assert api.delete(BASE + "/github-token").status_code == 200
    assert {auth for _, auth in github.calls} == {"Bearer gh-secret"}


def test_public_repository_needs_no_token(api, github):
    core.setting_set("github_token", "")
    assert setup(api)["available"] and {auth for _, auth in github.calls} == {None}
    assert api.get(BASE).json()["github_token"] == ""


def test_own_token_is_removed_with_configuration(world, api):
    setup(api, github_token=OWN)
    assert api.delete(BASE).status_code == 200
    assert updates.github_token("shop", "itsit-cz/IS")[1] == "global"


def test_rejected_token_says_where_it_is_stored(api, github):
    github.fail = 401
    assert "v Nastavení" in setup(api)["error"]
    assert "u této aplikace" in setup(api, github_token=OWN)["error"]
    assert api.put(BASE, json={**OPTIONS, "github_token": "bad token"}).status_code == 400


def add_repo(api, repo, token=""):
    return api.put("/api/github/repos", json={"repo": repo, "token": token})


def test_each_repository_uses_its_own_token(api, github):
    one, two = "github_pat_" + "1" * 30, "github_pat_" + "2" * 30
    assert add_repo(api, "itsit-cz/IS", one).json() == {"missing": []}
    assert add_repo(api, "Drbanek/other", two).status_code == 200
    github.calls.clear(); setup(api, repo="ITSIT-cz/is")
    assert {auth for _, auth in github.calls} == {"Bearer " + one}, "names are case-insensitive"
    assert updates.github_token("x", "drbanek/other") == (two, "repo")
    listed = api.get("/api/github/repos")
    assert [(r["repo"], r["token"], r["stacks"]) for r in listed.json()["repos"]] == [("Drbanek/other", True, []), ("itsit-cz/IS", True, ["shop"])]
    assert one not in listed.text and one not in api.get(BASE).text
    assert api.get(BASE).json()["repos"] == ["Drbanek/other", "itsit-cz/IS"]


def test_empty_token_keeps_saved_one_and_delete_removes_it(api, github):
    assert add_repo(api, "itsit-cz/IS", OWN).status_code == 200 and add_repo(api, "itsit-cz/is").status_code == 200
    assert updates.get_repos() == {"itsit-cz/IS": OWN}
    assert api.delete("/api/github/repos", params={"repo": "itsit-cz/IS"}).status_code == 200 and updates.get_repos() == {}


def test_listed_public_repository_does_not_get_global_token(api, github):
    assert add_repo(api, "itsit-cz/IS").status_code == 200
    github.calls.clear(); setup(api)
    assert {auth for _, auth in github.calls} == {None}


def test_wrong_repository_or_token_is_not_saved(api, github):
    for code, text in ((401, "odmítl token"), (404, "nenalezeno")):
        github.fail = code
        r = add_repo(api, "itsit-cz/IS", OWN)
        assert r.status_code == 409 and text in r.text and OWN not in r.text
    assert add_repo(api, "nonsense").status_code == 400 and updates.get_repos() == {}


def test_missing_actions_permission_is_reported(api, github):
    github.no_actions = True
    assert add_repo(api, "itsit-cz/IS", OWN).json() == {"missing": ["Actions"]}


def test_global_token_can_be_removed(api):
    assert api.get("/api/github/repos").json()["global_token"]
    assert api.delete("/api/github/global-token").status_code == 200
    assert not api.get("/api/github/repos").json()["global_token"]


def test_repository_is_suggested_by_owner(world, api):
    world.files[10] = REPO.replace("itsit-cz/is:", "itsit-cz/is-api:")
    assert api.get(BASE).json()["suggest"]["repo"] == "itsit-cz/is-api"
    add_repo(api, "itsit-cz/IS")
    assert api.get(BASE).json()["suggest"]["repo"] == "itsit-cz/IS"


def test_only_administrator_manages_repositories(api):
    from fastapi.testclient import TestClient
    client = TestClient(core.app)
    assert client.get("/api/github/repos").status_code in (401, 403)
    assert client.put("/api/github/repos", json={"repo": "a/b"}).status_code in (401, 403)
    core.app.dependency_overrides[core.require_csrf] = lambda: {"user": "somebody", "csrf": "x"}
    try:
        assert client.put("/api/github/repos", json={"repo": "a/b"}).status_code == 403
        assert client.delete("/api/github/repos", params={"repo": "a/b"}).status_code == 403
        assert client.delete("/api/github/global-token").status_code == 403
    finally:
        del core.app.dependency_overrides[core.require_csrf]
