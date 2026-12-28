"""Backup and restore runs: one queue, persisted undo context, daily/weekly schedule."""
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .core import *
from .crypto import key_path
from .backup_tool import (run_tool, run_restic, get_destination, read_manifest, last_message, BACKUP, RESTORE, FORGET_FAILED)
from .recovery import (ensure_stack_running, delete_volume_retry, remove_copy_helpers, clean_target, project_containers, wait_for_docker)

DSM_TARGET = "@dsm"
REPLACE = "set -eo pipefail\nfind /target -mindepth 1 -maxdepth 1 -exec rm -rf {} +\ncd /source && tar -cf - . | tar -C /target -xf -\n"
MEASURE = "du -sm /v | cut -f1\ndf -Pm $(ls -d /v/* | head -1) | tail -1 | awk '{print $4}'\n"
_wake = None
_tasks = set()


def init_backup_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS backup_destinations (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL,
            endpoint_id INTEGER NOT NULL, config_json TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS backup_policies (stack_name TEXT PRIMARY KEY, options_json TEXT NOT NULL,
            next_run_at TEXT, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS backup_runs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, stack_name TEXT NOT NULL,
            status TEXT NOT NULL, params_json TEXT NOT NULL, steps_json TEXT NOT NULL, context_json TEXT, error TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")


init_backup_db()


# --- runs ---------------------------------------------------------------------

def save_run(run):
    run["updated_at"] = utcnow()
    with db() as conn:
        conn.execute("""INSERT INTO backup_runs VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,
            steps_json=excluded.steps_json, context_json=excluded.context_json, error=excluded.error, updated_at=excluded.updated_at""",
            (run["id"], run["kind"], run["stack_name"], run["status"], json.dumps(run["params"]), json.dumps(run["steps"]),
             json.dumps(run["context"]), run["error"], run["created_at"], run["updated_at"]))


def get_runs(where="1=1", args=(), limit=50):
    with db() as conn:
        rows = conn.execute("SELECT * FROM backup_runs WHERE " + where + " ORDER BY created_at DESC LIMIT ?", (*args, limit)).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "stack_name": r["stack_name"], "status": r["status"], "params": json.loads(r["params_json"]),
             "steps": json.loads(r["steps_json"]), "context": json.loads(r["context_json"] or "{}"), "error": r["error"],
             "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in rows]


def enqueue(kind, stack_name, params):
    if get_runs("stack_name=? AND status IN ('queued','running')", (stack_name,)):
        raise HTTPException(409, "Pro " + stack_name + " už záloha nebo obnova probíhá")
    run = {"id": uuid.uuid4().hex[:12], "kind": kind, "stack_name": stack_name, "status": "queued", "params": params,
           "steps": [], "context": {}, "error": None, "created_at": utcnow()}
    save_run(run)
    with db() as conn:
        conn.execute("DELETE FROM backup_runs WHERE status NOT IN ('queued','running') AND id NOT IN (SELECT id FROM backup_runs ORDER BY created_at DESC LIMIT 300)")
    if _wake:
        _wake.set()
    return run


def step(run, name, state, message=""):
    found = next((s for s in run["steps"] if s["name"] == name), None)
    if not found:
        found = {"name": name}; run["steps"].append(found)
    found.update(state=state, message=message)
    save_run(run)


def error_text(exc):
    return str(getattr(exc, "detail", "") or exc) or type(exc).__name__


def _tracker(run):
    def track(endpoint_id, name):
        run["context"]["helper"] = [endpoint_id, name]; save_run(run)
    return track


def _progress(run, name):
    def on_log(log):
        s = last_message(log, "status")
        if s:
            done = int(s.get("bytes_done") or s.get("bytes_restored") or 0) >> 20
            step(run, name, "running", "%d %% · %d / %d MB" % (round(100 * float(s.get("percent_done") or 0)), done, int(s.get("total_bytes") or 0) >> 20))
    return on_log


async def _measure(run, endpoint_id, volumes):
    """Return (used MB of volumes, free MB on their disk)."""
    code, log, _ = await run_tool(endpoint_id, MEASURE, mounts=[(v, "/v/" + str(i), True) for i, v in enumerate(volumes)], track=_tracker(run), timeout=1800)
    numbers = re.findall(r"^\d+$", log, re.M)
    if code or len(numbers) < 2:
        raise RuntimeError("Nelze změřit velikost volumes: " + log[-300:])
    return int(numbers[-2]), int(numbers[-1])


def _need_space(needed, free):
    if needed * 1.1 + 100 > free:
        raise RuntimeError("Na disku NODE je málo místa: potřeba asi %d MB, volných %d MB" % (needed * 1.1 + 100, free))


async def _find_stack(name):
    found = [s for s in await get_stacks() if s.get("Name") == name]
    active = [s for s in found if int(s.get("Status") or 0) != 2]
    found = active or found
    if len(found) != 1:
        raise RuntimeError("Stack " + name + (" neexistuje" if not found else " existuje na více NODE"))
    return found[0]


async def _claim(run, stack):
    if active_migration_ids(stack["Id"]):
        raise RuntimeError("Právě probíhá migrace tohoto stacku")
    if stack["Id"] in active_backups:
        raise RuntimeError("Se stackem právě pracuje jiná záloha nebo nasazení")
    active_backups.add(stack["Id"]); run["claimed"] = stack["Id"]
    containers = await project_containers(stack["EndpointId"], stack["Name"])
    run["context"].update(stack_id=stack["Id"], stack_name=stack["Name"], source_id=stack["EndpointId"], target_id=stack["EndpointId"],
                          source_running=[c["Id"] for c in containers if c.get("State") == "running"],
                          source_volumes=[], snapshot_volumes=[], temp_volumes=[], stopped=False)
    save_run(run)


async def _stop(run, stack):
    # Status 4 only says that the last deployment failed; the previous containers may still run.
    if int(stack.get("Status") or 0) == 3:
        raise RuntimeError("Portainer stack právě nasazuje")
    if int(stack.get("Status") or 0) in (1, 4):
        run["context"]["stopped"] = True; save_run(run)
        await stop_stack(stack["Id"], stack["EndpointId"])
        await asyncio.sleep(2)


async def _start(run):
    if run["context"].get("stopped"):
        await ensure_stack_running(run["context"])
        run["context"]["stopped"] = False; save_run(run)


async def _copy_to(run, endpoint_id, source, target, bucket):
    ctx = run["context"]
    ctx["source_volumes"].append(source); ctx["snapshot_volumes"].append(target)
    if bucket:
        ctx[bucket].append(target)
    save_run(run)
    await create_volume(endpoint_id, target)
    await copy_volume(endpoint_id, endpoint_id, source, target)


# --- backup -------------------------------------------------------------------

def _dsm_database():
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "mover.db")
        source, target = sqlite3.connect(DB_PATH), sqlite3.connect(path)
        try:
            source.backup(target)
        finally:
            source.close(); target.close()
        with open(path, "rb") as f:
            return f.read()


async def _prepare_stack(run):
    """Return (endpoint_id, extra files, mounts) for a stack backup."""
    stack = await _find_stack(run["stack_name"])
    await _claim(run, stack)
    detail = await build_detail(stack["Id"])
    endpoint_id = stack["EndpointId"]
    settings = get_endpoint_settings().get(int(endpoint_id), {})
    names = [v["name"] for v in detail["volumes"]]
    used = 0
    if names:
        used, free = await _measure(run, endpoint_id, names)
    manifest = {"version": 1, "stack": stack["Name"], "created_at": utcnow(), "endpoint": detail["stack"]["endpoint"],
                "host_ips": [ip for ip in (settings.get("host_ip"), settings.get("lan_ip")) if ip],
                "compose": await get_stack_file(stack["Id"]), "env": stack.get("Env") or [], "volumes": names, "size_mb": used,
                "domains": detail["domains"]}
    binds = sorted({m["source"] for c in detail["containers"] for m in c["mounts"] if m["type"] == "bind" and m.get("source")})
    mounts = {name: name for name in names}
    if names and run["params"]["mode"] == "snapshot":
        _need_space(used, free)
        step(run, "Lokální kopie", "running", "Stack je krátce zastavený · " + str(used) + " MB")
        await _stop(run, stack)
        for name in names:
            mounts[name] = "dsm-tmp-" + run["id"] + "-" + name
            await _copy_to(run, endpoint_id, name, mounts[name], "temp_volumes")
        await _start(run)
        step(run, "Lokální kopie", "ok", str(used) + " MB · stack znovu běží" if int(stack.get("Status") or 0) != 2 else str(used) + " MB")
    if binds:
        step(run, "Bind mounty", "warning", "Nejsou součástí zálohy: " + ", ".join(binds))
    return endpoint_id, manifest, [(mounts[name], "/backup/volumes/" + name, True) for name in names]


async def _backup(run):
    files, mounts, endpoint_id = {}, [], None
    if run["stack_name"] == DSM_TARGET:
        active_backups.add(0); run["claimed"] = 0
        manifest = {"version": 1, "stack": DSM_TARGET, "created_at": utcnow(), "app_version": APP_VERSION}
        files["backup/dsm/mover.db"] = _dsm_database()
        if os.path.exists(key_path()):  # without the key the stored tokens could not be read after a restore
            files["backup/dsm/secret.key"] = Path(key_path()).read_bytes()
    else:
        endpoint_id, manifest, mounts = await _prepare_stack(run)
    files["backup/meta/manifest.json"] = json.dumps(manifest, ensure_ascii=False)
    keep = run["params"]["keep"]
    env = {"TAG": "dsm" if run["stack_name"] == DSM_TARGET else "stack:" + run["stack_name"],
           "KEEP": " ".join("--keep-%s %d" % (k, keep[k]) for k in ("daily", "weekly", "monthly") if keep.get(k))}
    errors = []
    for destination_id in run["params"]["destinations"]:
        name = "Cíl"
        try:
            destination = get_destination(destination_id)
            name = "Cíl: " + destination["name"]
            step(run, name, "running", "Připravuji nahrávání")
            code, log, _ = await run_restic(destination, BACKUP, endpoint_id, files, env, mounts=mounts,
                                            on_log=_progress(run, name), track=_tracker(run))
            summary = last_message(log, "summary") or {}
            message = "Hotovo · nově nahráno %d MB z %d MB" % (int(summary.get("data_added_packed") or summary.get("data_added") or 0) >> 20,
                                                              int(summary.get("total_bytes_processed") or 0) >> 20)
            if code == FORGET_FAILED:
                step(run, name, "warning", message + " · mazání starých záloh selhalo: " + log[-300:])
            else:
                step(run, name, "ok", message)
        except Exception as exc:
            errors.append(name + ": " + error_text(exc)); step(run, name, "error", error_text(exc))
    if errors:
        raise RuntimeError(" · ".join(errors))


# --- restore ------------------------------------------------------------------

def rewrite_host_ips(compose, old_ips, new_ip):
    """Point published ports bound to the original NODE at the new one."""
    data = yaml.safe_load(compose) or {}
    changed = 0
    for service in (data.get("services") or {}).values():
        ports = (service or {}).get("ports") or []
        for i, port in enumerate(ports):
            if isinstance(port, str):
                old = next((ip for ip in old_ips if port.startswith(ip + ":")), None)
                if old:
                    ports[i] = new_ip + port[len(old):]; changed += 1
            elif isinstance(port, dict) and port.get("host_ip") in old_ips:
                port["host_ip"] = new_ip; changed += 1
    return (yaml.safe_dump(data, sort_keys=False, allow_unicode=True) if changed else compose), changed


async def _download(run, endpoint_id, targets):
    """Restore the snapshot into {original name: volume}."""
    destination = get_destination(run["params"]["destination"])
    step(run, "Stažení zálohy", "running", destination["name"])
    await run_restic(destination, RESTORE, endpoint_id, env={"SNAPSHOT": run["params"]["snapshot"]},
                     mounts=[(volume, "/restore/" + name, False) for name, volume in targets.items()],
                     on_log=_progress(run, "Stažení zálohy"), track=_tracker(run))
    step(run, "Stažení zálohy", "ok", str(len(targets)) + " volumes")


async def _replace(run, endpoint_id, source, target):
    code, log, _ = await run_tool(endpoint_id, REPLACE, mounts=[(source, "/source", True), (target, "/target", False)], track=_tracker(run))
    if code:
        raise RuntimeError("Zápis do volume " + target + " selhal: " + log[-400:])


async def _restore_in_place(run):
    """Only data is replaced. The current state is kept as a local snapshot and put back on any failure."""
    params = run["params"]
    stack = await _find_stack(run["stack_name"]); endpoint_id = stack["EndpointId"]
    await _claim(run, stack)
    ctx = run["context"]
    detail = await build_detail(stack["Id"]); current = [v["name"] for v in detail["volumes"]]
    if params.get("local"):
        manifest = json.loads(setting_get("backup:" + params["local"], "null"))
        if not manifest or int(manifest["stack"]["endpoint_id"]) != int(endpoint_id):
            raise RuntimeError("Lokální snapshot neexistuje nebo leží na jiném NODE")
        sources = {v["source"]: v["backup"] for v in manifest["volumes"]}; size = 0
    else:
        manifest = await read_manifest(get_destination(params["destination"]), params["snapshot"], endpoint_id, _tracker(run))
        if manifest["stack"] != stack["Name"]:
            raise RuntimeError("Záloha patří stacku " + str(manifest["stack"]))
        sources = {name: "dsm-tmp-" + run["id"] + "-" + name for name in manifest["volumes"]}; size = int(manifest.get("size_mb") or 0)
    missing = [name for name in sources if name not in current]
    if not sources or missing:
        raise RuntimeError("Volumes ze zálohy stack nepoužívá: " + ", ".join(missing) if missing else "Záloha neobsahuje žádné volumes")
    used, free = await _measure(run, endpoint_id, list(sources))
    _need_space(size + used, free)
    if not params.get("local"):
        for volume in sources.values():
            ctx["temp_volumes"].append(volume); save_run(run)
            await create_volume(endpoint_id, volume)
        await _download(run, endpoint_id, sources)
    step(run, "Pojistný snapshot", "running", "Stack je zastavený, ukládám současný stav")
    await _stop(run, stack)
    ctx["safety"] = {}
    for name in sources:
        safety = "dsm-backup-" + run["id"] + "-" + name
        ctx["safety"][name] = safety
        await _copy_to(run, endpoint_id, name, safety, None)
    setting_set("backup:" + run["id"], json.dumps({"id": run["id"], "created_at": utcnow(), "stack": detail["stack"], "type": "pre-restore-volume-snapshot",
                "volumes": [{"source": k, "backup": v} for k, v in ctx["safety"].items()], "domains": detail["domains"], "stack_file": await get_stack_file(stack["Id"])}))
    ctx["safety_done"] = True
    step(run, "Pojistný snapshot", "ok", "Původní data zůstala v Lokálních snapshotech · " + run["id"])
    ctx["replacing"] = True; step(run, "Obnova dat", "running", "Zapisuji data do volumes")
    for name, volume in sources.items():
        await _replace(run, endpoint_id, volume, name)
    ctx["replacing"] = False; step(run, "Obnova dat", "ok", str(len(sources)) + " volumes")
    await _start(run)
    await asyncio.sleep(5)
    containers = await project_containers(endpoint_id, stack["Name"])
    step(run, "Spuštění", "ok", "Běží %d z %d kontejnerů" % (sum(c.get("State") == "running" for c in containers), len(containers)))


async def _snapshot(run):
    """Local copy of the volumes; the worker machinery starts the stack again whatever happens."""
    stack = await _find_stack(run["stack_name"]); endpoint_id = stack["EndpointId"]
    await _claim(run, stack)
    ctx = run["context"]; detail = await build_detail(stack["Id"]); names = [v["name"] for v in detail["volumes"]]
    if not names:
        return
    used, free = await _measure(run, endpoint_id, names)
    _need_space(used, free)
    step(run, "Lokální snapshot", "running", "Stack je krátce zastavený · " + str(used) + " MB")
    await _stop(run, stack)
    ctx["safety"] = {}
    for name in names:
        ctx["safety"][name] = "dsm-backup-" + run["id"] + "-" + name
        await _copy_to(run, endpoint_id, name, ctx["safety"][name], None)
    setting_set("backup:" + run["id"], json.dumps({"id": run["id"], "created_at": utcnow(), "stack": detail["stack"], "type": run["params"]["type"],
                "volumes": [{"source": k, "backup": v} for k, v in ctx["safety"].items()], "domains": detail["domains"], "stack_file": await get_stack_file(stack["Id"])}))
    ctx["safety_done"] = True
    await _start(run)
    step(run, "Lokální snapshot", "ok", str(used) + " MB · " + run["id"])


async def local_snapshot(stack_name, kind="pre-update-volume-snapshot"):
    """Run outside the queue, so that an update does not wait for a long upload."""
    run = {"id": uuid.uuid4().hex[:12], "kind": "snapshot", "stack_name": stack_name, "status": "running", "params": {"type": kind},
           "steps": [], "context": {}, "error": None, "created_at": utcnow()}
    await execute(run)
    return run


async def prune_update_snapshots(stack_name, keep=2):
    with db() as conn:
        rows = [json.loads(r["value"]) for r in conn.execute("SELECT value FROM app_settings WHERE key LIKE 'backup:%'").fetchall()]
    rows = sorted((m for m in rows if m.get("type") == "pre-update-volume-snapshot" and m["stack"]["name"] == stack_name), key=lambda m: m["created_at"], reverse=True)
    for manifest in rows[keep:]:
        try:
            for volume in manifest["volumes"]:
                await delete_volume_retry(int(manifest["stack"]["endpoint_id"]), volume["backup"])
            with db() as conn:
                conn.execute("DELETE FROM app_settings WHERE key=?", ("backup:" + manifest["id"],))
        except Exception:
            pass  # e.g. the snapshot lies on a NODE that is offline; the next update tries again


async def _restore_new(run):
    """Recreate the whole stack, for example after its NODE was lost."""
    params = run["params"]; target_id = int(params["target_id"])
    manifest = await read_manifest(get_destination(params["destination"]), params["snapshot"], target_id, _tracker(run))
    name = manifest["stack"]
    if name != run["stack_name"]:
        raise RuntimeError("Záloha patří stacku " + str(name))
    if any(s.get("Name") == name and int(s["EndpointId"]) == target_id for s in await get_stacks()) or await project_containers(target_id, name):
        raise RuntimeError("Stack " + name + " už na cíli existuje")
    for volume in manifest["volumes"]:
        if (await docker_request(target_id, "GET", "/volumes/" + volume)).status_code != 404:
            raise RuntimeError("Na cíli už existuje volume " + volume)
    active_backups.add(0); run["claimed"] = 0
    ctx = run["context"]
    ctx.update(stack_name=name, source_id=target_id, target_id=target_id, created_volumes=[], target_create_started=False, new=True, source_volumes=list(manifest["volumes"]))
    save_run(run)
    for volume in manifest["volumes"]:
        ctx["created_volumes"].append(volume); save_run(run)
        await create_volume(target_id, volume)
    if manifest["volumes"]:
        _, free = await _measure(run, target_id, manifest["volumes"])
        _need_space(int(manifest.get("size_mb") or 0), free)
        await _download(run, target_id, {v: v for v in manifest["volumes"]})
    settings = get_endpoint_settings().get(target_id, {})
    new_ip = settings.get("host_ip") or settings.get("lan_ip") or ""
    compose, changed = rewrite_host_ips(manifest["compose"], manifest.get("host_ips") or [], new_ip) if new_ip else (manifest["compose"], 0)
    ctx["target_create_started"] = True
    step(run, "Vytvoření stacku", "running", "Portainer vytváří stack")
    created = await create_target_stack(target_id, name, compose, manifest.get("env"))
    ctx["target_stack_id"] = created.get("Id"); save_run(run)
    await wait_stack_deployed(created["Id"])
    step(run, "Vytvoření stacku", "ok", "Hotovo" + (" · upraveno %d portů na IP nového NODE" % changed if changed else "") +
         (" · DNS a proxy se nezměnily, zkontroluj směrování domén" if manifest.get("domains") else ""))


# --- undo, worker, schedule -----------------------------------------------------

async def _cleanup(run, failed):
    """Leave no helper, temporary volume or stopped stack behind."""
    ctx, errors = run["context"], []

    async def attempt(label, action):
        try:
            await action
        except Exception as exc:
            errors.append(label + ": " + error_text(exc))

    if failed and ctx.get("helper"):
        await attempt("pomocný kontejner", remove_container(*ctx["helper"]))
    if failed and ctx.get("source_id"):
        await attempt("pomocné kontejnery", remove_copy_helpers(ctx))
    if failed and ctx.get("new"):
        await attempt("vyčištění cíle", clean_target(ctx, False))
    if ctx.get("replacing"):
        for name, safety in ctx["safety"].items():
            await attempt("vrácení původních dat " + name, _replace(run, ctx["source_id"], safety, name))
        if errors:
            # Never start an application on half-written data.
            return errors + ["stack zůstal zastavený, původní data jsou v lokálním snapshotu " + run["id"]]
        ctx["replacing"] = False; save_run(run)
    if ctx.get("stopped"):
        await attempt("spuštění stacku", _start(run))
    temporary = list(ctx.get("temp_volumes") or [])
    if failed and not ctx.get("safety_done"):
        temporary += (ctx.get("safety") or {}).values()
    for volume in temporary:
        await attempt("dočasný volume " + volume, delete_volume_retry(ctx["source_id"], volume))
    return errors


async def execute(run):
    run["status"] = "running"; save_run(run)
    error = None
    try:
        if run["kind"] == "backup":
            await _backup(run)
        elif run["kind"] == "snapshot":
            await _snapshot(run)
        elif run["params"].get("target_id"):
            await _restore_new(run)
        else:
            await _restore_in_place(run)
    except Exception as exc:
        error = error_text(exc)
    await finish(run, error)


async def finish(run, error):
    for s in run["steps"]:
        if s["state"] == "running":
            s.update(state="error", message=error or "Přerušeno")
    try:
        errors = await _cleanup(run, bool(error))
    except Exception as exc:
        errors = [error_text(exc)]
    if errors:
        step(run, "Úklid", "error", " · ".join(errors))
    run["status"] = "failed" if error or errors else "ok"
    run["error"] = " · ".join([error] * bool(error) + errors) or None
    save_run(run)
    active_backups.discard(run.pop("claimed", None))


async def _recover(run):
    ctx = run["context"]
    if ctx.get("stack_id"):
        active_backups.add(ctx["stack_id"]); run["claimed"] = ctx["stack_id"]
    nodes = {n for n in (ctx.get("source_id"), (ctx.get("helper") or [None])[0]) if n}
    if nodes:
        await wait_for_docker(nodes)
    await finish(run, "DSM se během operace restartoval")


def next_run(options, after=None):
    if options.get("schedule") not in ("daily", "weekly"):
        return None
    zone = ZoneInfo(setting_get("backup_timezone", "Europe/Prague"))
    after = (after or datetime.now(timezone.utc)).astimezone(zone)
    hour, minute = map(int, options["time"].split(":"))
    for days in range(9):
        day = (after + timedelta(days=days)).date()
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
        if candidate > after and (options["schedule"] == "daily" or day.weekday() == int(options["weekday"])):
            return candidate.astimezone(timezone.utc).isoformat()


def get_policies():
    with db() as conn:
        rows = conn.execute("SELECT * FROM backup_policies ORDER BY stack_name").fetchall()
    return [{"stack_name": r["stack_name"], "next_run_at": r["next_run_at"], **json.loads(r["options_json"])} for r in rows]


def save_policy(stack_name, options):
    with db() as conn:
        conn.execute("""INSERT INTO backup_policies VALUES(?,?,?,?) ON CONFLICT(stack_name) DO UPDATE SET
            options_json=excluded.options_json, next_run_at=excluded.next_run_at, updated_at=excluded.updated_at""",
            (stack_name, json.dumps(options), next_run(options), utcnow()))


def start_backup(policy):
    return enqueue("backup", policy["stack_name"], {k: policy[k] for k in ("destinations", "mode", "keep")})


def enqueue_due():
    """A run missed while DSM was down is started once, as soon as DSM is back."""
    for policy in get_policies():
        if policy["next_run_at"] and policy["next_run_at"] <= utcnow():
            with db() as conn:
                conn.execute("UPDATE backup_policies SET next_run_at=? WHERE stack_name=?", (next_run(policy), policy["stack_name"]))
            try:
                start_backup(policy)
            except HTTPException:
                pass


async def _worker():
    for run in get_runs("status='running'"):
        await _recover(run)
    while True:
        try:
            enqueue_due()
            waiting = get_runs("status='queued'")
            if waiting:
                await execute(waiting[-1])
                continue
        except Exception:
            import traceback
            traceback.print_exc()
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), 30)
        except asyncio.TimeoutError:
            pass


def start_worker():
    global _wake
    _wake = asyncio.Event()
    task = asyncio.create_task(_worker())
    _tasks.add(task)
    return task
