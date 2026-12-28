from ..core import *
from ..catalog import HOST, all_apps, build_env, find_app
from ..stacks import _volumes, add_version, check_stack, format_env, get_versions, run_create, set_version, start_job
from ..updates import delete_config, save_options
from .proxy import _backend_port_for_stack, _inject_backend_publish, create_proxy_route
from .stacks import _nodes, _read, _refuse, _write


@app.get("/api/catalog")
async def catalog_list(force: int = 0, session=Depends(_read)):
    apps, sources = await all_apps(bool(force))
    nodes = await _nodes()
    return {"apps": apps, "sources": sources, "nodes": [{"id": i, "name": n} for i, n in nodes.items()],
            "domains": bool({"migrations", "admin"} & user_permissions(session.get("user", "")))}


async def _prepare(p, session):
    """Return everything the deployment needs, or say what is wrong."""
    try:
        template = await find_app(str(p.get("source") or ""), str(p.get("id") or ""))
    except RuntimeError as exc:
        raise HTTPException(404, str(exc))
    name, endpoint_id = str(p.get("name") or "").strip(), int(p.get("endpoint_id") or 0)
    domain = str(p.get("domain") or "").strip().lower().rstrip(".")
    if endpoint_id not in await _nodes():
        raise HTTPException(400, "Vyber NODE")
    if domain and not HOST.fullmatch(domain):
        raise HTTPException(400, "Doména nemá správný tvar, zadej například web.firma.cz")
    if not domain and template["domain"] == "required":
        raise HTTPException(400, template["name"] + " potřebuje doménu")
    if domain and not {"migrations", "admin"} & user_permissions(session.get("user", "")):
        raise HTTPException(403, "K přidání domény nemáš oprávnění")
    try:
        env = build_env(template, p.get("values") if isinstance(p.get("values"), dict) else {}, domain)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    compose = template["compose"]
    if domain:
        with db() as conn:
            taken = conn.execute("SELECT stack_name FROM stack_proxy_routes WHERE host=?", (domain,)).fetchone()
        if taken:
            raise HTTPException(409, "Doménu " + domain + " už používá stack " + taken["stack_name"])
        host_ip = (get_endpoint_settings().get(endpoint_id, {}).get("host_ip") or "").strip()
        if not host_ip:
            raise HTTPException(409, "NODE nemá adresu pro směrování domén, doplň ji v Servery → Role a adresy")
        # The port is there from the beginning, adding the domain then does not restart a starting application.
        compose = _inject_backend_publish(compose, template["service"], host_ip, _backend_port_for_stack(name, template["service"], template["port"]), template["port"])
    check = await check_stack(name, endpoint_id, compose, env)
    left = sorted(await _volumes(endpoint_id, name)) if not check["errors"] else []
    if left:
        check["errors"].append("Na NODE zůstala data z dřívější instalace (" + ", ".join(left) + "). Zvol jiný název, nebo je smaž, nová hesla by k nim nepasovala.")
    return {"app": template, "source": str(p["source"]), "name": name, "endpoint_id": endpoint_id, "domain": domain, "env": env, "check": check}


@app.post("/api/catalog/check")
async def catalog_check(request: Request, session=Depends(_write)):
    r = await _prepare(await request.json(), session)
    return {**r["check"], "env": format_env(r["env"])}


@app.post("/api/catalog/install")
async def catalog_install(request: Request, session=Depends(_write)):
    p = await request.json(); name = str(p.get("name") or "").strip(); claim = "new:" + name
    if claim in active_backups:
        raise HTTPException(409, "Stack " + name + " se právě nasazuje")
    active_backups.add(claim)
    try:
        r = await _prepare(p, session)
        _refuse(r["check"])
        version_id = add_version(name, r["endpoint_id"], r["check"]["compose"], r["env"], session["user"], "create")
    except BaseException:
        active_backups.discard(claim)
        raise
    start_job(version_id, claim, _install(version_id, r))
    return {"job_id": version_id}


async def _install(version_id, r):
    name, template = r["name"], r["app"]
    delete_config(name)  # left by an older stack of the same name
    # The browser waits for the final state, so it must not see "ok" before the domain is done.
    await run_create(version_id, name, r["endpoint_id"], r["check"]["compose"], r["env"], final=not r["domain"])
    status = get_versions("id=?", (version_id,))[0]
    if status["status"] == "failed":
        return
    save_options(name, {"repo": "", "path": "", "variable": "APP_VERSION", "branch": "", "workflow": "", "channel": "catalog",
                        "catalog": r["source"], "template": template["id"], "snapshot": True, "app_channel": False})
    if not r["domain"]:
        return
    problem = status["message"] if status["status"] == "warning" else ""
    set_version(version_id, "deploying", "Přidávám doménu " + r["domain"])
    try:
        stack = next(s for s in await get_stacks() if s["Name"] == name)
        await create_proxy_route(stack["Id"], r["domain"], template["service"], template["port"])
    except Exception as exc:
        problem = (problem + " · " if problem else "") + "Aplikace je nasazená, ale doména se nepřidala: " + str(getattr(exc, "detail", "") or exc) + ". Zkus ji přidat v záložce Domény."
    set_version(version_id, "warning" if problem else "ok", problem or "Nainstalováno na https://" + r["domain"] + ". Vydání certifikátu může pár minut trvat.")
