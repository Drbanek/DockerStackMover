import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ["MOVER_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "mover.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import yaml

from app import core, recovery
from app import main  # noqa: F401  registers all routes
from app.routes import migration

REAL_CLIENT = httpx.AsyncClient
REAL_SLEEP = asyncio.sleep
COMPOSE = "services:\n  web:\n    image: nginx\n    ports:\n      - 10.200.1.11:20001:80\n"


class World:
    """In-memory Portainer (endpoints 1 source, 2 target, 3+4 proxies) and Váš Hosting DNS."""

    def __init__(self):
        self.stacks = {10: {"Id": 10, "Name": "shop", "EndpointId": 1, "Status": 1}}
        self.containers = {1: {}, 2: {}, 3: {}, 4: {}}
        self.volumes = {1: {"shop_data"}, 2: set(), 3: set(), 4: set()}
        self.records = {
            "1": {"name": "proxy1.example.cz", "type": "A", "content": "1.1.1.10", "ttl": 60},
            "2": {"name": "proxy2.example.cz", "type": "A", "content": "2.2.2.20", "ttl": 60},
            "3": {"name": "shop.example.cz", "type": "CNAME", "content": "proxy1.example.cz", "ttl": 60},
        }
        self.calls = []
        self.files = {10: COMPOSE}
        self.pending = {}
        self.deploy_error = None
        self.fail = {}
        self.next_id = 100
        self.add(1, "shop-web-1", "shop", ["shop_data"], ports=[{"IP": "10.200.1.11", "PrivatePort": 80, "PublicPort": 20001, "Type": "tcp"}])

    def add(self, eid, name, project=None, volumes=(), state="running", ports=()):
        self.next_id += 1
        cid = format(self.next_id, "x").ljust(64, "0")
        self.containers[eid][cid] = {
            "Id": cid, "Names": ["/" + name], "State": state, "Image": "nginx",
            "Status": "Up" if state == "running" else "Exited (0)", "Ports": list(ports),
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": "web"} if project else {},
            "Mounts": [{"Type": "volume", "Name": v} for v in volumes]}
        return cid

    def project(self, eid, name="shop"):
        return [c for c in self.containers[eid].values() if c["Labels"].get("com.docker.compose.project") == name]

    def handle(self, request):
        path, method = request.url.path, request.method
        self.tick()
        self.calls.append(method + " " + path)
        for key, (status, text) in self.fail.items():
            if re.search(key, method + " " + path):
                return httpx.Response(status, text=text)
        if re.search(r"/docker/containers/[^/]+/start$", path) and not 0 < len(request.content) <= 7:
            # Portainer Agent forwards an empty body with unknown length and Docker refuses it.
            return httpx.Response(400, json={"message": "starting container with non-empty request body was deprecated"})
        body = json.loads(request.content) if request.content[:1] == b"{" else {}
        return self.dns(method, path, body) if request.url.host == "dns.test" else self.portainer(method, path, body, request)

    def deploy(self, stack, compose, env):
        """Portainer 2.45 answers first and deploys in the background."""
        stack.update(Status=3, Env=env)
        self.pending[stack["Id"]] = [3, compose, self.files.get(stack["Id"])]
        self.files[stack["Id"]] = compose

    def tick(self):
        for stack_id, job in list(self.pending.items()):
            job[0] -= 1
            if job[0]:
                continue
            del self.pending[stack_id]
            stack = self.stacks.get(stack_id)
            if not stack:
                continue
            eid, name = stack["EndpointId"], stack["Name"]
            if self.deploy_error and self.deploy_error in job[1]:
                stack.update(Status=4, DeploymentStatus=[{"Status": 3}, {"Status": 4, "Message": "pull access denied"}])
                self.files[stack_id] = job[2] or job[1]
                self.volumes[eid].add(name + "_new")
                continue
            for c in self.project(eid, name):
                del self.containers[eid][c["Id"]]
            for service in yaml.safe_load(job[1])["services"]:
                helper = name.startswith("dsm-proxy-")
                self.add(eid, name + "-" + service + "-1", name, [] if helper or name != "shop" else ["shop_data"], "exited" if helper else "running")
            stack.update(Status=1, DeploymentStatus=[{"Status": 1}])

    def stats(self):
        usage = lambda total, system: {"cpu_usage": {"total_usage": total}, "system_cpu_usage": system, "online_cpus": 8}
        return httpx.Response(200, json={"memory_stats": {"usage": 1 << 30}, "cpu_stats": usage(200, 2000), "precpu_stats": usage(100, 1000)})

    def dns(self, method, path, body):
        if "/domains/example.cz/" not in path:
            return httpx.Response(404)
        if method == "GET":
            return httpx.Response(200, json=self.records)
        self.records[path.rsplit("/", 1)[1]].update(body)
        return httpx.Response(200, json={})

    def portainer(self, method, path, body, request):
        ok = lambda data=None, code=200: httpx.Response(code, json=data)
        if path == "/api/endpoints":
            return ok([{"Id": i, "Name": "N" + str(i), "URL": "tcp://10.200.%d.11:9001" % i} for i in (1, 2, 3, 4)])
        if path == "/api/stacks":
            return ok(list(self.stacks.values()))
        if path == "/api/stacks/create/standalone/string":
            eid = int(request.url.params["endpointId"]); self.next_id += 1
            self.stacks[self.next_id] = stack = {"Id": self.next_id, "Name": body["Name"], "EndpointId": eid, "file": body["StackFileContent"]}
            self.deploy(stack, body["StackFileContent"], body.get("Env"))
            return ok(stack)
        if m := re.fullmatch(r"/api/stacks/(\d+)(?:/(\w+))?", path):
            stack = self.stacks[int(m[1])]
            mine = self.project(stack["EndpointId"], stack["Name"])
            if m[2] == "file":
                return ok({"StackFileContent": self.files[stack["Id"]]})
            if method == "GET":
                return ok(stack)
            if method == "PUT":
                self.deploy(stack, body["StackFileContent"], body["Env"]); return ok(stack)
            if m[2] in ("start", "stop"):
                if stack["Status"] == 3 or m[2] == "start" and stack["Status"] in (1, 4):
                    return ok({"message": "conflict"}, 409)
                stack["Status"] = 1 if m[2] == "start" else 2
                for c in mine:
                    c["State"] = "running" if m[2] == "start" else "exited"
                return ok({})
            for c in mine:
                del self.containers[stack["EndpointId"]][c["Id"]]
            del self.stacks[int(m[1])]
            return ok(None, 204)
        m = re.fullmatch(r"/api/endpoints/(\d+)/docker(/.*)", path)
        eid, rest = int(m[1]), m[2]
        if rest == "/containers/json":
            rows = list(self.containers[eid].values())
            if "filters" in request.url.params:
                project = json.loads(request.url.params["filters"])["label"][0].split("=")[1]
                rows = self.project(eid, project)
            return ok(rows)
        if rest == "/containers/create":
            cid = self.add(eid, request.url.params["name"], volumes=[x["Source"] for x in body["HostConfig"]["Mounts"]], state="created")
            return ok({"Id": cid}, 201)
        if rest == "/volumes":
            return ok({"Volumes": [{"Name": v, "Labels": {"com.docker.compose.project": v.split("_")[0]}} for v in sorted(self.volumes[eid])]})
        if rest == "/volumes/create":
            self.volumes[eid].add(body["Name"]); return ok({}, 201)
        if m := re.fullmatch(r"/volumes/(.+)", rest):
            if m[1] not in self.volumes[eid]:
                return ok({}, 404)
            if method == "DELETE":
                if any(x["Name"] == m[1] for c in self.containers[eid].values() for x in c["Mounts"]):
                    return ok({"message": "volume is in use"}, 409)
                self.volumes[eid].discard(m[1]); return ok(None, 204)
            return ok({"Name": m[1], "Driver": "local"})
        if m := re.fullmatch(r"/containers/([0-9a-f]+)(?:/(\w+))?", rest):
            if method == "DELETE":
                self.containers[eid].pop(m[1], None); return ok(None, 204)
            if m[2] == "start":
                self.containers[eid][m[1]]["State"] = "running"; return ok(None, 204)
            if m[2] == "wait":
                return ok({"StatusCode": 0})
            if m[2] == "logs":
                return httpx.Response(200, text="5")
            if m[2] == "stats":
                return self.stats()
            if m[2] == "exec":
                return ok({}, 500)
        if rest == "/info":
            return ok({"MemTotal": 32 << 30, "NCPU": 8, "DockerRootDir": "/srv/docker"})
        if rest == "/system/df":
            return ok({"Volumes": [{"Name": v, "UsageData": {"Size": 1000}} for v in self.volumes[eid]], "Images": [{"RepoTags": ["nginx"], "Size": 500}]})
        if rest in ("/images/create", "/version"):
            return ok({})
        raise AssertionError("unexpected " + method + " " + path)


@pytest.fixture
def world(monkeypatch):
    w = World()
    with core.db() as conn:
        for table in ("migrations", "migration_locks", "app_settings", "managed_dns_records", "stack_proxy_routes"):
            conn.execute("DELETE FROM " + table)
    core.migration_jobs.clear()
    for key, value in {"portainer_url": "http://portainer.test", "portainer_token": "t",
                       "vas_hosting_api_url": "http://dns.test", "vas_hosting_api_key": "k"}.items():
        core.setting_set(key, value)
    for octet, site, ip in ((1, "DC1", "1.1.1.10"), (2, "DC2", "2.2.2.20")):
        core.save_site(site, "192.168.%d.0/24" % octet, octet, ip, "", "proxy%d.example.cz" % octet)
        core.save_endpoint_setting(octet, True, "10.200.%d.11" % octet, site, ip, role="NODE", lan_ip="192.168.%d.11" % octet)
        core.save_endpoint_setting(octet + 2, False, "10.200.%d.10" % octet, site, ip, role="PROXY")
    core.save_stack_proxy_route("shop", "shop.example.cz", "web", 80, 20001)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(**{**kw, "transport": httpx.MockTransport(w.handle)}))
    monkeypatch.setattr(asyncio, "sleep", lambda *_: REAL_SLEEP(0))

    def resolve(host, _resolver):
        record = next(r for r in w.records.values() if r["name"] in (host, host.split(".")[0]))
        return [record["content"]] if record["type"] == "A" else resolve(record["content"], _resolver)

    async def fine(*_args, **_kw):
        return {"ok": True, "domains": 1}
    monkeypatch.setattr(migration, "_resolve_public_a", resolve)
    monkeypatch.setattr(migration, "activate_stack_proxy_tls", fine)
    monkeypatch.setattr(migration, "verify_stack_proxy_tls", fine)
    return w


@pytest.fixture
def migrate(world):
    def run():
        async def go():
            job = core.new_job(10, 2)
            await migration.migration_worker(job)
            return job
        return asyncio.run(go())
    return run


@pytest.fixture
def restart(world):
    def run():
        async def go():
            core.migration_jobs.clear()
            recovery.recover_interrupted_migrations()
            await asyncio.gather(*list(recovery._TASKS))
        asyncio.run(go())
    return run
