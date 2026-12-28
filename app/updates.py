"""Application updates: find a new version on GitHub, deploy it, and let the application ask for it.

DSM holds the only GitHub token and the only access to Portainer. An application gets
a key that can do two things for its own stack: read the offered version and start it.
"""
import logging

import yaml

from .core import *
from .backups import local_snapshot, prune_update_snapshots
from .stacks import (add_version, check_stack, content_hash, get_versions, remember_current, run_update, set_version, start_job)

GITHUB = "https://api.github.com"
CHECK_TTL = 600
CHECK_EVERY = 1800
HEALTH_TIMEOUT = 300
RELEASE = re.compile(r"\d+\.\d+\.\d+")
COMMIT = re.compile(r"[0-9a-f]{40}")


class _HideWebhookKey(logging.Filter):
    """The key is part of a webhook address and must not end up in the access log."""
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(re.sub(r"(/api/app/webhook/)[^?\s]+", r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_HideWebhookKey())

with db() as _conn:
    _conn.execute("""CREATE TABLE IF NOT EXISTS stack_updates (stack_name TEXT PRIMARY KEY, options_json TEXT NOT NULL,
        token_hash TEXT, check_json TEXT, updated_at TEXT NOT NULL)""")
    _conn.execute("CREATE TABLE IF NOT EXISTS github_repos (repo TEXT PRIMARY KEY COLLATE NOCASE, token TEXT NOT NULL, updated_at TEXT NOT NULL)")
    if "catalog" not in [r["name"] for r in _conn.execute("PRAGMA table_info(github_repos)")]:
        _conn.execute("ALTER TABLE github_repos ADD COLUMN catalog INTEGER NOT NULL DEFAULT 0")


# --- configuration ---------------------------------------------------------------

def _row(r):
    return {"stack_name": r["stack_name"], "options": {**json.loads(r["options_json"]), "stack": r["stack_name"]}, "token_hash": r["token_hash"],
            "check": json.loads(r["check_json"]) if r["check_json"] else None}


def get_config(name):
    with db() as conn:
        r = conn.execute("SELECT * FROM stack_updates WHERE stack_name=?", (name,)).fetchone()
    return _row(r) if r else None


def get_configs():
    with db() as conn:
        return [_row(r) for r in conn.execute("SELECT * FROM stack_updates ORDER BY stack_name").fetchall()]


def save_options(name, options):
    with db() as conn:
        conn.execute("""INSERT INTO stack_updates(stack_name,options_json,updated_at) VALUES(?,?,?)
            ON CONFLICT(stack_name) DO UPDATE SET options_json=excluded.options_json, check_json=NULL, updated_at=excluded.updated_at""",
            (name, json.dumps(options), utcnow()))


def _set(name, column, value):
    assert column in ("token_hash", "check_json")
    with db() as conn:
        conn.execute("UPDATE stack_updates SET " + column + "=? WHERE stack_name=?", (value, name))


def delete_config(name):
    with db() as conn:
        conn.execute("DELETE FROM stack_updates WHERE stack_name=?", (name,))
        conn.execute("DELETE FROM app_settings WHERE key=?", ("github_token:" + name,))


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def config_for_token(token):
    with db() as conn:
        r = conn.execute("SELECT * FROM stack_updates WHERE token_hash=?", (token_hash(token),)).fetchone() if token else None
    return _row(r) if r else None


def app_api_url():
    """Address of DSM as seen from containers on the NODEs."""
    url = setting_get("app_api_url", "").strip().rstrip("/")
    if url:
        return url
    host = os.getenv("DSM_HOST_IP", "").strip()
    if not host or host.startswith("127."):
        raise RuntimeError("DSM nezná svou adresu pro aplikace. Vyplň ji v Nastavení → Integrace.")
    return "http://" + host + ":" + setting_get("dsm_public_backend_port", "8082")


# --- GitHub ------------------------------------------------------------------------

def get_repos():
    """{repository: token}; an empty token means a public repository."""
    with db() as conn:
        return {r["repo"]: unseal(r["token"]) for r in conn.execute("SELECT repo, token FROM github_repos ORDER BY repo COLLATE NOCASE").fetchall()}


def get_catalog_repos():
    with db() as conn:
        return [r["repo"] for r in conn.execute("SELECT repo FROM github_repos WHERE catalog=1 ORDER BY repo COLLATE NOCASE").fetchall()]


def save_repo(repo, token, catalog=False):
    with db() as conn:
        conn.execute("""INSERT INTO github_repos(repo,token,updated_at,catalog) VALUES(?,?,?,?)
            ON CONFLICT(repo) DO UPDATE SET token=excluded.token, updated_at=excluded.updated_at, catalog=excluded.catalog""", (repo, seal(token), utcnow(), int(catalog)))


def delete_repo(repo):
    with db() as conn:
        conn.execute("DELETE FROM github_repos WHERE repo=?", (repo,))
        conn.execute("DELETE FROM catalog_cache WHERE repo=?", (repo,))


def github_token(name, repo):
    """The application's own token, then the token of the listed repository, then the global
    one saved by DSM 2.6.0. Returns (token, "app" | "repo" | "global" | "")."""
    own = setting_get("github_token:" + name, "")
    if own:
        return own, "app"
    listed = {k.lower(): v for k, v in get_repos().items()}
    if repo.lower() in listed:
        return listed[repo.lower()], "repo" if listed[repo.lower()] else ""
    shared = setting_get("github_token", "")
    return shared, "global" if shared else ""


async def check_repo_access(repo, token):
    """Fail when the repository cannot be read, return what else the token is missing."""
    options, missing = {"repo": repo}, []
    await github(options, "", token=token)
    for path, name in (("/contents/", "Contents"), ("/actions/workflows", "Actions")):
        try:
            await github(options, path, {"per_page": 1}, missing={}, token=token)
        except RuntimeError as exc:
            if "oprávnění" not in str(exc):
                raise
            missing.append(name)
    return missing


def set_github_token(name, token):
    if token:
        setting_set("github_token:" + name, token, True)
    else:
        with db() as conn:
            conn.execute("DELETE FROM app_settings WHERE key=?", ("github_token:" + name,))


async def github(options, path, params=None, raw=False, missing=None, token=None):
    headers = {"Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "DockerStackMover/" + APP_VERSION}
    source = "new"
    if token is None:
        token, source = github_token(options["stack"], options["repo"])
    where = {"app": "uložený u této aplikace", "new": "zadaný u repozitáře"}.get(source, "uložený v Nastavení → Integrace")
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(GITHUB + "/repos/" + options["repo"] + path, params=params, headers=headers)
    except httpx.HTTPError:
        raise RuntimeError("GitHub neodpověděl, zkus to za chvíli")
    if r.status_code == 404 and missing is not None:
        return missing
    if r.status_code == 401:
        raise RuntimeError("GitHub odmítl token " + where + ". Možná vypršel")
    if r.status_code in (403, 429):
        raise RuntimeError("GitHub přístup odmítl: chybí oprávnění tokenu, nebo je vyčerpaný limit dotazů")
    if r.status_code == 404:
        raise RuntimeError("Na GitHubu nenalezeno: " + options["repo"] + path + (". Token " + where + " možná nemá k repozitáři přístup" if token else ". Soukromý repozitář potřebuje token"))
    if r.status_code != 200:
        raise RuntimeError("GitHub vrátil chybu " + str(r.status_code))
    return r.text if raw else r.json()


async def github_archive(repo, limit):
    """The default branch as tar.gz, in one request instead of one per file."""
    token = {k.lower(): v for k, v in get_repos().items()}.get(repo.lower(), "")
    headers = {"User-Agent": "DockerStackMover/" + APP_VERSION, **({"Authorization": "Bearer " + token} if token else {})}
    data = b""
    try:
        # httpx does not send the token on to the other host the archive is redirected to.
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c, c.stream("GET", GITHUB + "/repos/" + repo + "/tarball", headers=headers) as r:
            if r.status_code != 200:
                raise RuntimeError("GitHub vrátil chybu " + str(r.status_code) + (", zkontroluj token repozitáře" if r.status_code in (401, 403, 404) else ""))
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > limit:
                    raise RuntimeError("Repozitář je pro katalog příliš velký")
    except httpx.HTTPError:
        raise RuntimeError("GitHub neodpověděl, zkus to za chvíli")
    return data


async def _latest_in_catalog(options, current):
    from .catalog import find_app, next_version
    template = await find_app(options["catalog"], options["template"])
    target = next_version(template, current)
    return target and {"target": target, "label": target, "published_at": None, "notes": []}


def _version(text):
    return tuple(int(x) for x in text.split("."))


def _ref(version):
    return "v" + version if RELEASE.fullmatch(version) else version


def _line(text):
    return str(text or "").strip().split("\n")[0][:300]


async def _latest_commit(options, current):
    runs = await github(options, "/actions/workflows/" + options["workflow"] + "/runs",
                        {"branch": options["branch"], "event": "push", "status": "success", "per_page": 1})
    run = next(iter(runs.get("workflow_runs") or []), None)
    if not run or run["head_sha"] == current:
        return None
    sha, head = run["head_sha"], run.get("head_commit") or {}
    notes = [{"title": _line(head.get("message")), "body": "", "date": head.get("timestamp")}]
    if RELEASE.fullmatch(current) or COMMIT.fullmatch(current):
        diff = await github(options, "/compare/" + _ref(current) + "..." + sha, missing={})
        # The running commit can be newer than the last finished build.
        if diff.get("status") in ("behind", "identical"):
            return None
        notes = [{"title": _line(c["commit"]["message"]), "body": "", "date": (c["commit"].get("author") or {}).get("date")}
                 for c in reversed(diff.get("commits") or []) if not c["commit"]["message"].startswith("Merge ")][:30] or notes
    return {"target": sha, "label": sha[:7], "published_at": head.get("timestamp") or run.get("created_at"), "notes": notes}


async def _latest_release(options, current):
    releases = []
    for r in await github(options, "/releases", {"per_page": 30}):
        version = r["tag_name"].removeprefix("v")
        if not r["draft"] and not r["prerelease"] and RELEASE.fullmatch(version):
            releases.append((_version(version), version, r))
    releases.sort(key=lambda x: x[0], reverse=True)
    if not releases:
        return None
    running = _version(current) if RELEASE.fullmatch(current) else None
    if running and releases[0][0] <= running:
        return None
    newer = [x for x in releases if x[0] > running] if running else releases[:1]
    return {"target": releases[0][1], "label": releases[0][1], "published_at": releases[0][2]["published_at"],
            "notes": [{"title": _line(r["name"]) or v, "body": str(r["body"] or "").strip()[:4000], "date": r["published_at"]} for _, v, r in newer]}


async def repo_compose(options, version):
    return await github(options, "/contents/" + options["path"], {"ref": _ref(version)}, raw=True)


# --- version check -------------------------------------------------------------------

def current_version(stack, options):
    value = next((str(e.get("value") or "") for e in stack.get("Env") or [] if e["name"] == options["variable"]), "")
    return value or "latest"


def _without_host_ports(compose):
    """Ports bound to an address of the NODE are added by DSM, they are not a manual edit."""
    data = yaml.safe_load(compose) or {}
    for service in (data.get("services") or {}).values():
        if isinstance(service, dict) and isinstance(service.get("ports"), list):
            service["ports"] = [p for p in service["ports"] if not re.match(r"\d+(\.\d+){3}:\d+:\d+", str(p))]
            if not service["ports"]:
                del service["ports"]
    return data


async def check_update(stack, config, channel=None, force=False):
    """Return {"checked_at", "channel", "current", "available", "customised", "error"}."""
    options, name = config["options"], stack["Name"]
    channel = channel or options["channel"]
    current = current_version(stack, options)
    last = config["check"]
    if not force and last and last["channel"] == channel and last["current"] == current and not last["error"]:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last["checked_at"])).total_seconds()
        if 0 <= age < CHECK_TTL:
            return last
    result = {"checked_at": utcnow(), "channel": channel, "current": current, "available": None, "customised": False, "error": None}
    try:
        result["available"] = await {"dev": _latest_commit, "release": _latest_release, "catalog": _latest_in_catalog}[channel](options, current)
        if options["path"] and (RELEASE.fullmatch(current) or COMMIT.fullmatch(current)):
            original = await github(options, "/contents/" + options["path"], {"ref": _ref(current)}, raw=True, missing="")
            if original:
                result["customised"] = _without_host_ports(original) != _without_host_ports(await get_stack_file(stack["Id"]))
    except Exception as exc:
        result["error"] = str(getattr(exc, "detail", "") or exc) or type(exc).__name__
    if channel == options["channel"]:
        _set(name, "check_json", json.dumps(result))
    return result


