from ..core import *
from ..backup_tool import get_destinations, get_destination, save_destination, check_destination, list_snapshots
from ..backups import (DSM_TARGET, get_policies, save_policy, start_backup, enqueue, get_runs, error_text)
from ..recovery import delete_volume_retry

ADMIN = require_permission("admin")


def _admin_write(session=Depends(require_csrf)):
    if "admin" not in user_permissions(session.get("user", "")):
        raise HTTPException(403, "Permission denied")
    return session


def _text(payload, key, pattern, message, default=""):
    value = str(payload.get(key) if payload.get(key) is not None else default).strip()
    if not re.fullmatch(pattern, value):
        raise HTTPException(400, message)
    return value


def _public_destination(d):
    c = d["config"]
    return {"id": d["id"], "name": d["name"], "type": d["type"], "endpoint_id": d["endpoint_id"], "updated_at": d["updated_at"],
            **{k: c.get(k) for k in ("path", "host", "port", "user", "client_id", "tenant", "drive_type")}}


async def _onedrive_drive(token):
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get("https://graph.microsoft.com/v1.0/me/drive", headers={"Authorization": "Bearer " + str(token.get("access_token"))})
    if r.status_code == 401:
        raise HTTPException(400, "Token OneDrive už neplatí. Spusť rclone authorize znovu a vlož nový výstup.")
    if r.status_code != 200:
        raise HTTPException(400, "OneDrive není dostupný: HTTP " + str(r.status_code) + " " + r.text[:300])
    return r.json()["id"], r.json()["driveType"]


@app.get("/api/remote-backups")
async def remote_backups(session=Depends(ADMIN)):
    runs = [{k: r[k] for k in ("id", "kind", "stack_name", "status", "steps", "error", "created_at", "updated_at")} for r in get_runs(limit=60)]
    return {"destinations": [_public_destination(d) for d in get_destinations()], "policies": get_policies(), "runs": runs,
            "endpoints": [{"id": e["Id"], "name": e["Name"]} for e in await get_endpoints()],
            "stacks": sorted({s["Name"] for s in await get_stacks() if not s["Name"].startswith("dsm-")})}


@app.post("/api/remote-backups/destinations")
async def write_destination(request: Request, session=Depends(_admin_write)):
    p = await request.json()
    old = get_destination(p["id"]) if p.get("id") else None
    kind = old["type"] if old else p.get("type")
    if kind not in ("sftp", "onedrive"):
        raise HTTPException(400, "Neznámý typ úložiště")
    config = dict(old["config"]) if old else {}
    path = _text(p, "path", r"[\w .@/-]+", "Neplatná cílová složka").rstrip("/")
    if not path or ".." in path.split("/"):
        raise HTTPException(400, "Neplatná cílová složka")
    config["path"] = path
    # Without this key the backups are unreadable, so it can also be supplied to attach an existing repository.
    if not old:
        config["password"] = _text(p, "password", r"[^\r\n]{12,}|", "Šifrovací heslo musí mít aspoň 12 znaků") or secrets.token_urlsafe(32)
    if kind == "sftp":
        host = _text(p, "host", r"[A-Za-z0-9.-]+", "Neplatná adresa NAS").lower()
        port = int(_text(p, "port", r"\d{1,5}", "Neplatný port", 22))
        if (host, port) != (config.get("host"), config.get("port")) or p.get("reset_host_key"):
            config["known_hosts"] = ""
        config.update(host=host, port=port, user=_text(p, "user", r"[\w.@\\-]+", "Neplatný uživatel"))
        if p.get("sftp_password"):
            config["sftp_password"] = _text(p, "sftp_password", r"[^\r\n]+", "Neplatné heslo")
        if not config.get("sftp_password"):
            raise HTTPException(400, "Zadej heslo k NAS")
    else:
        for key in ("client_id", "tenant"):
            config[key] = _text(p, key, r"[A-Za-z0-9.-]*", "Neplatné " + key)
        if p.get("client_secret"):
            config["client_secret"] = _text(p, "client_secret", r"[^\s]+", "Neplatný client secret")
        if p.get("token"):
            # rclone prints the JSON between two marker lines; accept the whole output.
            match = re.search(r"\{.*\}", str(p["token"]), re.S)
            try:
                token = json.loads(match[0])
                assert token["access_token"] and token["refresh_token"]
            except Exception:
                raise HTTPException(400, "Vlož celý výstup příkazu rclone authorize (JSON s refresh_token)")
            config["drive_id"], config["drive_type"] = await _onedrive_drive(token)
            config["token"] = json.dumps(token)
        if not config.get("token"):
            raise HTTPException(400, "Vlož výstup příkazu rclone authorize")
    destination = {"id": old["id"] if old else uuid.uuid4().hex[:12], "type": kind, "config": config,
                   "name": _text(p, "name", r"[^\r\n]{1,60}", "Zadej název cíle"),
                   "endpoint_id": int(_text(p, "endpoint_id", r"\d+", "Vyber NODE"))}
    try:
        await check_destination(destination)
    except Exception as exc:
        raise HTTPException(400, "Test cíle selhal: " + error_text(exc))
    save_destination(destination)
    return {"id": destination["id"], "password": None if old else config["password"]}


