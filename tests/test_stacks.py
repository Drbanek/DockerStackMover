import asyncio

import pytest
from fastapi.testclient import TestClient

from app import core, stacks
from app.routes import stacks as routes

NEW = "services:\n  app:\n    image: ghcr.io/x/app:${TAG}\n"


@pytest.fixture
def api(world, monkeypatch):
    core.sessions["d"] = {"user": "admin", "csrf": "c"}
    if core.setup_required():
        core.create_admin("admin", "long-password")
    with core.db() as conn:
        conn.execute("DELETE FROM stack_versions")
    core.active_backups.clear()
    client = TestClient(core.app, cookies={core.SESSION_COOKIE: "d"}, headers={"X-CSRF-Token": "c"})
    client.jobs = []

    def start_job(version_id, claim, work):
        async def job():
            try:
                await work
            except Exception as exc:
                stacks.set_version(version_id, "failed", str(exc))
            finally:
                core.active_backups.discard(claim)
        client.jobs.append(job())
    monkeypatch.setattr(routes, "start_job", start_job)
    client.start_job = start_job
    return client


def finish(api, response):
    assert response.status_code == 200, response.text
    for job in api.jobs:
        asyncio.run(job)
    api.jobs.clear()
    assert not core.active_backups
    return api.get("/api/deploy/jobs/" + str(response.json()["job_id"])).json()


def create(api, **extra):
    return api.post("/api/deploy/stacks", json={"name": "app", "endpoint_id": 2, "compose": NEW, "env": "TAG=1", **extra})


def edit(api, **extra):
    d = api.get("/api/deploy/stacks/10").json()
    return api.put("/api/deploy/stacks/10", json={"compose": d["compose"], "env": d["env"], "base": d["base"], **extra})


