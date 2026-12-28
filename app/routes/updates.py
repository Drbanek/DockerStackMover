from ..core import *
from ..backup_tool import run_tool
from ..stacks import add_version, get_versions, remember_current, run_update, start_job, VARIABLE
from ..catalog import remote_apps
from ..updates import (get_catalog_repos, github_token, set_github_token, get_repos, get_configs, save_repo, delete_repo, check_repo_access, get_config, save_options, delete_config, config_for_token, token_hash, app_api_url, check_update, current_version, start_app_update,
                       running_update, _set)
from .stacks import _read, _write, _stack, _claim

FIELDS = {"repo": (r"(?!.*\.\.)[\w.-]+/[\w.-]+", "Repozitář zadej jako vlastník/název", ""),
          "path": (r"(?!.*\.\.)[\w./-]*", "Neplatná cesta k compose", ""),
          "variable": (r"[A-Za-z_]\w*", "Neplatný název proměnné s verzí", ""),
          "branch": (r"(?!.*\.\.)[\w./-]+", "Neplatná větev", "main"),
          "workflow": (r"[\w.-]+", "Neplatný soubor workflow", "ci.yml"),
          "channel": ("dev|release", "Neplatný kanál", "release")}

TOKEN = re.compile(r"[\w-]{20,300}")