@app.post("/api/remote-backups/destinations/{destination_id}/password")
async def destination_password(destination_id: str, session=Depends(_admin_write)):
    return {"password": get_destination(destination_id)["config"]["password"]}


@app.delete("/api/remote-backups/destinations/{destination_id}")
async def delete_destination(destination_id: str, session=Depends(_admin_write)):
    used = [p["stack_name"] for p in get_policies() if destination_id in p["destinations"]]
    if used:
        raise HTTPException(409, "Cíl používá plán zálohování: " + ", ".join(used))
    with db() as conn:
        conn.execute("DELETE FROM backup_destinations WHERE id=?", (destination_id,))
    return {"ok": True}


@app.get("/api/remote-backups/destinations/{destination_id}/snapshots")
async def destination_snapshots(destination_id: str, session=Depends(ADMIN)):
    try:
        return {"snapshots": await list_snapshots(get_destination(destination_id))}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Zálohy nelze načíst: " + error_text(exc))


@app.put("/api/remote-backups/policies/{stack_name}")
async def write_policy(stack_name: str, request: Request, session=Depends(_admin_write)):
    p = await request.json()
    if stack_name != DSM_TARGET and stack_name not in {s["Name"] for s in await get_stacks()}:
        raise HTTPException(404, "Stack neexistuje")
    destinations = [d["id"] for d in get_destinations() if d["id"] in (p.get("destinations") or [])]
    if not destinations:
        raise HTTPException(400, "Vyber aspoň jeden cíl")
    options = {"destinations": destinations,
               "mode": _text(p, "mode", "snapshot|live", "Neplatný režim", "snapshot"),
               "schedule": _text(p, "schedule", "manual|daily|weekly", "Neplatný plán", "daily"),
               "weekday": int(_text(p, "weekday", "[0-6]", "Neplatný den", 6)),
               "time": _text(p, "time", r"([01]\d|2[0-3]):[0-5]\d", "Neplatný čas", "02:30"),
               "keep": {k: int(_text(p.get("keep") or {}, k, r"\d{1,3}", "Neplatný počet záloh", 0)) for k in ("daily", "weekly", "monthly")}}
    save_policy(stack_name, options)
    return {"ok": True}


@app.delete("/api/remote-backups/policies/{stack_name}")
async def delete_policy(stack_name: str, session=Depends(_admin_write)):
    with db() as conn:
        conn.execute("DELETE FROM backup_policies WHERE stack_name=?", (stack_name,))
    return {"ok": True}


@app.post("/api/remote-backups/policies/{stack_name}/run")
async def run_policy(stack_name: str, session=Depends(_admin_write)):
    policy = next((p for p in get_policies() if p["stack_name"] == stack_name), None)
    if not policy:
        raise HTTPException(404, "Plán zálohování neexistuje")
    return {"run_id": start_backup(policy)["id"]}


@app.post("/api/remote-backups/restore")
async def restore_snapshot(request: Request, session=Depends(_admin_write)):
    p = await request.json()
    params = {"destination": get_destination(p.get("destination"))["id"], "snapshot": _text(p, "snapshot", "[0-9a-f]{8,64}", "Neplatná záloha")}
    if p.get("target_id"):
        params["target_id"] = int(p["target_id"])
        if params["target_id"] not in {e["Id"] for e in await get_endpoints()}:
            raise HTTPException(404, "Cílový NODE neexistuje")
    return {"run_id": enqueue("restore", _text(p, "stack_name", r"[\w.-]+", "Neplatný stack"), params)["id"]}


def _local_snapshot(backup_id):
    manifest = json.loads(setting_get("backup:" + backup_id, "null"))
    if not manifest:
        raise HTTPException(404, "Snapshot neexistuje")
    return manifest


@app.post("/api/backups/{backup_id}/restore")
async def restore_local_snapshot(backup_id: str, session=Depends(_admin_write)):
    return {"run_id": enqueue("restore", _local_snapshot(backup_id)["stack"]["name"], {"local": backup_id})["id"]}


@app.delete("/api/backups/{backup_id}")
async def delete_local_snapshot(backup_id: str, session=Depends(_admin_write)):
    manifest = _local_snapshot(backup_id)
    if get_runs("stack_name=? AND status IN ('queued','running')", (manifest["stack"]["name"],)):
        raise HTTPException(409, "Se stackem se právě pracuje, zkus to po dokončení")
    for volume in manifest["volumes"]:
        if volume["backup"].startswith("dsm-backup-"):
            await delete_volume_retry(int(manifest["stack"]["endpoint_id"]), volume["backup"])
    with db() as conn:
        conn.execute("DELETE FROM app_settings WHERE key=?", ("backup:" + backup_id,))
    return {"ok": True}