def check(api, compose, **extra):
    r = api.post("/api/deploy/check", json={"name": "app", "endpoint_id": 1, "compose": compose, "env": "", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_create_deploys_in_background(world, api):
    job = finish(api, create(api))
    assert job["status"] == "ok", job
    stack = next(s for s in world.stacks.values() if s["Name"] == "app")
    assert stack["EndpointId"] == 2 and stack["Env"] == [{"name": "TAG", "value": "1"}]
    assert "app" in [s["name"] for s in api.get("/api/deploy").json()["stacks"]]


def test_failed_create_leaves_nothing_and_name_is_free(world, api):
    world.deploy_error = "ghcr.io"; world.volumes[2].add("app_old")
    job = finish(api, create(api))
    assert job["status"] == "failed" and "pull access denied" in job["message"]
    assert "app" not in [s["Name"] for s in world.stacks.values()]
    assert world.volumes[2] == {"app_old"}, "only volumes made by this attempt may go"
    world.deploy_error = None
    assert finish(api, create(api))["status"] == "ok"


def test_update_keeps_history_and_can_go_back(world, api):
    original = world.files[10]
    assert finish(api, edit(api, compose=original.replace("nginx", "nginx:2"), env='A=1\nKEY="x\\ny"'))["status"] == "ok"
    assert world.stacks[10]["Env"][1]["value"] == "x\ny"
    d = api.get("/api/deploy/stacks/10").json()
    assert [v["kind"] for v in d["versions"]] == ["update", "current"]
    assert d["env"] == 'A=1\nKEY="x\\ny"'
    old = api.get("/api/deploy/stacks/10/versions/%d" % d["versions"][1]["id"]).json()
    assert old["compose"] == original
    finish(api, edit(api, **old))
    assert world.files[10] == original


def test_failed_update_returns_to_previous_version(world, api):
    before = world.files[10]; world.stacks[10]["Env"] = [{"name": "A", "value": "1"}]; world.deploy_error = "broken"
    job = finish(api, edit(api, compose=before.replace("nginx", "broken"), env="A=2"))
    assert job["status"] == "failed" and "Vrátil jsem" in job["message"]
    assert world.files[10] == before and world.stacks[10]["Status"] == 1 and world.stacks[10]["Env"][0]["value"] == "1"
    assert world.project(1)[0]["State"] == "running"


def test_change_made_elsewhere_is_not_overwritten(world, api):
    base = api.get("/api/deploy/stacks/10").json()["base"]
    world.files[10] += "# changed in Portainer\n"
    r = edit(api, base=base)
    assert r.status_code == 409 and "mezitím" in r.text and not core.active_backups


def test_crashing_container_is_reported(world, api, monkeypatch):
    add = world.add
    monkeypatch.setattr(world, "add", lambda *a, **k: _crash(world, add(*a, **k)))
    job = finish(api, create(api))
    assert job["status"] == "warning" and "Exited (1)" in job["message"]


def _crash(world, cid):
    for containers in world.containers.values():
        if cid in containers:
            containers[cid].update(State="exited", Status="Exited (1) 2 seconds ago")
    return cid


def test_route_port_is_put_back_and_service_protected(world, api):
    compose = "services:\n  web:\n    image: nginx\n"
    finish(api, edit(api, compose=compose))
    assert "10.200.1.11:20001:80" in world.files[10]
    r = edit(api, compose="services:\n  other:\n    image: nginx\n")
    assert r.status_code == 400 and "shop.example.cz" in r.text


@pytest.mark.parametrize("compose, message", [
    ("services: [", "platné YAML"), ("a: 1", "sekci services"), ("services:\n  a:\n    build: .\n", "build"),
    ("services:\n  a:\n    image: x\n    ports: ['20001:80']\n", "už používá shop-web-1"),
    ("services:\n  a:\n    image: x\n    ports: ['20000-20005:80-85']\n", "20001"),
    ("services:\n  a:\n    image: x\n    ports: ['81:80', '81:81']\n", "dvakrát"),
    ("services:\n  a:\n    image: x\n    container_name: shop-web-1\n", "už na NODE existuje"),
    ("services:\n  a:\n    image: x\n    env_file: .env\n", "stack.env"),
    ("services:\n  a:\n    image: ${IMG:?chybi}\n", "povinné proměnné: IMG"),
])
def test_check_finds_errors(world, api, compose, message):
    assert message in " ".join(check(api, compose)["errors"])


def test_check_warnings_and_clean_result(world, api):
    r = check(api, "services:\n  a:\n    image: x:$TAG\n    ports: ['8080:80']\n    volumes: ['/srv/x:/x', 'data:/data']\n")
    assert not r["errors"] and len(r["warnings"]) == 3
    r = check(api, "services:\n  a:\n    image: x:${TAG:-1}\n    ports: ['127.0.0.1:${P}:80']\n    command: echo $$HOME\n", env="P=8080")
    assert r == {"errors": [], "warnings": []}
    assert "už existuje" in check(api, NEW, name="shop")["errors"][0]
    assert "malá písmena" in check(api, NEW, name="Moje App")["errors"][0]


def test_delete_needs_name_and_keeps_data_by_default(world, api, monkeypatch):
    core.delete_stack_proxy_route("shop", core.get_stack_proxy_routes("shop")[0]["id"])
    send = lambda **b: api.request("DELETE", "/api/deploy/stacks/10", json=b)
    assert send(confirm="sho").status_code == 400
    assert send(confirm="shop").status_code == 200
    assert 10 not in world.stacks and world.volumes[1] == {"shop_data"}


def test_delete_stops_when_route_cannot_be_removed(world, api, monkeypatch):
    from app.routes import proxy

    async def broken(*_): raise RuntimeError("DNS")
    monkeypatch.setattr(proxy, "proxy_route_delete", broken)
    assert api.request("DELETE", "/api/deploy/stacks/10", json={"confirm": "shop", "volumes": True}).status_code == 502
    assert 10 in world.stacks and world.volumes[1] == {"shop_data"} and not core.active_backups


def test_other_operations_block_changes(world, api, migrate):
    core.active_backups.add(10)
    assert edit(api).status_code == 409
    core.active_backups.clear()
    job = migrate()
    assert job["status"] == "success"
    assert api.post("/api/deploy/stacks/10/start").status_code == 409, "source waits for confirmation"
    target = job["result"]["target_stack_id"]
    assert api.request("DELETE", "/api/deploy/stacks/%d" % target, json={"confirm": "shop"}).status_code == 409


def test_stop_and_start(world, api):
    assert api.post("/api/deploy/stacks/10/stop").status_code == 200 and world.stacks[10]["Status"] == 2
    assert api.post("/api/deploy/stacks/10/start").status_code == 200 and world.stacks[10]["Status"] == 1


def test_logs_only_from_own_containers(world, api):
    own = world.project(1)[0]["Id"][:12]; foreign = world.add(1, "other", "other")[:12]
    assert api.get("/api/deploy/stacks/10/containers/%s/logs" % own).json()["log"] == "5"
    assert api.get("/api/deploy/stacks/10/containers/%s/logs" % foreign).status_code == 404


def test_permission_and_csrf(world, api):
    with core.db() as conn:
        conn.execute("INSERT OR REPLACE INTO app_users(username,password_hash,updated_at,permissions,enabled) VALUES('mig','x','x','dashboard_read,migrations',1),('dep','x','x','stacks',1)")
    core.sessions["d"]["user"] = "mig"
    assert api.get("/api/deploy").status_code == 403
    core.sessions["d"]["user"] = "dep"
    assert api.get("/api/deploy").status_code == 200
    api.headers.pop("X-CSRF-Token")
    assert create(api).status_code == 403


def test_interrupted_deployment_is_marked(world, api):
    version = stacks.add_version("app", 2, NEW, [], "admin", "create")
    stacks.mark_interrupted_deployments()
    assert api.get("/api/deploy/jobs/%d" % version).json()["status"] == "warning"
