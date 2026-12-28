import io
import re
import tarfile

import httpx
import pytest

from app import catalog, core, updates
from app.routes import catalog as routes
from test_stacks import api as _api, finish  # noqa: F401

APP = "name: Demo\ndescription: Popis\nversion: 1.2.0\nservice: web\nport: 80\nfields:\n  - {name: DB_PASSWORD, type: secret}\n  - {name: MODE, type: select, options: {a: A, b: B}}\n  - {name: USER_NAME, label: Jméno, pattern: '[a-z]+', default: karel}\n"
COMPOSE = "services:\n  web:\n    image: demo:${APP_VERSION}\n    environment:\n      P: ${DB_PASSWORD:?}\n      M: ${MODE}\n      U: ${USER_NAME}\n    volumes:\n      - data:/data\nvolumes:\n  data:\n"


def archive(files, prefix="o-r-abc/"):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as t:
        for name, text in files.items():
            info = tarfile.TarInfo(prefix + name); info.size = len(text.encode()); t.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


@pytest.fixture
def github(world):
    gh = type("GH", (), {"files": {"catalog/demo/app.yml": APP, "catalog/demo/compose.yml": COMPOSE}, "status": 200, "auth": []})()
    portainer = world.handle

    def handle(request):
        if request.url.host != "api.github.com":
            return portainer(request)
        gh.auth.append(request.headers.get("authorization"))
        if request.url.path.endswith("/tarball"):
            return httpx.Response(gh.status, content=archive(gh.files))
        return httpx.Response(200, json={})
    world.handle = handle
    return gh


@pytest.fixture
def api(world, github, _api, monkeypatch):
    with core.db() as conn:
        for table in ("stack_updates", "github_repos", "catalog_cache", "backup_runs"):
            conn.execute("DELETE FROM " + table)
    monkeypatch.setattr(routes, "start_job", _api.start_job)
    monkeypatch.setattr(updates, "start_job", _api.start_job)
    _api.routes = []

    async def route(stack_id, host, service, port):
        _api.routes.append((host, service, port))
    monkeypatch.setattr(routes, "create_proxy_route", route)
    return _api


def body(app="uptime-kuma", **extra):
    return {"source": "dsm", "id": app, "name": "kuma", "endpoint_id": 1, "values": {}, **extra}


def install(api, **extra):
    return api.post("/api/catalog/install", json=body(**extra))


def stack(world, name="kuma"):
    s = next(s for s in world.stacks.values() if s["Name"] == name)
    return s, {e["name"]: e["value"] for e in s["Env"]}, world.files[s["Id"]]


def test_every_builtin_template_is_valid():
    folders = {d.name for d in catalog.FOLDER.iterdir()}
    assert {a["id"] for a in catalog.builtin_apps()} == folders and len(folders) >= 6
    for a in catalog.builtin_apps():
        assert not re.search(r"^\s*-\s*[./~]", a["compose"], re.M), a["id"] + ": bind mount cannot be backed up"
        assert ":latest" not in a["compose"]


def test_list_has_templates_but_only_for_deployers(api):
    r = api.get("/api/catalog").json()
    assert {a["source"] for a in r["apps"]} == {"dsm"} and r["domains"] and [n["id"] for n in r["nodes"]]
    from fastapi.testclient import TestClient
    assert TestClient(core.app).get("/api/catalog").status_code == 401


def test_install_without_domain(world, api):
    job = finish(api, install(api))
    assert job["status"] == "ok", job
    s, env, compose = stack(world)
    version = next(a["version"] for a in catalog.builtin_apps() if a["id"] == "uptime-kuma")
    assert env == {"APP_VERSION": version} and "ports" not in compose and api.routes == []
    config = updates.get_config("kuma")
    assert config["options"]["channel"] == "catalog" and config["options"]["template"] == "uptime-kuma"