async def check_all():
    stacks = await get_stacks()
    for config in get_configs():
        found = [s for s in stacks if s["Name"] == config["stack_name"] and int(s.get("Status") or 0) != 2]
        if len(found) == 1:
            await check_update(found[0], config, force=True)


async def watch_updates():
    await asyncio.sleep(60)
    while True:
        try:
            await check_all()
        except Exception:
            import traceback
            traceback.print_exc()
        await asyncio.sleep(CHECK_EVERY)


# --- deployment ------------------------------------------------------------------------

def merge_host_ports(new, current, node_ips):
    """Carry over ports bound to the NODE's own address; Traefik reaches the application through them."""
    data, old = yaml.safe_load(new) or {}, yaml.safe_load(current) or {}
    changed = False
    for name, service in (old.get("services") or {}).items():
        target = (data.get("services") or {}).get(name)
        if not isinstance(target, dict) or not isinstance(service, dict):
            continue
        for port in service.get("ports") or []:
            if isinstance(port, str) and port.split(":")[0] in node_ips and port not in [str(p) for p in target.get("ports") or []]:
                target["ports"] = list(target.get("ports") or []) + [port]; changed = True
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True) if changed else new


def running_update(name):
    row = next(iter(get_versions("stack_name=? AND kind='app'", (name,))), None)
    return row


