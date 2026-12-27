"""Undo an unfinished migration.

Everything needed to undo a migration lives in job["context"], which is persisted
before each change. The same code therefore handles a failed step and a DSM
restart in the middle of a migration.
"""
from .core import *
from .dns_cutover import apply_dns_change

COPY_HELPER_PREFIXES = ("dsm-size-", "dsm-local-copy-", "dsm-send-", "dsm-recv-")
_TASKS = set()


async def project_containers(endpoint_id, project):
    rows = (await docker_get(endpoint_id, "/containers/json", params={"all": "1"})).json()
    return [c for c in rows if (c.get("Labels") or {}).get("com.docker.compose.project") == project]


async def remove_copy_helpers(ctx):
    volumes = set(ctx.get("source_volumes") or []) | set(ctx.get("snapshot_volumes") or [])
    for endpoint_id in (ctx["source_id"], ctx["target_id"]):
        for c in (await docker_get(endpoint_id, "/containers/json", params={"all": "1"})).json():
            name = (c.get("Names") or [""])[0].lstrip("/")
            if name.startswith(COPY_HELPER_PREFIXES) and any(m.get("Name") in volumes for m in c.get("Mounts") or []):
                await remove_container(endpoint_id, c["Id"])


async def ensure_stack_running(ctx):
    stack = next((s for s in await get_stacks() if int(s["Id"]) == int(ctx["stack_id"])), None)
    if not stack:
        raise RuntimeError("zdrojový stack v Portaineru neexistuje")
    if int(stack.get("Status") or 0) == 2:
        await start_stack(ctx["stack_id"], ctx["source_id"])
        return
    # An interrupted stop leaves the stack "active" with some containers already down.
    for container in await project_containers(ctx["source_id"], ctx["stack_name"]):
        if container["Id"] in (ctx.get("source_running") or []) and container.get("State") != "running":
            r = await docker_request(ctx["source_id"], "POST", "/containers/" + container["Id"] + "/start")
            if r.status_code not in (204, 304):
                raise RuntimeError("kontejner " + container["Id"][:12] + " nelze spustit: " + r.text)


async def _restore_source_proxy(ctx):
    from .routes.proxy import sync_stack_proxy
    detail = {"stack": {"name": ctx["stack_name"]}, "domains": ctx["domains"]}
    for attempt in range(6):
        try:
            result = await sync_stack_proxy(detail, ctx["source_id"])
            break
        except Exception:
            # The application may still be opening its port.
            if attempt == 5:
                raise
            await asyncio.sleep(5)
    if not result.get("configured") and result.get("reason") != "waiting for public DNS":
        raise RuntimeError("Traefik konfigurace nevznikla")


def _same_site(ctx):
    settings = get_endpoint_settings()
    source = (settings.get(int(ctx["source_id"]), {}).get("site") or "").strip().upper()
    target = (settings.get(int(ctx["target_id"]), {}).get("site") or "").strip().upper()
    return not target or source == target


async def delete_volume_retry(endpoint_id, name):
    from .routes.capacity import delete_volume
    for attempt in range(4):
        try:
            return await delete_volume(endpoint_id, name)
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(3)


async def clean_target(ctx, keep_volumes):
    """Remove only what this migration created; collisions were ruled out before it started."""
    from .routes.capacity import delete_stack
    target_id, name = ctx["target_id"], ctx["stack_name"]
    if ctx.get("target_create_started"):
        # After a timed-out create request Portainer may register the stack a little later.
        attempts = 1 if ctx.get("target_stack_id") else 7
        for attempt in range(attempts):
            found = [s for s in await get_stacks() if int(s.get("EndpointId") or 0) == int(target_id) and s.get("Name") == name]
            if found or attempt == attempts - 1:
                break
            await asyncio.sleep(5)
        for stack in found:
            try:
                # Deleting during a background deployment would let Portainer recreate the containers.
                await wait_stack_deployed(stack["Id"])
            except Exception:
                pass
            await delete_stack(stack["Id"], target_id)
        for container in await project_containers(target_id, name):
            await remove_container(target_id, container["Id"])
    if not keep_volumes:
        for volume in ctx.get("created_volumes") or []:
            await delete_volume_retry(target_id, volume)