def test_install_with_domain_has_port_from_the_start(world, api):
    job = finish(api, install(api, app="nextcloud", domain="Cloud.Firma.cz"))
    assert job["status"] == "ok" and "https://cloud.firma.cz" in job["message"], job
    _, env, compose = stack(world)
    assert api.routes == [("cloud.firma.cz", "nextcloud", 80)]
    assert re.search(r"10\.200\.1\.11:\d+:80", compose) and env["APP_DOMAIN"] == "cloud.firma.cz"
    assert len(env["DB_PASSWORD"]) == 32 and env["DB_PASSWORD"] != env["ADMIN_PASSWORD"] and env["ADMIN_USER"] == "spravce"


def test_failed_domain_keeps_application_and_says_so(world, api, monkeypatch):
    async def fail(*_a): raise RuntimeError("PROXY nebeží")
    monkeypatch.setattr(routes, "create_proxy_route", fail)
    job = finish(api, install(api, domain="a.firma.cz"))
    assert job["status"] == "warning" and "PROXY nebeží" in job["message"] and stack(world) and updates.get_config("kuma")


def test_failed_install_leaves_nothing(world, api):
    world.deploy_error = "louislam"
    job = finish(api, install(api, domain="a.firma.cz"))
    assert job["status"] == "failed" and not api.routes and updates.get_config("kuma") is None
    assert "kuma" not in [s["Name"] for s in world.stacks.values()]


@pytest.mark.parametrize("extra, code, message", [
    ({"app": "nextcloud"}, 400, "potřebuje doménu"), ({"domain": "bad domain"}, 400, "tvar"), ({"endpoint_id": 3}, 400, "NODE"),
    ({"name": "shop"}, 400, "už existuje"), ({"app": "nope"}, 404, "není"), ({"source": "x/y"}, 404, "není"),
    ({"app": "vaultwarden", "domain": "v.firma.cz", "values": {"SIGNUPS_ALLOWED": "maybe"}}, 400, "možností"),
    ({"app": "nextcloud", "domain": "v.firma.cz", "values": {"ADMIN_USER": "a b"}}, 400, "nepovolený"),
    ({"app": "nextcloud", "domain": "v.firma.cz", "values": {"ADMIN_USER": "a\nX=1"}}, 400, "neplatná")])
def test_wrong_input_is_refused(api, extra, code, message):
    r = install(api, **extra)
    assert r.status_code == code and message in r.text, r.text
    assert not core.active_backups


def test_used_domain_is_refused(api):
    core.save_stack_proxy_route("shop", "taken.firma.cz", "web", 80, 20001)
    r = install(api, domain="taken.firma.cz")
    assert r.status_code == 409 and "shop" in r.text


def test_domain_needs_permission(world, api, monkeypatch):
    monkeypatch.setattr(routes, "user_permissions", lambda user: {"stacks"})
    assert not api.get("/api/catalog").json()["domains"]
    assert install(api, domain="a.firma.cz").status_code == 403


def test_old_data_blocks_reinstall(world, api, monkeypatch):
    async def volumes(*_a): return {"kuma_data"}
    monkeypatch.setattr(routes, "_volumes", volumes)
    r = install(api)
    assert r.status_code == 400 and "kuma_data" in r.text


def test_check_returns_compose_and_variables(world, api):
    r = api.post("/api/catalog/check", json=body("wordpress", domain="w.firma.cz")).json()
    assert r["errors"] == [] and "DB_PASSWORD=" in r["env"] and "wordpress:${APP_VERSION}" in r["compose"]
    assert "kuma" not in [s["Name"] for s in world.stacks.values()]


def add_catalog(api, **extra):
    return api.put("/api/github/repos", json={"repo": "me/apps", "token": "github_pat_" + "x" * 30, "catalog": True, **extra})


def test_own_catalog(world, api, github):
    assert add_catalog(api).json() == {"missing": [], "apps": 1, "catalog_error": None}
    assert set(github.auth) == {"Bearer github_pat_" + "x" * 30}
    assert [a["source"] for a in api.get("/api/catalog").json()["apps"] if a["id"] == "demo"] == ["me/apps"]
    assert finish(api, api.post("/api/catalog/install", json=body("demo", source="me/apps")))["status"] == "ok"
    _, env, _ = stack(world)
    assert env["MODE"] == "a" and env["USER_NAME"] == "karel"
    assert api.get("/api/github/repos").json()["repos"][0]["stacks"] == ["kuma"]


