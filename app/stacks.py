"""Deploy and manage Compose stacks from DSM. Portainer stays the engine underneath."""
import yaml

from .core import *
from .recovery import project_containers

KEEP_VERSIONS = 20
VARIABLE = re.compile(r"\$(?:(\$)|\{([A-Za-z_]\w*)(?:(:?[-?+])([^}]*))?\}|([A-Za-z_]\w*))")
_tasks = set()

with db() as _conn:
    _conn.execute("""CREATE TABLE IF NOT EXISTS stack_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, stack_name TEXT NOT NULL,
        endpoint_id INTEGER NOT NULL, compose TEXT NOT NULL, env_json TEXT NOT NULL, created_at TEXT NOT NULL, username TEXT NOT NULL,
        kind TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '')""")


# --- environment variables ------------------------------------------------------

def parse_env(text):
    """KEY=value lines; a value in double quotes may hold escaped line breaks."""
    result, seen = [], set()
    for number, line in enumerate(str(text or "").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][\w.-]*", name):
            raise ValueError("Proměnné, řádek " + str(number) + ": očekávám NAZEV=hodnota")
        if name in seen:
            raise ValueError("Proměnná " + name + " je uvedená dvakrát")
        seen.add(name)
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] == '"':
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        elif len(value) > 1 and value[0] == value[-1] == "'":
            value = value[1:-1]
        result.append({"name": name, "value": value})
    return result


def format_env(env):
    lines = []
    for item in env or []:
        value = str(item.get("value") or "")
        plain = value == value.strip() and not re.search(r"[\r\n]", value) and value[:1] not in ("'", '"')
        lines.append(item["name"] + "=" + (value if plain else json.dumps(value, ensure_ascii=False)))
    return "\n".join(lines)


def content_hash(compose, env):
    return hashlib.sha256(json.dumps([compose, env or []], sort_keys=True).encode()).hexdigest()


def interpolate(text, env, missing=None, required=None):
    values = {e["name"]: str(e.get("value") or "") for e in env}

    def replace(match):
        escaped, name, operator, argument, bare = match.groups()
        if escaped:
            return "$"
        name = name or bare
        filled = name in values and (values[name] != "" or not (operator or "").startswith(":"))
        if operator and operator.endswith("+"):
            return argument if filled else ""
        if filled:
            return values[name]
        if operator and operator.endswith("-"):
            return argument
        if operator and required is not None:
            required.append(name)
        elif not operator and missing is not None and name not in missing:
            missing.append(name)
        return ""
    return VARIABLE.sub(replace, text)


# --- checks ---------------------------------------------------------------------

def published_ports(service):
    """Yield (host_ip, first, last, protocol); ports without a fixed host port are skipped."""
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            ip, published, protocol = port.get("host_ip") or "", str(port.get("published") or ""), port.get("protocol") or "tcp"
        else:
            text, _, protocol = str(port).partition("/")
            protocol = protocol or "tcp"
            host, separator, _container = text.rpartition(":")
            if not separator:
                continue
            ip, _, published = host.rpartition(":")
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", published)
        if match:
            yield ip.strip("[]"), int(match[1]), int(match[2] or match[1]), protocol


def _same_address(a, b):
    everywhere = ("", "0.0.0.0", "::")
    return a in everywhere or b in everywhere or a == b