async def start_app_update(stack, config, target, username):
    """Prepare and check everything first; the stack is touched only in the background job."""
    options, name, endpoint_id = config["options"], stack["Name"], stack["EndpointId"]
    if int(stack.get("Status") or 0) == 2:
        raise HTTPException(409, "Stack je zastavený, nejdřív ho spusť")
    claim = "update:" + name
    if claim in active_backups:
        raise HTTPException(409, "Aktualizace už probíhá")
    active_backups.add(claim)
    try:
        previous = (await get_stack_file(stack["Id"]), stack.get("Env") or [])
        env = [e for e in previous[1] if e["name"] != options["variable"]] + [{"name": options["variable"], "value": target}]
        compose = previous[0]
        if options["path"]:
            settings = get_endpoint_settings().get(int(endpoint_id), {})
            compose = merge_host_ports(await repo_compose(options, target), previous[0], {ip for ip in (settings.get("host_ip"), settings.get("lan_ip")) if ip})
        check = await check_stack(name, endpoint_id, compose, env, stack)
        if check["errors"]:
            raise HTTPException(409, "Novou verzi nejde nasadit: " + " · ".join(check["errors"]))
        remember_current(stack, previous, username)
        version_id = add_version(name, endpoint_id, check["compose"], env, username, "app", message="Připravuji aktualizaci")
    except HTTPException:
        active_backups.discard(claim)
        raise
    except Exception as exc:
        active_backups.discard(claim)
        raise HTTPException(502, str(exc) or type(exc).__name__)
    except BaseException:
        active_backups.discard(claim)
        raise
    start_job(version_id, claim, _run(version_id, stack, options, check["compose"], env, previous, target))
    return version_id


