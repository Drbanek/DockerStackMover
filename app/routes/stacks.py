from ..core import *
from ..backup_tool import demux
from ..backups import rewrite_host_ips, get_runs
from ..recovery import delete_volume_retry, project_containers
from ..stacks import (parse_env, format_env, content_hash, check_stack, add_version, get_versions, run_create, run_update, start_job, remember_current, _volumes)


def _can(session):
    if not {"stacks", "admin"} & user_permissions(session.get("user", "")):
        raise HTTPException(403, "Permission denied")
    return session


def _read(session=Depends(current_session)):
    return _can(session)


def _write(session=Depends(require_csrf)):
    return _can(session)


async def _nodes():
    return {int(e["Id"]): e.get("Name") or "Endpoint " + str(e["Id"]) for e in migration_endpoints(await get_endpoints())}


async def _stack(stack_id):
    stack = next((s for s in await get_stacks() if int(s["Id"]) == stack_id), None)
    if not stack or int(stack["EndpointId"]) not in await _nodes():
        raise HTTPException(404, "Stack neexistuje nebo neleží na NODE")
    return stack


def _pending_migration(stack_id):
    """Return 'source' or 'target' while a finished migration waits for confirmation."""
    with db() as conn:
        rows = conn.execute("SELECT result_json FROM migrations WHERE status='success' AND result_json IS NOT NULL").fetchall()
    for row in rows:
        result = json.loads(row["result_json"]) or {}
        if not result.get("finalized"):
            for side in ("source", "target"):
                if int(result.get(side + "_stack_id") or 0) == stack_id:
                    return side


def _claim(stack, deleting=False):
    if stack["Id"] in active_backups or "update:" + stack["Name"] in active_backups or get_runs("stack_name=? AND status='running'", (stack["Name"],)):
        raise HTTPException(409, "Se stackem právě pracuje záloha nebo jiné nasazení")
    if active_migration_ids(stack["Id"]):
        raise HTTPException(409, "Právě probíhá migrace tohoto stacku")
    side = _pending_migration(int(stack["Id"]))
    if side == "source" or side and deleting:
        raise HTTPException(409, "Stack čeká na potvrzení nebo vrácení migrace")
    if int(stack.get("Status") or 0) == 3:
        raise HTTPException(409, "Portainer stack právě nasazuje")
    active_backups.add(stack["Id"])