async def check_stack(name, endpoint_id, compose, env, stack=None):
    """Return {"errors", "warnings", "compose"}; compose has the ports of DSM routes put back."""
    errors, warnings, missing, required = [], [], [], []

    def result():
        return {"errors": errors, "warnings": warnings, "compose": compose}

    try:
        raw = yaml.safe_load(compose)
        # Interpolate parsed values, as Compose does, so a value cannot change the structure.
        data = _walk(raw, lambda text: interpolate(text, env, missing, required))
    except yaml.YAMLError as exc:
        errors.append("Compose není platné YAML: " + " ".join(str(exc).split()))
        return result()
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict) or not services or not all(isinstance(s, dict) for s in services.values()):
        errors.append("Compose musí mít sekci services aspoň s jednou službou")
        return result()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name):
        errors.append("Název smí mít jen malá písmena, číslice, pomlčku a podtržítko")
    elif not stack and name.startswith("dsm-"):
        errors.append("Názvy začínající dsm- používá DSM")
    if data.get("include"):
        errors.append("include není podporované, vlož celé compose")
    if data.get("name") and data["name"] != name:
        warnings.append("Název projektu v compose (" + str(data["name"]) + ") se nepoužije, platí " + name)
    if required:
        errors.append("Chybí povinné proměnné: " + ", ".join(sorted(set(required))))
    if missing:
        warnings.append("Proměnné bez hodnoty: " + ", ".join(missing))

    if stack:
        compose = _restore_route_ports(name, endpoint_id, compose, services, errors)
    else:
        if any(s.get("Name") == name for s in await get_stacks()):
            errors.append("Stack " + name + " už existuje")
        elif await project_containers(endpoint_id, name):
            errors.append("Na NODE už jsou kontejnery projektu " + name)

    settings = get_endpoint_settings().get(int(endpoint_id), {})
    private = {"127.0.0.1", "::1", settings.get("host_ip"), settings.get("lan_ip")}
    others = [c for c in (await docker_get(endpoint_id, "/containers/json", params={"all": "1"})).json()
              if (c.get("Labels") or {}).get("com.docker.compose.project") != name]
    names = {n.lstrip("/") for c in others for n in c.get("Names") or []}
    taken = [(p.get("IP") or "", int(p["PublicPort"]), p.get("Type") or "tcp", (c.get("Names") or ["?"])[0].lstrip("/"))
             for c in others for p in c.get("Ports") or [] if p.get("PublicPort")]
    used = []
    for service_name, service in services.items():
        label = "Služba " + str(service_name) + ": "
        if not service.get("image"):
            errors.append(label + ("build tu nejde použít, sestav image předem a uveď ho v image" if service.get("build") else "chybí image"))
        if service.get("container_name") in names:
            errors.append(label + "kontejner " + str(service["container_name"]) + " už na NODE existuje")
        for item in [service["env_file"]] if isinstance(service.get("env_file"), (str, dict)) else service.get("env_file") or []:
            path = item.get("path") if isinstance(item, dict) else item
            if path != "stack.env" and not (isinstance(item, dict) and item.get("required") is False):
                errors.append(label + "soubor " + str(path) + " na NODE není; proměnné vlož níže a použij env_file: stack.env")
        for ip, first, last, protocol in published_ports(service):
            text = str(first) + ("-" + str(last) if last != first else "") + "/" + protocol
            for taken_ip, port, taken_protocol, owner in taken:
                if first <= port <= last and protocol == taken_protocol and _same_address(ip, taken_ip):
                    errors.append(label + "port " + str(port) + "/" + protocol + " už používá " + owner); break
            if any(first <= b and a <= last and protocol == p and _same_address(ip, i) for i, a, b, p in used):
                errors.append(label + "port " + text + " je v compose uvedený dvakrát")
            used.append((ip, first, last, protocol))
            if ip not in private:
                warnings.append(label + "port " + text + " bude otevřený na všech rozhraních NODE. Pro web použij doménu v DSM, ta port neotevírá.")
        if service.get("privileged"):
            warnings.append(label + "privilegovaný kontejner má plný přístup k celému NODE")
        for mount in service.get("volumes") or []:
            source = mount.get("source") if isinstance(mount, dict) and mount.get("type") == "bind" else str(mount).split(":")[0] if isinstance(mount, str) and ":" in mount else ""
            if source and str(source)[0] in "/.~":
                warnings.append(label + "složka " + str(source) + " je bind mount, nezálohuje se a brání migraci" +
                                ("; relativní cesta navíc na NODE neexistuje" if str(source)[0] == "." else ""))
    return result()


def _walk(value, change):
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_walk(v, change) for v in value]
    if isinstance(value, dict):
        return {k: _walk(v, change) for k, v in value.items()}
    return value


def _restore_route_ports(name, endpoint_id, compose, services, errors):
    from .routes.proxy import _inject_backend_publish
    host_ip = get_endpoint_settings().get(int(endpoint_id), {}).get("host_ip")
    for route in get_stack_proxy_routes(name):
        service, port, backend = route.get("service"), int(route.get("container_port") or 0), int(route.get("backend_port") or 0)
        if not (service and port and backend and host_ip):
            continue
        if service not in services:
            errors.append("Doména " + route["host"] + " vede na službu " + service + ", která v compose chybí. Nejdřív smaž směrování.")
        elif (host_ip, backend, backend, "tcp") not in list(published_ports(services[service])):
            compose = _inject_backend_publish(compose, service, host_ip, backend, port)
    return compose


# --- versions --------------------------------------------------------------------

def add_version(name, endpoint_id, compose, env, username, kind, status="deploying", message=""):
    with db() as conn:
        version_id = conn.execute("INSERT INTO stack_versions(stack_name,endpoint_id,compose,env_json,created_at,username,kind,status,message) VALUES(?,?,?,?,?,?,?,?,?)",
                                  (name, int(endpoint_id), compose, seal(json.dumps(env or [])), utcnow(), username, kind, status, message)).lastrowid
        conn.execute("DELETE FROM stack_versions WHERE stack_name=? AND id NOT IN (SELECT id FROM stack_versions WHERE stack_name=? ORDER BY id DESC LIMIT ?)",
                     (name, name, KEEP_VERSIONS))
    return version_id


def set_version(version_id, status, message=""):
    with db() as conn:
        conn.execute("UPDATE stack_versions SET status=?, message=? WHERE id=?", (status, message[:2000], version_id))


def get_versions(where, args):
    with db() as conn:
        rows = conn.execute("SELECT * FROM stack_versions WHERE " + where + " ORDER BY id DESC", args).fetchall()
    return [{**dict(r), "env": json.loads(unseal(r["env_json"]) or "[]")} for r in rows]


