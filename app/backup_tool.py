"""restic + rclone in short-lived containers on the NODE that holds the data.

Payload goes NODE -> storage directly. Credentials are copied into the created
container through the Docker archive API, so they never appear in its
environment, command line or logs.
"""
import configparser
import io
import tarfile

from .core import *

TOOL_IMAGE = "alpine:3.22"
EXIT_MESSAGES = {90: "NODE nedokázal nainstalovat restic/rclone (přístup na internet?)",
                 91: "SFTP server neodpovídá na zadané adrese a portu",
                 92: "do cílové složky nelze zapisovat"}
FORGET_FAILED = 80

# shell_type/disable_hashcheck: Synology accounts usually have SFTP but no shell.
PRELUDE = r"""set -eu
apk add --no-cache -q restic rclone openssh-client >/tmp/apk.log 2>&1 || { tail -5 /tmp/apk.log; exit 90; }
if [ -f /dsm/sftp-pass ]; then printf 'pass = %s\n' "$(rclone obscure - < /dsm/sftp-pass)" >> /dsm/rclone.conf; fi
export RCLONE_CONFIG=/dsm/rclone.conf RESTIC_PASSWORD_FILE=/dsm/password RESTIC_PROGRESS_FPS=0.3
"""
CHECK = r"""export RCLONE_RETRIES=1 RCLONE_LOW_LEVEL_RETRIES=2 RCLONE_CONTIMEOUT=15s
if [ -n "${SFTP_HOST:-}" ] && [ ! -s /dsm/known_hosts ]; then
  ssh-keyscan -T 10 -p "$SFTP_PORT" "$SFTP_HOST" > /dsm/known_hosts 2>/dev/null || true
  [ -s /dsm/known_hosts ] || exit 91
fi
{ rclone mkdir "dst:$DST_PATH" && echo ok | rclone rcat "dst:$DST_PATH/.dsm-write-test" && rclone deletefile "dst:$DST_PATH/.dsm-write-test"; } 2>/tmp/rclone.log || { tail -4 /tmp/rclone.log; exit 92; }
rc=0; restic cat config >/dev/null 2>/tmp/restic.log || rc=$?
if [ "$rc" = 10 ]; then restic init; elif [ "$rc" != 0 ]; then tail -4 /tmp/restic.log; exit "$rc"; fi
"""
BACKUP = r"""restic unlock >/dev/null 2>&1 || true
restic backup --json --retry-lock 30m --host dsm --tag "$TAG" /backup
if [ -n "$KEEP" ]; then
  restic forget --retry-lock 30m --host dsm --tag "$TAG" --group-by host $KEEP --prune >/tmp/forget.log 2>&1 || { tail -5 /tmp/forget.log; exit 80; }
fi
"""
SNAPSHOTS = "restic snapshots --json --no-lock > /dsm/out.json\n"
MANIFEST = 'restic dump --no-lock "$SNAPSHOT" /backup/meta/manifest.json > /dsm/out.json\n'
RESTORE = 'restic restore --json --retry-lock 30m "$SNAPSHOT:/backup/volumes" --target /restore\n'


