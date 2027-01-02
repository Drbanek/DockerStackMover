"""DSM with made-up servers, stacks and failures, for looking at the pages without Portainer.

Usage: python tests/layout_server.py [port]      login: admin / long-password
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conftest  # noqa: E402  sets the database path before the application starts
import httpx  # noqa: E402
import uvicorn  # noqa: E402

from app import backup_tool, backups, core, stacks  # noqa: E402
from app.routes import backups as backup_routes, capacity, dns, proxy  # noqa: E402,F401

world = conftest.World()
GB = 1 << 30
RECORDS = [
    {"id": 1, "name": "_acme-challenge.long-subdomain.example.cz", "type": "TXT", "content": "v=spf1 include:_spf.example.cz include:mail.example.com -all " * 2, "ttl": 3600},
    {"id": 2, "name": "shop.example.cz", "type": "A", "content": "1.1.1.1", "ttl": 300},
    {"id": 3, "name": "example.cz", "type": "NS", "content": "ns1.example.cz", "ttl": 300}]


def handle(request):
    if request.url.host == "api.github.com":
        return httpx.Response(200, json=[{"tag_name": "v1.5.0", "name": "1.5.0", "body": "Opravy a nové funkce", "draft": False, "prerelease": False, "published_at": core.utcnow()}])
    response = world.handle(request)
    return response


def prepare():
    core.setting_set("portainer_url", "http://p.test"); core.setting_set("portainer_token", "t", True)
    core.setting_set("app_api_url", "http://192.168.1.9:8082")
    httpx.AsyncClient = lambda **k: conftest.REAL_CLIENT(**{**k, "transport": httpx.MockTransport(handle)})
    core.create_admin("admin", "long-password")
    for i, kind, name, config in (("a", "sftp", "Synology", {"path": "/zalohy", "host": "192.168.1.20", "port": 22, "user": "dsm", "password": "k" * 32}),
                                  ("b", "onedrive", "OneDrive", {"path": "DockerStackMover", "password": "k" * 32})):
        backup_tool.save_destination({"id": i, "name": name, "type": kind, "endpoint_id": 1, "config": config})
    plan = {"destinations": ["a", "b"], "mode": "snapshot", "schedule": "daily", "weekday": 6, "time": "02:30", "keep": {"daily": 7, "weekly": 4, "monthly": 6}}
    backups.save_policy("shop", plan); backups.save_policy("@dsm", {**plan, "schedule": "weekly"})
    for i, name, status, error in (("1", "@dsm", "ok", None), ("2", "shop", "failed", "Cíl: OneDrive: do cílové složky nelze zapisovat")):
        backups.save_run({"id": i, "kind": "backup", "stack_name": name, "status": status, "params": {}, "context": {}, "error": error, "created_at": core.utcnow(),
                          "steps": [{"name": "Cíl: Synology", "state": "ok", "message": "Hotovo"}] + ([{"name": "Cíl: OneDrive", "state": "error", "message": error}] if error else [])})
    for i in (1, 2):
        core.save_endpoint_setting(i, True, "10.200.%d.11" % i, "DC%d" % i, "1.1.1.%d" % i, role="NODE", lan_ip="127.0.0.1")
    core.save_stack_proxy_route("shop", "shop.example.cz", "web", 80, 20001)
    compose = conftest.COMPOSE.replace("services:", "# zkouška\nservices:", 1)
    for i, (name, endpoint) in enumerate((("blog", 1), ("wiki", 2), ("mariadb-main", 2), ("informacni-system", 1))):
        stopped = name == "mariadb-main"
        world.stacks[11 + i] = {"Id": 11 + i, "Name": name, "EndpointId": endpoint, "Status": 2 if stopped else 1}
        world.files[11 + i] = compose
        world.add(endpoint, name + "-web-1", name, [name + "_data"], state="exited" if stopped else "running"); world.volumes[endpoint].add(name + "_data")
    world.stacks[14]["Env"] = [{"name": "APP_VERSION", "value": "1.4.0"}]
    job = core.new_job(12, 1); job["status"] = "success"
    job["result"] = {"stack": "wiki", "source": "N2", "target": "N1", "source_stack_id": 12, "target_stack_id": 13, "volumes": ["wiki_data"]}; core.persist_job(job)
    stacks.add_version("informacni-system", 1, compose, [], "admin", "update", "ok", "Nasazeno, kontejnery běží")

    async def snapshots(_destination):
        return [{"id": "ab" * 32, "time": core.utcnow(), "tag": "stack:shop", "size": 851443712}, {"id": "cd" * 32, "time": core.utcnow(), "tag": "dsm", "size": 300000}]
    backup_routes.list_snapshots = snapshots

    async def certificates(force=False):
        now = datetime.now(timezone.utc)
        return {"checked_at": core.utcnow(), "errors": [], "certs": [
            {"host": h, "stack_id": i, "stack": n, "valid": d > 0, "days_left": d, "not_before": (now - timedelta(20)).isoformat(), "not_after": (now + timedelta(d)).isoformat(),
             "issuer": "O=Let's Encrypt/CN=R12", "verify": "expired"} for h, i, n, d in (("shop.example.cz", 10, "shop", 63), ("blog.example.cz", 11, "blog", 6), ("wiki.example.cz", 12, "wiki", -1))]}
    proxy.read_all_certificates = certificates

    def disk(total, percent):
        values = {"total": total * GB, "used": total * GB * percent // 100, "free": total * GB * (100 - percent) // 100}
        return {**values, "percent": percent, **{k + "_human": capacity.fmt_bytes(v) for k, v in values.items()}}

    async def node(endpoint):
        i = int(endpoint["Id"])
        return {"id": i, "name": endpoint["Name"], "cpu_count": 8, "ram_total": 32 * GB, "ram_used_containers": 9 * GB, "ram_available_estimate": (23 - 5 * i) * GB, "ram_used_human": "9 GB",
                "ram_total_human": "32 GB", "ram_available_human": "20 GB", "running_containers": 12, "cpu_percent_containers": 17.5 * i, "docker_used_human": "48 GB",
                "data_disk": disk(500, 38 if i == 1 else 88), "system_disk": disk(60, 41)}
    capacity.node_capacity = node


if __name__ == "__main__":
    prepare()
    uvicorn.run(core.app, port=int(sys.argv[1]) if len(sys.argv) > 1 else 8099, log_level="warning")