def _env(payload):
    try:
        return parse_env(payload.get("env"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _refuse(check):
    if check["errors"]:
        raise HTTPException(400, " · ".join(check["errors"]))


@app.get("/api/deploy")
async def deploy_list(session=Depends(_read)):
    nodes = await _nodes()
    from ..updates import get_configs, current_version
    stacks = await get_stacks(); by_name = {s["Name"]: s for s in stacks}
    offered = {c["stack_name"]: c["check"]["available"]["label"] for c in get_configs() if c["check"] and c["check"]["available"]
               and c["stack_name"] in by_name and c["check"]["current"] == current_version(by_name[c["stack_name"]], c["options"])}
    return {"nodes": [{"id": i, "name": n} for i, n in nodes.items()],
            "updates": offered,
            "recent": [{k: v[k] for k in ("id", "stack_name", "created_at", "username", "kind", "status", "message")} for v in get_versions("kind!='current'", ())[:10]],
            "stacks": sorted(({"id": s["Id"], "name": s["Name"], "status": s.get("Status"), "endpoint": nodes[int(s["EndpointId"])], "endpoint_id": s["EndpointId"]}
                              for s in stacks if int(s["EndpointId"]) in nodes and not s["Name"].startswith("dsm-")), key=lambda s: s["name"])}


@app.get("/api/deploy/stacks/{stack_id}")
async def deploy_detail(stack_id: int, session=Depends(_read)):
    stack = await _stack(stack_id); compose = await get_stack_file(stack_id); env = stack.get("Env") or []
    detail = await build_detail(stack_id)
    return {"id": stack_id, "name": stack["Name"], "status": stack.get("Status"), "endpoint": detail["stack"]["endpoint"], "endpoint_id": stack["EndpointId"],
            "compose": compose, "env": format_env(env), "base": content_hash(compose, env), "git": bool(stack.get("GitConfig") or stack.get("WorkflowID")),
            "containers": [{k: c[k] for k in ("id", "name", "image", "state", "status")} for c in detail["containers"]],
            "domains": [d["host"] for d in detail["domains"] if d.get("host")], "volumes": sorted(await _volumes(stack["EndpointId"], stack["Name"])),
            "versions": [{k: v[k] for k in ("id", "created_at", "username", "kind", "status", "message")} for v in get_versions("stack_name=?", (stack["Name"],))]}


@app.get("/api/deploy/stacks/{stack_id}/versions/{version_id}")
async def deploy_version(stack_id: int, version_id: int, session=Depends(_read)):
    stack = await _stack(stack_id)
    version = next(iter(get_versions("id=? AND stack_name=?", (version_id, stack["Name"]))), None)
    if not version:
        raise HTTPException(404, "Verze neexistuje")
    compose, settings = version["compose"], get_endpoint_settings()
    if int(version["endpoint_id"]) != int(stack["EndpointId"]):
        old, new = settings.get(int(version["endpoint_id"]), {}), settings.get(int(stack["EndpointId"]), {})
        for key in ("host_ip", "lan_ip"):
            if old.get(key) and new.get(key):
                compose, _ = rewrite_host_ips(compose, [old[key]], new[key])
    return {"compose": compose, "env": format_env(version["env"])}


@app.get("/api/deploy/jobs/{version_id}")
async def deploy_job(version_id: int, session=Depends(_read)):
    version = next(iter(get_versions("id=?", (version_id,))), None)
    if not version:
        raise HTTPException(404, "Nasazení neexistuje")
    return {k: version[k] for k in ("id", "stack_name", "kind", "status", "message")}


@app.post("/api/deploy/check")
async def deploy_check(request: Request, session=Depends(_write)):
    p = await request.json()
    stack = await _stack(int(p["stack_id"])) if p.get("stack_id") else None
    endpoint_id = int(stack["EndpointId"] if stack else p.get("endpoint_id") or 0)
    if endpoint_id not in await _nodes():
        raise HTTPException(400, "Vyber NODE")
    check = await check_stack(stack["Name"] if stack else str(p.get("name") or "").strip(), endpoint_id, str(p.get("compose") or ""), _env(p), stack)
    return {"errors": check["errors"], "warnings": check["warnings"]}


@app.post("/api/deploy/stacks")
async def deploy_create(request: Request, session=Depends(_write)):
    p = await request.json(); env = _env(p); name = str(p.get("name") or "").strip(); endpoint_id = int(p.get("endpoint_id") or 0)
    if endpoint_id not in await _nodes():
        raise HTTPException(400, "Vyber NODE")
    claim = "new:" + name
    if claim in active_backups:
        raise HTTPException(409, "Stack " + name + " se právě nasazuje")
    active_backups.add(claim)
    try:
        check = await check_stack(name, endpoint_id, str(p.get("compose") or ""), env)
        _refuse(check)
        version_id = add_version(name, endpoint_id, check["compose"], env, session["user"], "create")
    except BaseException:
        active_backups.discard(claim)
        raise
    start_job(version_id, claim, run_create(version_id, name, endpoint_id, check["compose"], env))
    return {"job_id": version_id}


@app.put("/api/deploy/stacks/{stack_id}")
async def deploy_update(stack_id: int, request: Request, session=Depends(_write)):
    p = await request.json(); env = _env(p); stack = await _stack(stack_id)
    _claim(stack)
    try:
        previous = (await get_stack_file(stack_id), stack.get("Env") or [])
        if p.get("base") != content_hash(*previous):
            raise HTTPException(409, "Stack mezitím někdo změnil. Otevři ho znovu, ať změnu nepřepíšeš.")
        check = await check_stack(stack["Name"], stack["EndpointId"], str(p.get("compose") or ""), env, stack)
        _refuse(check)
        remember_current(stack, previous, session["user"])
        version_id = add_version(stack["Name"], stack["EndpointId"], check["compose"], env, session["user"], "update")
    except BaseException:
        active_backups.discard(stack["Id"])
        raise
    start_job(version_id, stack["Id"], run_update(version_id, stack, check["compose"], env, previous, bool(p.get("pull"))))
    return {"job_id": version_id}


@app.post("/api/deploy/stacks/{stack_id}/{action}")
async def deploy_action(stack_id: int, action: str, session=Depends(_write)):
    if action not in ("start", "stop"):
        raise HTTPException(404, "Neznámá akce")
    stack = await _stack(stack_id); _claim(stack)
    try:
        await (start_stack if action == "start" else stop_stack)(stack_id, stack["EndpointId"])
    finally:
        active_backups.discard(stack["Id"])
    return {"ok": True}


@app.delete("/api/deploy/stacks/{stack_id}")
async def deploy_delete(stack_id: int, request: Request, session=Depends(_write)):
    from .capacity import delete_stack
    from .proxy import proxy_route_delete
    p = await request.json(); stack = await _stack(stack_id); name, endpoint_id = stack["Name"], stack["EndpointId"]
    if p.get("confirm") != name:
        raise HTTPException(400, "Pro smazání napiš přesný název stacku")
    _claim(stack, deleting=True)
    try:
        # Routes first: if DNS or Traefik cannot be cleaned, the running stack stays untouched.
        for route in get_stack_proxy_routes(name):
            await proxy_route_delete(stack_id, int(route["id"]), session)
        volumes = sorted(await _volumes(endpoint_id, name)) if p.get("volumes") else []
        await delete_stack(stack_id, endpoint_id)
        with db() as conn:
            conn.execute("DELETE FROM backup_policies WHERE stack_name=?", (name,))
            conn.execute("DELETE FROM stack_versions WHERE stack_name=?", (name,))
            conn.execute("DELETE FROM stack_updates WHERE stack_name=?", (name,))
            conn.execute("DELETE FROM app_settings WHERE key=?", ("github_token:" + name,))
        failed = []
        for volume in volumes:
            try:
                await delete_volume_retry(endpoint_id, volume)
            except Exception as exc:
                failed.append(volume + ": " + str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Smazání selhalo: " + str(exc))
    finally:
        active_backups.discard(stack["Id"])
    return {"ok": True, "failed_volumes": failed}


@app.get("/api/deploy/stacks/{stack_id}/containers/{container_id}/logs")
async def deploy_logs(stack_id: int, container_id: str, tail: int = 300, session=Depends(_read)):
    stack = await _stack(stack_id)
    container = next((c for c in await project_containers(stack["EndpointId"], stack["Name"]) if c["Id"][:12] == container_id[:12]), None)
    if not container:
        raise HTTPException(404, "Kontejner do stacku nepatří")
    r = await docker_request(stack["EndpointId"], "GET", "/containers/" + container["Id"] + "/logs",
                             params={"stdout": "1", "stderr": "1", "tail": str(min(max(tail, 1), 2000))}, timeout=30)
    if r.status_code != 200:
        raise HTTPException(502, "Logy nelze načíst: " + r.text[:300])
    return {"log": demux(r.content)}