def pack(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        folders = sorted({"/".join(name.split("/")[:i]) for name in files for i in range(1, name.count("/") + 1)})
        for folder in folders:
            info = tarfile.TarInfo(folder); info.type = tarfile.DIRTYPE; info.mode = 0o700
            tar.addfile(info)
        for name, data in files.items():
            data = data.encode() if isinstance(data, str) else data
            info = tarfile.TarInfo(name); info.size = len(data); info.mode = 0o600
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def unpack_single(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = next(m for m in tar.getmembers() if m.isfile())
        return tar.extractfile(member).read()


def demux(data):
    """Strip the 8-byte frame headers of a non-TTY Docker log stream."""
    out, pos = [], 0
    while pos + 8 <= len(data):
        if data[pos] > 2 or data[pos + 1:pos + 4] != b"\0\0\0":
            return data.decode("utf-8", "replace")
        size = int.from_bytes(data[pos + 4:pos + 8], "big")
        out.append(data[pos + 8:pos + 8 + size]); pos += 8 + size
    return (b"".join(out) if out else data).decode("utf-8", "replace")


async def run_tool(endpoint_id, script, files=None, mounts=(), env=None, collect=(), on_log=None, track=None, timeout=86400):
    """Return (exit_code, log_tail, {path: bytes}). The container is always removed."""
    name = "dsm-tool-" + uuid.uuid4().hex[:10]
    base = "/containers/" + name
    await ensure_image(endpoint_id, TOOL_IMAGE)
    if track:
        track(endpoint_id, name)

    async def logs(tail):
        r = await docker_request(endpoint_id, "GET", base + "/logs", params={"stdout": "1", "stderr": "1", "tail": str(tail)})
        return demux(r.content) if r.status_code == 200 else ""

    try:
        r = await docker_request(endpoint_id, "POST", "/containers/create", params={"name": name}, json={
            "Image": TOOL_IMAGE, "Cmd": ["sh", "/dsm/run.sh"], "Env": [k + "=" + str(v) for k, v in (env or {}).items()],
            "HostConfig": {"NetworkMode": "host", "Mounts": [
                {"Type": "volume", "Source": source, "Target": target, "ReadOnly": readonly} for source, target, readonly in mounts]}})
        if r.status_code != 201:
            raise RuntimeError("Pomocný kontejner nelze vytvořit: " + r.text[:500])
        r = await docker_request(endpoint_id, "PUT", base + "/archive", params={"path": "/"}, timeout=300,
                                 content=pack({**(files or {}), "dsm/run.sh": script}), headers={"Content-Type": "application/x-tar"})
        if r.status_code != 200:
            raise RuntimeError("Do pomocného kontejneru nelze zapsat: " + r.text[:500])
        r = await docker_request(endpoint_id, "POST", base + "/start")
        if r.status_code not in (204, 304):
            raise RuntimeError("Pomocný kontejner nelze spustit: " + r.text[:500])
        deadline = asyncio.get_running_loop().time() + timeout
        failures = 0
        while True:
            await asyncio.sleep(2)
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError("Vypršel časový limit operace")
            try:
                state = (await docker_get(endpoint_id, base + "/json")).json()["State"]
                failures = 0
            except Exception:
                # Long uploads must survive a short Portainer or WireGuard outage.
                failures += 1
                if failures >= 30:
                    raise
                continue
            if state.get("Status") in ("exited", "dead"):
                break
            if on_log:
                try:
                    on_log(await logs(5))
                except Exception:
                    pass
        found = {}
        for path in collect:
            r = await docker_request(endpoint_id, "GET", base + "/archive", params={"path": path}, timeout=120)
            if r.status_code == 200:
                found[path] = unpack_single(r.content)
        return int(state.get("ExitCode") or 0), await logs(200), found
    finally:
        try:
            await remove_container(endpoint_id, name)
        except Exception:
            pass


# --- destinations -----------------------------------------------------------

def get_destinations():
    with db() as conn:
        rows = conn.execute("SELECT * FROM backup_destinations ORDER BY name").fetchall()
    return [{**dict(r), "config": unseal_config(json.loads(r["config_json"]))} for r in rows]


def get_destination(destination_id):
    found = next((d for d in get_destinations() if d["id"] == destination_id), None)
    if not found:
        raise HTTPException(404, "Cíl zálohy neexistuje")
    return found


def save_destination(d):
    with db() as conn:
        conn.execute("""INSERT INTO backup_destinations(id,name,type,endpoint_id,config_json,updated_at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, endpoint_id=excluded.endpoint_id,
            config_json=excluded.config_json, updated_at=excluded.updated_at""",
            (d["id"], d["name"], d["type"], int(d["endpoint_id"]), json.dumps(seal_config(d["config"])), utcnow()))


def _destination_files(d):
    c = d["config"]
    files = {"dsm/password": c["password"]}
    if d["type"] == "sftp":
        remote = {"type": "sftp", "host": c["host"], "port": c["port"], "user": c["user"], "known_hosts_file": "/dsm/known_hosts",
                  "shell_type": "none", "disable_hashcheck": "true"}
        files["dsm/sftp-pass"] = c["sftp_password"]
        files["dsm/known_hosts"] = c.get("known_hosts") or ""
    else:
        remote = {"type": "onedrive", "token": c["token"], "drive_id": c["drive_id"], "drive_type": c["drive_type"]}
        for key in ("client_id", "client_secret"):
            if c.get(key):
                remote[key] = c[key]
        if c.get("tenant"):
            remote["token_url"] = "https://login.microsoftonline.com/" + c["tenant"] + "/oauth2/v2.0/token"
    files["dsm/rclone.conf"] = "[dst]\n" + "".join(k + " = " + str(v) + "\n" for k, v in remote.items())
    return files


def _keep_rotated_token(d, raw):
    """OneDrive refresh tokens expire after 90 days unless the rotated one is stored."""
    parser = configparser.RawConfigParser()
    parser.read_string(raw.decode())
    token = parser.get("dst", "token", fallback="")
    if token and token != d["config"]["token"] and json.loads(token).get("refresh_token"):
        old, d["config"]["token"] = d["config"]["token"], token
        stored = next((x for x in get_destinations() if x["id"] == d["id"]), None)
        # d may hold edits that have not passed the test yet, so update only the stored token.
        if stored and stored["config"]["token"] == old:
            stored["config"]["token"] = token; save_destination(stored)


async def run_restic(d, script, endpoint_id=None, files=None, env=None, collect=(), **kwargs):
    c = d["config"]
    env = {"RESTIC_REPOSITORY": "rclone:dst:" + c["path"], "DST_PATH": c["path"], **(env or {})}
    if d["type"] == "sftp":
        env.update(SFTP_HOST=c["host"], SFTP_PORT=c["port"])
    collect = list(collect) + (["/dsm/rclone.conf"] if d["type"] == "onedrive" else [])
    code, log, found = await run_tool(endpoint_id or d["endpoint_id"], PRELUDE + script, {**_destination_files(d), **(files or {})},
                                      env=env, collect=collect, **kwargs)
    if "/dsm/rclone.conf" in found:
        try:
            _keep_rotated_token(d, found["/dsm/rclone.conf"])
        except Exception:
            pass
    if code not in (0, FORGET_FAILED):
        tail = "\n".join(line for line in log.splitlines() if line.strip() and '"message_type":"status"' not in line)[-900:]
        reason = EXIT_MESSAGES.get(code) or ("nesouhlasí šifrovací heslo repozitáře" if code == 12 else "restic skončil s kódem " + str(code))
        raise RuntimeError(reason + ("\n" + tail if tail else ""))
    return code, log, found


async def check_destination(d):
    _, _, found = await run_restic(d, CHECK, collect=["/dsm/known_hosts"] if d["type"] == "sftp" else [], timeout=300)
    if d["type"] == "sftp" and found.get("/dsm/known_hosts"):
        d["config"]["known_hosts"] = found["/dsm/known_hosts"].decode()


async def list_snapshots(d):
    _, _, found = await run_restic(d, SNAPSHOTS, collect=["/dsm/out.json"], timeout=600)
    rows = json.loads(found["/dsm/out.json"] or b"[]") or []
    return sorted(({"id": s["id"], "time": s["time"], "tag": (s.get("tags") or [""])[0],
                    "size": (s.get("summary") or {}).get("total_bytes_processed")} for s in rows), key=lambda s: s["time"], reverse=True)


async def read_manifest(d, snapshot, endpoint_id=None, track=None):
    _, _, found = await run_restic(d, MANIFEST, endpoint_id, env={"SNAPSHOT": snapshot}, collect=["/dsm/out.json"], track=track, timeout=600)
    return json.loads(found["/dsm/out.json"])


def last_message(log, message_type):
    for line in reversed(log.splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("message_type") == message_type:
            return data
    return None