async def _run(version_id, stack, options, compose, env, previous, target):
    note = ""
    if options["snapshot"]:
        set_version(version_id, "deploying", "Ukládám snapshot dat, aplikace je krátce zastavená")
        run = await local_snapshot(stack["Name"])
        if run["status"] != "ok":
            set_version(version_id, "failed", "Aktualizace nezačala, snapshot se nepodařil: " + str(run["error"]))
            return
        if run["context"].get("safety"):
            note = " · Data z doby před aktualizací jsou v lokálním snapshotu " + run["id"]
    if stack["Id"] in active_backups or active_migration_ids(stack["Id"]):
        raise RuntimeError("Se stackem mezitím začala pracovat jiná operace")
    active_backups.add(stack["Id"])
    try:
        now = next((s for s in await get_stacks() if s["Id"] == stack["Id"]), None)
        if not now or content_hash(await get_stack_file(stack["Id"]), now.get("Env")) != content_hash(*previous):
            raise RuntimeError("Stack mezitím někdo změnil, aktualizace nezačala")
        label = target[:7] if COMMIT.fullmatch(target) else target
        set_version(version_id, "deploying", "Stahuji a nasazuji verzi " + label)
        ok = await run_update(version_id, stack, compose, env, previous, True, healthy_within=HEALTH_TIMEOUT)
        if ok:
            set_version(version_id, "ok", "Aktualizováno na verzi " + label)
            await prune_update_snapshots(stack["Name"])
        elif note:
            row = get_versions("id=?", (version_id,))[0]
            set_version(version_id, "failed", row["message"] + note)
    finally:
        active_backups.discard(stack["Id"])
