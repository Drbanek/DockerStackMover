"""Backup scripts run for real (restic, rclone, SFTP server); only Docker and Portainer are simulated.

Needs root and the tools. CI runs this file inside alpine:3.22, the image used on the NODEs.
"""
import asyncio
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import conftest
from app import backup_tool, backups, core, recovery

TOOLS = all(shutil.which(t) for t in ("restic", "rclone", "ssh-keyscan")) and os.geteuid() == 0
real = pytest.mark.skipif(not TOOLS, reason="needs root, restic, rclone and ssh-keyscan")


class RealWorld(conftest.World):
    """Volumes are directories and helper containers really execute their command."""

    def __init__(self, root):
        super().__init__()
        self.root = root; self.meta = {}; self.crash_on = None; self.scripts = []
        self.write("shop_data", {"db/data.txt": "v1", "run.sh": "#!/bin/sh"})
        os.chmod(self.path(1, "shop_data") / "run.sh", 0o750)
        if os.geteuid() == 0:
            os.chown(self.path(1, "shop_data") / "run.sh", 999, 998)

    def path(self, eid, volume):
        p = self.root / str(eid) / volume; p.mkdir(parents=True, exist_ok=True)
        return p

    def write(self, volume, files, eid=1):
        for name, text in files.items():
            f = self.path(eid, volume) / name; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(text)

    def read(self, eid=1, volume="shop_data"):
        base = self.path(eid, volume)
        return {str(f.relative_to(base)): f.read_text() for f in base.rglob("*") if f.is_file()}

    def _execute(self, eid, cid):
        meta = self.meta[cid]
        for d in ("/dsm", "/backup", "/restore", "/v", "/source", "/target"):
            shutil.rmtree(d, ignore_errors=True)
        for m in meta["mounts"]:
            subprocess.run(["mkdir", "-p", m["Target"]], check=True)
            subprocess.run(["cp", "-a", str(self.path(eid, m["Source"])) + "/.", m["Target"]], check=True)
        if meta["tar"]:
            tarfile.open(fileobj=io.BytesIO(meta["tar"])).extractall("/", filter="fully_trusted")
        if meta["cmd"][1] == "/dsm/run.sh":
            self.scripts.append(Path("/dsm/run.sh").read_text())
        done = subprocess.run(meta["cmd"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={**os.environ, **dict(e.split("=", 1) for e in meta["env"])})
        for m in meta["mounts"]:
            if not m.get("ReadOnly"):
                target = self.path(eid, m["Source"]); shutil.rmtree(target)
                subprocess.run(["cp", "-a", m["Target"], str(target)], check=True)
        meta.update(code=done.returncode, log=done.stdout)
        meta["files"] = {str(f): f.read_bytes() for f in Path("/dsm").glob("*") if f.is_file()} if os.path.isdir("/dsm") else {}
        self.containers[eid][cid]["State"] = "exited"

    def portainer(self, method, path, body, request):
        m = re.fullmatch(r"/api/endpoints/(\d+)/docker/containers/([\w-]+)(?:/(\w+))?", path)
        if m and m[2] not in ("json", "create"):
            eid = int(m[1])
            cid = next((c for c, v in self.containers[eid].items() if m[2] in (c, v["Names"][0][1:])), None)
            if cid is None:
                return httpx.Response(404, json={})
            path = path.replace(m[2], cid); meta = self.meta.get(cid)
            if meta:
                if m[3] == "start":
                    if self.crash_on and self.crash_on(self.containers[eid][cid]):
                        raise asyncio.CancelledError
                    self._execute(eid, cid); return httpx.Response(204)
                if m[3] == "archive" and method == "PUT":
                    meta["tar"] = request.content; return httpx.Response(200)
                if m[3] == "archive":
                    data = meta["files"].get(request.url.params["path"])
                    return httpx.Response(404) if data is None else httpx.Response(200, content=backup_tool.pack({"f": data}))
                if m[3] == "json":
                    return httpx.Response(200, json={"State": {"Status": self.containers[eid][cid]["State"], "ExitCode": meta.get("code")}})
                if m[3] == "wait":
                    return httpx.Response(200, json={"StatusCode": meta["code"]})
                if m[3] == "logs":
                    log = meta.get("log", b"")
                    return httpx.Response(200, content=b"\x01\0\0\0" + len(log).to_bytes(4, "big") + log)
        response = super().portainer(method, path, body, request)
        if path.endswith("/containers/create"):
            self.meta[response.json()["Id"]] = {"cmd": body["Cmd"], "env": body.get("Env") or [], "mounts": body["HostConfig"]["Mounts"], "tar": None}
        if method == "DELETE" and "/volumes/" in path and response.status_code == 204:
            shutil.rmtree(self.root / re.search(r"endpoints/(\d+)", path)[1] / path.rsplit("/", 1)[1], ignore_errors=True)
        return response


@pytest.fixture
def world(monkeypatch, tmp_path, request):
    monkeypatch.setattr(conftest, "World", lambda: RealWorld(tmp_path / "volumes"))
    w = conftest.world.__wrapped__(monkeypatch) if hasattr(conftest.world, "__wrapped__") else conftest.world.__pytest_wrapped__.obj(monkeypatch)
    apk = tmp_path / "bin"; apk.mkdir(); (apk / "apk").write_text("#!/bin/sh\nexit 0\n"); (apk / "apk").chmod(0o755)
    if not os.path.exists("/etc/alpine-release") and shutil.which("busybox"):
        for tool in ("sh", "tar", "find", "du", "df", "awk", "cut", "tail", "head"):
            (apk / tool).symlink_to(shutil.which("busybox"))
    monkeypatch.setenv("PATH", str(apk) + ":" + os.environ["PATH"])
    monkeypatch.setenv("RESTIC_CACHE_DIR", str(tmp_path / "cache"))
    with core.db() as conn:
        for table in ("backup_destinations", "backup_policies", "backup_runs"):
            conn.execute("DELETE FROM " + table)
    core.active_backups.clear()
    return w


@pytest.fixture
def nas(tmp_path):
    root = tmp_path / "nas"; (root / "backup").mkdir(parents=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    server = subprocess.Popen(["rclone", "serve", "sftp", str(root), "--addr", "127.0.0.1:%d" % port, "--user", "dsm", "--pass", "p a$s'\"1"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close(); break
        except OSError:
            time.sleep(0.05)
    yield {"type": "sftp", "name": "Synology", "endpoint_id": 1, "host": "127.0.0.1", "port": port, "user": "dsm", "sftp_password": "p a$s'\"1", "path": "/backup/dsm", "root": root}
    server.kill(); server.wait()


@pytest.fixture
def api(world):
    core.sessions["t"] = {"user": "admin", "csrf": "c"}
    if core.setup_required():
        core.create_admin("admin", "long-password")
    # No lifespan: tests drive the queue themselves.
    client = TestClient(core.app, cookies={core.SESSION_COOKIE: "t"}, headers={"X-CSRF-Token": "c"})
    client.base = "/api/remote-backups"
    return client


def work(run_id=None):
    async def go():
        for run in reversed(backups.get_runs("status='queued'")):
            await backups.execute(run)
    asyncio.run(go())
    return backups.get_runs("id=?", (run_id,))[0] if run_id else None


def add_nas(api, nas, **extra):
    r = api.post(api.base + "/destinations", json={k: v for k, v in {**nas, **extra}.items() if k != "root"})
    assert r.status_code == 200, r.text
    return r.json()


def plan(api, destination, stack="shop", **extra):
    r = api.put(api.base + "/policies/" + stack, json={"destinations": [destination], "mode": "snapshot", "schedule": "daily", "time": "02:30", "keep": {"daily": 2}, **extra})
    assert r.status_code == 200, r.text


def backup(api, stack="shop"):
    r = api.post(api.base + "/policies/" + stack + "/run"); assert r.status_code == 200, r.text
    return work(r.json()["run_id"])


def snapshots(api, destination):
    r = api.get(api.base + "/destinations/" + destination + "/snapshots"); assert r.status_code == 200, r.text
    return r.json()["snapshots"]


def restore(api, **body):
    r = api.post(api.base + "/restore", json={"stack_name": "shop", **body}); assert r.status_code == 200, r.text
    return work(r.json()["run_id"])


def assert_tidy(world):
    assert world.stacks[10]["Status"] == 1 and all(c["State"] == "running" for c in world.project(1))
    for eid in (1, 2):
        assert not [v for v in world.volumes[eid] if v.startswith("dsm-tmp-")]
        assert not [c for c in world.containers[eid].values() if "dsm-" in c["Names"][0]]
    assert not core.active_backups


@real
def test_backup_and_restore_in_place(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest)
    run = backup(api)
    assert run["status"] == "ok", run["error"]
    assert_tidy(world)
    assert world.calls.index("POST /api/stacks/10/start") < len(world.calls) - 1
    [snap] = snapshots(api, dest)
    assert snap["tag"] == "stack:shop"

    world.write("shop_data", {"db/data.txt": "broken", "extra": "x"})
    run = restore(api, destination=dest, snapshot=snap["id"])
    assert run["status"] == "ok", run["error"]
    assert world.read() == {"db/data.txt": "v1", "run.sh": "#!/bin/sh"}
    st = (world.path(1, "shop_data") / "run.sh").stat()
    assert (st.st_uid, st.st_gid, st.st_mode & 0o777) == (999, 998, 0o750)
    assert_tidy(world)

    # The state before the restore is a local snapshot: it can be put back and deleted.
    local = api.get("/api/backups").json()["backups"][0]["value"]["id"]
    run = work(api.post("/api/backups/" + local + "/restore").json()["run_id"])
    assert run["status"] == "ok", run["error"]
    assert world.read()["db/data.txt"] == "broken"
    for b in api.get("/api/backups").json()["backups"]:
        assert api.delete("/api/backups/" + b["value"]["id"]).status_code == 200
    assert world.volumes[1] == {"shop_data"}


@real
def test_secrets_never_reach_container_metadata_or_storage(world, api, nas):
    created = add_nas(api, nas); plan(api, created["id"])
    world.write("shop_data", {"secret.txt": "PLAINTEXT-MARKER"})
    seen = []
    execute = world._execute
    world._execute = lambda eid, cid: (seen.append(json.dumps(world.meta[cid], default=lambda _: "")), execute(eid, cid))
    assert backup(api)["status"] == "ok"
    for secret in (nas["sftp_password"], created["password"]):
        assert not any(json.dumps(secret)[1:-1] in s for s in seen)
        assert secret not in api.get(api.base).text
    assert not any(b"PLAINTEXT-MARKER" in f.read_bytes() for f in nas["root"].rglob("*") if f.is_file())


@real
def test_restore_whole_stack_on_another_node(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest); backup(api)
    del world.stacks[10]; world.containers[1].clear(); world.volumes[1].clear()
    run = restore(api, destination=dest, snapshot=snapshots(api, dest)[0]["id"], target_id=2)
    assert run["status"] == "ok", run["error"]
    assert world.read(2) == {"db/data.txt": "v1", "run.sh": "#!/bin/sh"}
    stack = next(s for s in world.stacks.values() if s["EndpointId"] == 2)
    assert "10.200.2.11:20001:80" in stack["file"] and "10.200.1.11" not in stack["file"]
    assert "směrování domén" in run["steps"][-1]["message"]


@real
def test_failed_restore_to_new_node_leaves_nothing(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest); backup(api)
    snap = snapshots(api, dest)[0]["id"]
    world.fail["POST /api/stacks/create"] = (500, "boom")
    run = restore(api, destination=dest, snapshot=snap, target_id=2)
    assert run["status"] == "failed" and "boom" in run["error"]
    assert not world.volumes[2] and not world.containers[2]
    assert_tidy(world)


@real
def test_retention_keeps_other_stacks(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest, keep={"daily": 1}); plan(api, dest, "@dsm", keep={"daily": 1})
    assert backup(api, "@dsm")["status"] == "ok"
    for _ in range(3):
        assert backup(api)["status"] == "ok"
    assert sorted(s["tag"] for s in snapshots(api, dest)) == ["dsm", "stack:shop"]


@real
def test_dsm_settings_can_be_recovered_with_the_key_only(world, api, nas, tmp_path):
    created = add_nas(api, nas); plan(api, created["id"], "@dsm")
    assert backup(api, "@dsm")["status"] == "ok"
    out = tmp_path / "out"
    subprocess.run(["restic", "-r", str(nas["root"] / "backup/dsm"), "restore", "latest", "--tag", "dsm", "--target", str(out)],
                   env={**os.environ, "RESTIC_PASSWORD": created["password"]}, check=True, capture_output=True)
    import sqlite3
    db = sqlite3.connect(out / "backup/dsm/mover.db")
    assert db.execute("SELECT value FROM app_settings WHERE key='portainer_token'").fetchone()[0] == "t"
    # A fresh DSM can attach the repository with the same key, but not with another one.
    assert api.delete(api.base + "/policies/@dsm").status_code == 200
    assert api.delete(api.base + "/destinations/" + created["id"]).status_code == 200
    again = add_nas(api, nas, password=created["password"])
    assert len(snapshots(api, again["id"])) == 1
    r = api.post(api.base + "/destinations", json={**{k: v for k, v in nas.items() if k != "root"}, "password": "wrong-password-123"})
    assert r.status_code == 400 and "heslo repozitáře" in r.text


@real
@pytest.mark.parametrize("change, message", [({"sftp_password": "bad"}, "nelze zapisovat"), ({"port": 1}, "neodpovídá")])
def test_wrong_destination_is_not_saved(world, api, nas, change, message):
    r = api.post(api.base + "/destinations", json={**{k: v for k, v in nas.items() if k != "root"}, **change})
    assert r.status_code == 400 and message in r.text
    assert not backup_tool.get_destinations()


@real
def test_changed_host_key_is_refused(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest)
    d = backup_tool.get_destination(dest)
    other = "AAAAC3NzaC1lZDI1NTE5AAAAIJ" + "A" * 42
    d["config"]["known_hosts"] = "[127.0.0.1]:%d ssh-ed25519 %s\n" % (nas["port"], other); backup_tool.save_destination(d)
    assert backup(api)["status"] == "failed"
    assert_tidy(world)
    assert api.post(api.base + "/destinations", json={"id": dest, "name": "NAS", "endpoint_id": 1, "path": nas["path"], "host": nas["host"], "port": nas["port"], "user": "dsm", "reset_host_key": True}).status_code == 200
    assert backup(api)["status"] == "ok"


@real
def test_one_broken_destination_does_not_stop_the_other(world, api, nas):
    good = add_nas(api, nas)["id"]
    bad = backup_tool.get_destination(good); bad = {**bad, "id": "bad", "name": "A bad", "config": {**bad["config"], "port": 1}}
    backup_tool.save_destination(bad)
    plan(api, good, destinations=["bad", good])
    run = backup(api)
    assert run["status"] == "failed" and "A bad" in run["error"]
    assert len(snapshots(api, good)) == 1
    assert_tidy(world)


@real
@pytest.mark.parametrize("kind, crash", [("snapshot", "dsm-local-copy-"), ("backup", "dsm-local-copy-"), ("backup", "upload"), ("restore", "dsm-local-copy-"), ("restore", "replace")])
def test_dsm_restart_during_operation(world, api, nas, kind, crash):
    dest = add_nas(api, nas)["id"]; plan(api, dest); backup(api)
    snap = snapshots(api, dest)[0]["id"]
    world.write("shop_data", {"db/data.txt": "v2"}); before = world.read()

    crashed = []

    def crash_on(c):
        if hit(c):
            crashed.append(1)
        return bool(crashed)

    def hit(c):
        mounts = {m["Target"] for m in world.meta[c["Id"]]["mounts"]}
        if crash == "replace" and mounts == {"/source", "/target"} and "dsm-tool-" in c["Names"][0]:
            shutil.rmtree(world.path(1, "shop_data") / "db"); return True  # killed halfway through
        return crash in c["Names"][0] or crash == "upload" and any(t.startswith("/backup/volumes") for t in mounts)
    world.crash_on = crash_on
    # Cleanup in "finally" must not help either: a killed process runs none of it.
    with pytest.MonkeyPatch.context() as mp:
        remove = core.remove_container

        async def dead(*args):
            if crashed:
                raise asyncio.CancelledError
            await remove(*args)
        mp.setattr(backup_tool, "remove_container", dead); mp.setattr(core, "remove_container", dead)
        with pytest.raises(asyncio.CancelledError):
            if kind == "backup":
                backup(api)
            elif kind == "snapshot":
                asyncio.run(backups.local_snapshot("shop"))
            else:
                restore(api, destination=dest, snapshot=snap)
    assert crashed
    world.crash_on = None; core.active_backups.clear()

    async def recover():
        [run] = backups.get_runs("status='running'")
        await backups._recover(run)
    asyncio.run(recover())
    run = backups.get_runs()[0]
    assert run["status"] == "failed" and "restartoval" in run["error"] and "Úklid" not in [s["name"] for s in run["steps"]], run["steps"]
    assert world.read() == before
    assert_tidy(world)
    assert backup(api)["status"] == "ok"


@real
def test_not_enough_space_keeps_stack_running(world, api, nas, monkeypatch):
    dest = add_nas(api, nas)["id"]; plan(api, dest)

    async def full(*_): return 1000, 500
    monkeypatch.setattr(backups, "_measure", full)
    run = backup(api)
    assert run["status"] == "failed" and "málo místa" in run["error"]
    assert "POST /api/stacks/10/stop" not in world.calls


@real
def test_live_mode_and_bind_mount_warning(world, api, nas):
    dest = add_nas(api, nas)["id"]; plan(api, dest, mode="live")
    world.project(1)[0]["Mounts"].append({"Type": "bind", "Source": "/etc/shop"})
    run = backup(api)
    assert run["status"] == "ok" and "POST /api/stacks/10/stop" not in world.calls
    assert "/etc/shop" in next(s for s in run["steps"] if s["name"] == "Bind mounty")["message"]


def test_schedule_respects_prague_time_and_dst():
    at = lambda *a: datetime(*a, tzinfo=timezone.utc)
    daily = {"schedule": "daily", "time": "02:30"}
    assert backups.next_run(daily, at(2026, 12, 27, 12)).startswith("2026-12-28T01:30")
    assert backups.next_run(daily, at(2026, 7, 1, 0, 0)).startswith("2026-07-01T00:30")
    assert backups.next_run({"schedule": "weekly", "time": "03:00", "weekday": 6}, at(2026, 12, 28)).startswith("2027-01-03T02:00")
    assert backups.next_run({"schedule": "manual"}) is None


def test_missed_run_starts_once(world):
    backups.save_policy("shop", {"destinations": ["x"], "mode": "live", "keep": {}, "schedule": "daily", "time": "02:30"})
    with core.db() as conn:
        conn.execute("UPDATE backup_policies SET next_run_at='2020-01-01T00:00:00+00:00'")
    backups.enqueue_due(); backups.enqueue_due()
    assert len(backups.get_runs()) == 1 and backups.get_policies()[0]["next_run_at"] > core.utcnow()


def test_onedrive_token_is_verified_and_rotated(world, api, monkeypatch):
    graph = {"status": 200}
    dns = world.handle

    def handle(request):
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(graph["status"], json={"id": "D1", "driveType": "business"})
        return dns(request)
    world.handle = handle
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: conftest.REAL_CLIENT(**{**kw, "transport": httpx.MockTransport(handle)}))
    files = {}

    async def tool(_eid, script, given, collect=(), **_):
        files.update(given)
        return 0, "", {"/dsm/rclone.conf": given["dsm/rclone.conf"].replace('"R1"', '"R2"').encode()}
    monkeypatch.setattr(backup_tool, "run_tool", tool)
    body = {"type": "onedrive", "name": "OneDrive", "endpoint_id": 1, "path": "DockerStackMover", "tenant": "itsit.cz", "client_id": "abc",
            "token": 'Paste the following into your remote machine --->\n{"access_token":"A","refresh_token":"R1","expiry":"x"}\n<---End paste'}
    r = api.post(api.base + "/destinations", json=body); assert r.status_code == 200, r.text
    assert "drive_id = D1\n" in files["dsm/rclone.conf"] and "/itsit.cz/oauth2" in files["dsm/rclone.conf"]
    dest = r.json()["id"]
    asyncio.run(backup_tool.run_restic(backup_tool.get_destination(dest), ""))
    assert json.loads(backup_tool.get_destination(dest)["config"]["token"])["refresh_token"] == "R2"
    graph["status"] = 401
    assert "už neplatí" in api.post(api.base + "/destinations", json=body).text
    assert "refresh_token" in api.post(api.base + "/destinations", json={**body, "token": "nothing"}).text


@pytest.mark.parametrize("change", [{"path": "../x"}, {"path": "a\nb"}, {"host": "a;reboot"}, {"user": "a\nb"}, {"port": "x"}])
def test_unsafe_destination_input_is_rejected(world, api, change):
    body = {"type": "sftp", "name": "n", "endpoint_id": 1, "host": "nas", "port": 22, "user": "u", "sftp_password": "p", "path": "/b"}
    assert api.post(api.base + "/destinations", json={**body, **change}).status_code == 400


def test_api_requires_admin_and_csrf(world, api):
    api.headers.pop("X-CSRF-Token")
    assert api.post(api.base + "/restore", json={}).status_code == 403
    api.cookies.clear()
    assert api.get(api.base).status_code == 401