def remember_current(stack, previous, username):
    """Keep what runs now, even when it was last changed in Portainer or by adding a domain."""
    latest = next(iter(get_versions("stack_name=? AND status IN ('ok','warning')", (stack["Name"],))), None)
    if not latest or content_hash(latest["compose"], latest["env"]) != content_hash(*previous):
        add_version(stack["Name"], stack["EndpointId"], *previous, username, "current", "ok", "Stav před úpravou")


def mark_interrupted_deployments():
    with db() as conn:
        conn.execute("UPDATE stack_versions SET status='warning', message='DSM se během nasazení restartoval, zkontroluj stav stacku' WHERE status='deploying'")


# --- deployment -------------------------------------------------------------------

def _error(exc):
    return str(getattr(exc, "detail", "") or exc) or type(exc).__name__


async def container_problems(endpoint_id, name, timeout=90):
    """Wait until every container settles; return the ones that do not run."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        waiting, broken = [], []
        for c in await project_containers(endpoint_id, name):
            label, state, status = (c.get("Names") or ["?"])[0].lstrip("/"), c.get("State"), str(c.get("Status") or "")
            if state == "exited" and "(0)" in status:
                continue  # finished one-shot job
            if state == "running" and "unhealthy" not in status and "health: starting" not in status:
                continue
            (broken if state in ("exited", "dead") or "unhealthy" in status else waiting).append(label + " (" + (status or str(state)) + ")")
        if not waiting or asyncio.get_running_loop().time() > deadline:
            return broken + waiting
        await asyncio.sleep(3)


async def _finish(version_id, endpoint_id, name, final=True):
    # One more look after a moment catches containers that start and crash right away.
    await asyncio.sleep(5)
    problems = await container_problems(endpoint_id, name)
    if problems:
        set_version(version_id, "warning", "Nasazeno, ale neběží správně: " + ", ".join(problems) + ". Podívej se do logů.")
    elif final:
        set_version(version_id, "ok", "Nasazeno, kontejnery běží")
    return not problems


async def _volumes(endpoint_id, name):
    rows = (await docker_get(endpoint_id, "/volumes")).json().get("Volumes") or []
    return {v["Name"] for v in rows if (v.get("Labels") or {}).get("com.docker.compose.project") == name}


async def run_create(version_id, name, endpoint_id, compose, env, final=True):
    """With final=False a success stays "deploying", because the caller still has work to do."""
    from .recovery import clean_target
    before = await _volumes(endpoint_id, name)
    ctx = {"target_id": endpoint_id, "stack_name": name, "target_create_started": True, "target_stack_id": None}
    try:
        ctx["target_stack_id"] = (await create_target_stack(endpoint_id, name, compose, env))["Id"]
        await wait_stack_deployed(ctx["target_stack_id"])
    except Exception as exc:
        message = _error(exc)
        try:
            await clean_target({**ctx, "created_volumes": sorted(await _volumes(endpoint_id, name) - before)}, False)
        except Exception as cleanup:
            message += " · Úklid se nepodařil: " + _error(cleanup)
        set_version(version_id, "failed", message)
        return
    await _finish(version_id, endpoint_id, name, final)


async def run_update(version_id, stack, compose, env, previous, pull, healthy_within=0):
    """Return True when the new version runs. With healthy_within, containers that do not get
    healthy in that many seconds count as a failure and bring the previous version back."""
    stack_id, endpoint_id = stack["Id"], stack["EndpointId"]
    try:
        await update_stack(stack_id, endpoint_id, compose, env, prune=True, pull=pull)
        await wait_stack_deployed(stack_id)
        if healthy_within:
            await asyncio.sleep(5)
            problems = await container_problems(endpoint_id, stack["Name"], healthy_within)
            if problems:
                raise RuntimeError("Nová verze neběží správně: " + ", ".join(problems))
            return True
    except Exception as exc:
        message = _error(exc)
        try:
            # After a failure Portainer keeps the new variables and an error status; put both back.
            await update_stack(stack_id, endpoint_id, previous[0], previous[1], prune=True)
            await wait_stack_deployed(stack_id)
            message += " · Vrátil jsem předchozí verzi."
            if healthy_within and (problems := await container_problems(endpoint_id, stack["Name"])):
                message += " Ani ta ale neběží správně: " + ", ".join(problems) + "."
        except Exception as restore:
            message += " · Předchozí verzi se nepodařilo vrátit: " + _error(restore)
        set_version(version_id, "failed", message)
        return False
    return await _finish(version_id, endpoint_id, stack["Name"])


def start_job(version_id, claim, work):
    """Run in the background and hold the claim shared with backups and migrations."""
    async def job():
        try:
            await work
        except Exception as exc:
            set_version(version_id, "failed", _error(exc))
        finally:
            active_backups.discard(claim)
    task = asyncio.create_task(job())
    _tasks.add(task); task.add_done_callback(_tasks.discard)