async def rollback_migration_changes(job):
    ctx = job.get("context") or {}
    if not ctx.get("source_stopped"):
        return
    errors = []

    async def attempt(label, action):
        try:
            await action
            return True
        except Exception as exc:
            errors.append(label + ": " + (str(getattr(exc, "detail", "") or exc) or type(exc).__name__))
            return False

    job_step(job, "Rollback zdroje", "running", "Migrace selhala, vracím zdroj do provozu")
    await attempt("pomocné kontejnery", remove_copy_helpers(ctx))
    if not await attempt("start zdroje", ensure_stack_running(ctx)):
        job_step(job, "Rollback zdroje", "error", "Rollback selhal: " + " · ".join(errors))
        job_step(job, "Vyčištění cíle", "skipped", "Zdroj neběží, cílový stack a data proto zůstávají zachované")
        return
    await asyncio.sleep(5)
    if ctx.get("domains"):
        await attempt("PROXY zdroje", _restore_source_proxy(ctx))
    dns_ok = True
    for change in reversed(ctx.get("dns_changes") or []):
        dns_ok = await attempt("DNS " + change["host"], apply_dns_change(change, "old_content")) and dns_ok
    if dns_ok and ctx.get("target_proxy_started") and not _same_site(ctx):
        from .routes.proxy import remove_stack_proxy
        site = (get_endpoint_settings().get(int(ctx["target_id"]), {}).get("site") or "").strip().upper()
        await attempt("PROXY cíle", remove_stack_proxy(ctx["stack_name"], site))
    if not ctx.get("snapshot_done"):
        for volume in ctx.get("snapshot_volumes") or []:
            await attempt("neúplný snapshot " + volume, delete_volume_retry(ctx["source_id"], volume))
    if errors:
        job_step(job, "Rollback zdroje", "error", "Zdroj běží, ale rollback není úplný: " + " · ".join(errors))
    else:
        job_step(job, "Rollback zdroje", "ok", "Zdrojový stack byl znovu spuštěn" + (" a DNS vráceno" if ctx.get("dns_changes") else ""))

    if not ctx.get("created_volumes") and not ctx.get("target_create_started"):
        return
    if not dns_ok:
        job_step(job, "Vyčištění cíle", "skipped", "DNS se nepodařilo vrátit, cílový stack proto zůstává v provozu")
        return
    job_step(job, "Vyčištění cíle", "running", "Odstraňuji nedokončený cílový stack")
    # Once DNS was switched, visitors may have written data on the target.
    keep = bool(ctx.get("dns_changes")) and bool(ctx.get("created_volumes"))
    errors.clear()
    if await attempt("cíl", clean_target(ctx, keep)):
        job_step(job, "Vyčištění cíle", "ok", "Cílový stack odstraněn. Volumes zůstaly na cíli, protože už mohly přijmout nová data; před dalším pokusem je zkontroluj a smaž: " + ", ".join(ctx["created_volumes"]) if keep else "Cílový stack a volumes odstraněny, migraci lze zopakovat")
    else:
        job_step(job, "Vyčištění cíle", "error", "Nedokončeno, zkontroluj cíl ručně: " + " · ".join(errors))


async def fail_migration(job, message):
    """Mark the job failed, undo its changes and always release the stack lock."""
    try:
        job["status"] = "rollback"; job["error"] = message
        for step in job["steps"]:
            if step["state"] == "running":
                step["state"] = "error"; step["message"] = message
        persist_job(job)
        await rollback_migration_changes(job)
    except Exception as exc:
        job_step(job, "Rollback zdroje", "error", "Rollback selhal: " + str(exc))
    job["status"] = "failed"; persist_job(job); release_stack_lock(job["stack_id"], job["id"])


async def wait_for_docker(endpoint_ids, timeout=600):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            for endpoint_id in endpoint_ids:
                await docker_get(endpoint_id, "/version")
            return
        except Exception:
            if asyncio.get_running_loop().time() >= deadline:
                return
            await asyncio.sleep(10)


async def _recover_job(job):
    ctx = job.get("context")
    if ctx and ctx.get("source_stopped"):
        # After a host reboot Portainer and the NODE agents may come up later than DSM.
        await wait_for_docker((ctx["source_id"], ctx["target_id"]))
        message = "DSM se během migrace restartoval"
    elif not ctx and any(s["name"] == "Zastavení zdroje" for s in job["steps"]):
        message = "DSM se během migrace restartoval a starší verze neuložila její stav. Zkontroluj ručně zdrojový i cílový stack."
    else:
        message = "DSM se restartoval před zastavením zdroje, nic se nezměnilo"
    await fail_migration(job, message)


def recover_interrupted_migrations():
    """Called once at startup: no worker survives a restart, so every active job is an orphan."""
    for job_id in active_migration_ids():
        job = load_job(job_id)
        job["status"] = "rollback"; persist_job(job)
        task = asyncio.create_task(_recover_job(job))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