def test_outage_keeps_last_catalog(api, github):
    add_catalog(api); github.status = 500
    r = api.get("/api/catalog?force=1").json()
    assert "demo" in [a["id"] for a in r["apps"]] and "500" in r["sources"][0]["error"]


def test_removed_or_unmarked_repository_leaves_catalog(api):
    add_catalog(api); add_catalog(api, catalog=False)
    assert "demo" not in [a["id"] for a in api.get("/api/catalog").json()["apps"]]
    add_catalog(api); api.delete("/api/github/repos", params={"repo": "me/apps"})
    assert "demo" not in [a["id"] for a in api.get("/api/catalog").json()["apps"]]


def test_broken_template_does_not_hide_others(api, github):
    github.files["catalog/bad/app.yml"] = APP
    github.files["catalog/worse/app.yml"] = "a: ["; github.files["catalog/worse/compose.yml"] = COMPOSE
    r = add_catalog(api).json()
    assert r["apps"] == 1 and "bad:" in r["catalog_error"] and "worse:" in r["catalog_error"]


@pytest.mark.parametrize("app, compose, message", [
    (APP.replace("version: 1.2.0", "version: latest"), COMPOSE, "1.2.3"), (APP.replace("service: web", "service: x"), COMPOSE, "v compose není"),
    (APP, COMPOSE.replace("${MODE}", "${OTHER}"), "OTHER"), (APP, COMPOSE.replace("${APP_VERSION}", "1"), "APP_VERSION"),
    (APP, COMPOSE.replace("${MODE}", "${APP_DOMAIN}"), "required"), (APP.replace("port: 80", ""), COMPOSE, "port"),
    (APP.replace("version: 1.2.0", "version: 1.2.0\nwebsite: javascript:alert(1)"), COMPOSE, "https")])
def test_template_mistakes_are_explained(app, compose, message):
    with pytest.raises(ValueError, match=message):
        catalog.parse_app("demo", app, compose)


def test_archive_reads_only_catalog_files():
    files = catalog.read_archive(archive({"catalog/a/app.yml": "1", "catalog/a/other.yml": "2", "src/catalog/b/app.yml": "3", "app.yml": "4"}))
    assert files == {"a": {"app.yml": "1"}}
    with pytest.raises(RuntimeError, match="velký"):
        catalog.read_archive(archive({"catalog/a/app.yml": "x" * (catalog.MAX_FILE + 1)}))


def test_new_verified_version_is_offered_and_installed(world, api, github, monkeypatch):
    add_catalog(api); finish(api, api.post("/api/catalog/install", json=body("demo", source="me/apps")))
    s, before, compose = stack(world); url = "/api/deploy/stacks/%d/updates" % s["Id"]
    assert api.post(url + "/check").json()["check"]["available"] is None
    github.files["catalog/demo/app.yml"] = APP.replace("1.2.0", "1.3.0"); api.get("/api/catalog?force=1")
    check = api.post(url + "/check").json()["check"]
    assert check["available"]["target"] == "1.3.0" and check["error"] is None
    assert api.get(url).status_code == 200

    async def snapshot(_name): return {"status": "ok", "id": "x", "context": {}}
    monkeypatch.setattr(updates, "local_snapshot", snapshot)
    assert finish(api, api.post(url + "/run", json={"target": "1.3.0"}))["status"] == "ok"
    _, env, now = stack(world)
    assert env == {**before, "APP_VERSION": "1.3.0"} and now == compose


def test_major_version_is_not_skipped():
    a = {"version": "36.0.1", "versions": ["35.0.4", "34.0.9"], "one_major_at_a_time": True}
    assert catalog.next_version(a, "34.0.1") == "35.0.4" and catalog.next_version(a, "35.0.4") == "36.0.1"
    assert catalog.next_version(a, "36.0.1") is None and catalog.next_version(a, "own-build") is None
    with pytest.raises(RuntimeError, match="přeskočit"):
        catalog.next_version(a, "32.0.0")
    assert catalog.next_version({**a, "one_major_at_a_time": False}, "32.0.0") == "36.0.1"