def _suggest(stack, compose):
    """Prefill the form from the Git link in Portainer and from the image names."""
    git = stack.get("GitConfig") or {}
    repo = re.search(r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", str(git.get("URL") or ""))
    image = re.search(r"image:\s*[\"']?ghcr\.io/([\w.-]+/[\w.-]+):\$\{?(\w+)", compose)
    name = repo[1] if repo else image[1] if image else ""
    listed = get_repos()
    if not repo and name.lower() not in [r.lower() for r in listed]:
        # An image is often named differently than its repository, the owner is the same.
        same_owner = [r for r in listed if r.split("/")[0].lower() == name.split("/")[0].lower()]
        name = same_owner[0] if len(same_owner) == 1 else name
    return {"repo": name, "path": str(git.get("ConfigFilePath") or ""), "variable": image[2] if image else ""}


def _job(row):
    return {k: row[k] for k in ("id", "status", "message", "created_at", "username")} if row else None


@app.get("/api/deploy/stacks/{stack_id}/updates")
async def updates_detail(stack_id: int, session=Depends(_read)):
    stack = await _stack(stack_id); config = get_config(stack["Name"]); compose = await get_stack_file(stack_id)
    if config and config["check"] and config["check"]["current"] != current_version(stack, config["options"]):
        config["check"] = await check_update(stack, config)  # the version changed since the last check
    try:
        url, url_error = app_api_url(), None
    except RuntimeError as exc:
        url, url_error = "", str(exc)
    used = {m[2] or m[5] for m in VARIABLE.finditer(compose)}
    return {"options": config and config["options"], "check": config and config["check"], "key": bool(config and config["token_hash"]),
            "github_token": github_token(stack["Name"], config["options"]["repo"] if config else "")[1], "repos": list(get_repos()), "url": url, "url_error": url_error, "suggest": _suggest(stack, compose),
            "reads": sorted(used & {"DSM_UPDATE_URL", "DSM_UPDATE_TOKEN", "UPDATE_WEBHOOK_URL"}), "last": _job(running_update(stack["Name"]))}


@app.put("/api/deploy/stacks/{stack_id}/updates")
async def updates_save(stack_id: int, request: Request, session=Depends(_write)):
    p = await request.json(); stack = await _stack(stack_id); options = {}
    for key, (pattern, message, default) in FIELDS.items():
        value = str(p.get(key) or default).strip()
        if not re.fullmatch(pattern, value):
            raise HTTPException(400, message)
        options[key] = value
    options["path"] = options["path"].strip("/")
    options["snapshot"] = bool(p.get("snapshot", True)); options["app_channel"] = bool(p.get("app_channel"))
    token = str(p.get("github_token") or "").strip()
    if token and not TOKEN.fullmatch(token):
        raise HTTPException(400, "Token GitHubu nemá správný tvar")
    save_options(stack["Name"], options)
    if token:
        set_github_token(stack["Name"], token)
    return {"check": await check_update(stack, get_config(stack["Name"]), force=True)}


@app.delete("/api/deploy/stacks/{stack_id}/updates")
async def updates_delete(stack_id: int, session=Depends(_write)):
    delete_config((await _stack(stack_id))["Name"])
    return {"ok": True}


@app.delete("/api/deploy/stacks/{stack_id}/updates/github-token")
async def updates_github_token_delete(stack_id: int, session=Depends(_write)):
    stack, _ = await _configured(stack_id)
    set_github_token(stack["Name"], "")
    return {"check": await check_update(stack, get_config(stack["Name"]), force=True)}


async def _configured(stack_id):
    stack = await _stack(stack_id); config = get_config(stack["Name"])
    if not config:
        raise HTTPException(409, "Aktualizace u stacku nejsou nastavené")
    return stack, config


@app.post("/api/deploy/stacks/{stack_id}/updates/check")
async def updates_check(stack_id: int, session=Depends(_write)):
    return {"check": await check_update(*await _configured(stack_id), force=True)}


async def _start_offered(stack, config, target, channel, username):
    """Only the version on offer can be deployed, so a key cannot be used to go back to an old one."""
    check = await check_update(stack, config, channel)
    if not check["available"] or target and check["available"]["target"] != target:
        check = await check_update(stack, config, channel, force=True)
    if check["error"]:
        raise HTTPException(502, check["error"])
    if not check["available"]:
        raise HTTPException(409, "Žádná novější verze není k dispozici")
    if target and check["available"]["target"] != target:
        raise HTTPException(409, "Verze " + target[:40] + " se nenabízí")
    if stack["Id"] in active_backups:
        raise HTTPException(409, "Se stackem právě pracuje záloha nebo jiné nasazení")
    _claim(stack); active_backups.discard(stack["Id"])  # the job takes it after the snapshot
    return await start_app_update(stack, config, check["available"]["target"], username), check["available"]


@app.post("/api/deploy/stacks/{stack_id}/updates/run")
async def updates_run(stack_id: int, request: Request, session=Depends(_write)):
    p = await request.json(); stack, config = await _configured(stack_id)
    job, _ = await _start_offered(stack, config, str(p.get("target") or ""), None, session["user"])
    return {"job_id": job}


@app.post("/api/deploy/stacks/{stack_id}/updates/key")
async def updates_key(stack_id: int, session=Depends(_write)):
    """Create the key and put it into the stack's variables. The application is redeployed once."""
    stack, config = await _configured(stack_id)
    try:
        url = app_api_url()
        code, log, _ = await run_tool(stack["EndpointId"], 'wget -q -T 5 -O - "$DSM_URL/health"\n', env={"DSM_URL": url}, timeout=60)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(409, str(exc))
    if code or '"ok"' not in log:
        raise HTTPException(409, "Z tohoto NODE není DSM dostupné na " + url + ". " + log.strip()[-200:])
    _claim(stack)
    try:
        token = secrets.token_urlsafe(32)
        ours = {"DSM_UPDATE_URL": url + "/api/app/update", "DSM_UPDATE_TOKEN": token, "UPDATE_WEBHOOK_URL": url + "/api/app/webhook/" + token}
        previous = (await get_stack_file(stack_id), stack.get("Env") or [])
        env = [e for e in previous[1] if e["name"] not in ours] + [{"name": k, "value": v} for k, v in ours.items()]
        remember_current(stack, previous, session["user"])
        version_id = add_version(stack["Name"], stack["EndpointId"], previous[0], env, session["user"], "key")
        _set(stack["Name"], "token_hash", token_hash(token))
    except BaseException:
        active_backups.discard(stack["Id"])
        raise

    async def deploy():
        if not await run_update(version_id, stack, previous[0], env, previous, False) and get_versions("id=?", (version_id,))[0]["status"] == "failed":
            _set(stack["Name"], "token_hash", config["token_hash"])
    start_job(version_id, stack["Id"], deploy())
    return {"job_id": version_id}


@app.delete("/api/deploy/stacks/{stack_id}/updates/key")
async def updates_key_delete(stack_id: int, session=Depends(_write)):
    stack, _ = await _configured(stack_id)
    _set(stack["Name"], "token_hash", None)
    return {"ok": True}


# --- repositories in Settings ---------------------------------------------------------------

@app.get("/api/github/repos")
async def repos_list(session=Depends(require_permission("admin"))):
    configs = [c for c in get_configs() if github_token(c["stack_name"], "")[1] != "app"]
    return {"global_token": bool(setting_get("github_token", "")),
            "repos": [{"repo": repo, "token": bool(token), "catalog": repo in get_catalog_repos(), "stacks": [c["stack_name"] for c in configs if (c["options"].get("catalog") or c["options"]["repo"]).lower() == repo.lower()]}
                      for repo, token in get_repos().items()]}


def _admin_write(session=Depends(require_csrf)):
    if "admin" not in user_permissions(session.get("user", "")):
        raise HTTPException(403, "Permission denied")
    return session


@app.put("/api/github/repos")
async def repos_save(request: Request, session=Depends(_admin_write)):
    p = await request.json(); repo = str(p.get("repo") or "").strip(); token = str(p.get("token") or "").strip()
    if not re.fullmatch(FIELDS["repo"][0], repo):
        raise HTTPException(400, FIELDS["repo"][1])
    if token and not TOKEN.fullmatch(token):
        raise HTTPException(400, "Token GitHubu nemá správný tvar")
    if not token and not p.get("public"):
        token = {k.lower(): v for k, v in get_repos().items()}.get(repo.lower(), "")
    try:
        missing = await check_repo_access(repo, token)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    save_repo(repo, token, bool(p.get("catalog")))
    if not p.get("catalog"):
        return {"missing": missing}
    repo = next(r for r in get_catalog_repos() if r.lower() == repo.lower())
    apps, error = await remote_apps(repo, force=True)
    return {"missing": [m for m in missing if m != "Actions"], "apps": len(apps), "catalog_error": error}


@app.delete("/api/github/repos")
async def repos_delete(repo: str, session=Depends(_admin_write)):
    delete_repo(repo)
    return {"ok": True}


@app.delete("/api/github/global-token")
async def global_token_delete(session=Depends(_admin_write)):
    setting_set("github_token", "", True)
    return {"ok": True}


# --- for applications ---------------------------------------------------------------------

async def _app(token):
    config = config_for_token(token)
    if not config:
        raise HTTPException(401, "Neplatný klíč")
    nodes = {int(e["Id"]) for e in migration_endpoints(await get_endpoints())}
    found = [s for s in await get_stacks() if s["Name"] == config["stack_name"] and int(s["EndpointId"]) in nodes and int(s.get("Status") or 0) != 2]
    if len(found) != 1:
        raise HTTPException(409, "Stack není jednoznačný, dokonči nejdřív přesun")
    return found[0], config


def _bearer(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _channel(config, value):
    if not value or value == config["options"]["channel"]:
        return None
    if value not in ("dev", "release") or not config["options"].get("app_channel"):
        raise HTTPException(403, "Tento kanál není v DSM povolený")
    return value


@app.get("/api/app/update")
async def app_update_state(request: Request, channel: str = "", force: int = 0):
    stack, config = await _app(_bearer(request))
    check = await check_update(stack, config, _channel(config, channel), force=bool(force))
    last = running_update(stack["Name"])
    return {"current": check["current"], "channel": check["channel"], "checked_at": check["checked_at"], "available": check["available"], "error": check["error"],
            "running": bool(last and last["status"] == "deploying"), "last": last and {k: last[k] for k in ("status", "message", "created_at")}}


@app.post("/api/app/update", status_code=202)
async def app_update_start(request: Request):
    stack, config = await _app(_bearer(request))
    try:
        p = await request.json()
    except ValueError:
        p = {}
    p = p if isinstance(p, dict) else {}
    _, offered = await _start_offered(stack, config, str(p.get("target") or ""), _channel(config, str(p.get("channel") or "")), "aplikace")
    return {"target": offered["target"], "label": offered["label"]}


@app.post("/api/app/webhook/{token}", status_code=202)
async def app_update_webhook(token: str, request: Request):
    """Same call as a Portainer stack webhook: POST ...?IS_VERSION=<version>."""
    stack, config = await _app(token)
    target = request.query_params.get(config["options"]["variable"], "")
    channel = None
    if target and config["options"].get("app_channel"):
        channel = _channel(config, "release" if re.fullmatch(r"\d+\.\d+\.\d+", target) else "dev")
    _, offered = await _start_offered(stack, config, target, channel, "aplikace")
    return {"target": offered["target"], "label": offered["label"]}
