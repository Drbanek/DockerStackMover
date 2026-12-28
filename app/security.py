"""Login throttling, response headers and remembered SSH host keys."""
import base64
import ipaddress
import time
from collections import defaultdict, deque

import paramiko

from .core import *

# --- login ------------------------------------------------------------------------

WINDOW = 15 * 60
PER_ADDRESS = 10
PER_ACCOUNT = 30
_failures = defaultdict(deque)
_trusted = {}  # (account, address) -> time of the last successful login


def client_address(request):
    """The proxy in front of DSM appends the real address; from the outside it cannot be forged."""
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    try:
        if forwarded and not ipaddress.ip_address(peer).is_global:
            return str(ipaddress.ip_address(forwarded))
    except ValueError:
        pass
    return peer


def _recent(key, now):
    entries = _failures[key]
    while entries and now - entries[0] > WINDOW:
        entries.popleft()
    return entries


def login_allowed(username, address):
    """Counts the attempt in advance, so that parallel guesses do not slip through."""
    now, name = time.monotonic(), username.strip().lower()
    for key in [k for k, v in _failures.items() if not v or now - v[-1] > WINDOW]:
        del _failures[key]
    by_address, by_account = _recent(("address", address), now), _recent(("account", name), now)
    # Guessing from many addresses must not lock out the owner at an address that already logged in.
    known = now - _trusted.get((name, address), -10**9) < 30 * 86400
    if len(by_address) >= PER_ADDRESS or len(by_account) >= PER_ACCOUNT and not known:
        return False
    by_address.append(now); by_account.append(now)
    return True


def login_succeeded(username, address):
    name = username.strip().lower()
    _failures.pop(("address", address), None)
    if _failures.get(("account", name)):
        _failures[("account", name)].pop()
    _trusted[(name, address)] = time.monotonic()


# --- response headers -----------------------------------------------------------------

HEADERS = {
    # The page uses inline handlers, so scripts cannot be stricter; everything else is.
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    for name, value in HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# --- SSH host keys ----------------------------------------------------------------------

with db() as _conn:
    _conn.execute("CREATE TABLE IF NOT EXISTS ssh_host_keys (host TEXT PRIMARY KEY, key_type TEXT NOT NULL, key_data TEXT NOT NULL, created_at TEXT NOT NULL)")


def _name(host, port):
    return host if int(port or 22) == 22 else "[" + host + "]:" + str(port)


def fingerprint(data):
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(data)).digest()).decode().rstrip("=")


def known_hosts():
    with db() as conn:
        rows = conn.execute("SELECT * FROM ssh_host_keys ORDER BY host").fetchall()
    return [{"host": r["host"], "fingerprint": fingerprint(r["key_data"]), "created_at": r["created_at"]} for r in rows]


def forget_host(host, port=22):
    with db() as conn:
        conn.execute("DELETE FROM ssh_host_keys WHERE host=?", (_name(host, port),))


class _Remember(paramiko.MissingHostKeyPolicy):
    """The first connection is trusted, every later one has to show the same key."""
    def missing_host_key(self, client, hostname, key):
        with db() as conn:
            conn.execute("INSERT INTO ssh_host_keys(host,key_type,key_data,created_at) VALUES(?,?,?,?)", (hostname, key.get_name(), key.get_base64(), utcnow()))


def ssh_connect(host, port, username, password):
    name = _name(host, port)
    with db() as conn:
        row = conn.execute("SELECT * FROM ssh_host_keys WHERE host=?", (name,)).fetchone()
    c = paramiko.SSHClient()
    if row:
        entry = paramiko.hostkeys.HostKeyEntry.from_line(" ".join((name, row["key_type"], row["key_data"])))
        c.get_host_keys().add(name, row["key_type"], entry.key)
        c.set_missing_host_key_policy(paramiko.RejectPolicy())
    else:
        c.set_missing_host_key_policy(_Remember())
    try:
        c.connect(hostname=host, port=int(port or 22), username=username, password=password,
                  timeout=10, banner_timeout=10, auth_timeout=10, look_for_keys=False, allow_agent=False)
    except paramiko.BadHostKeyException:
        c.close()
        raise RuntimeError("Server " + name + " se hlásí jiným SSH klíčem než minule, heslo jsem neposlal. "
                           "Pokud jsi ho přeinstaloval, smaž jeho otisk v Nastavení → Přístup k DSM a zkus to znovu.")
    except BaseException:
        c.close()
        raise
    return c


# --- open management ports --------------------------------------------------------------------

@app.get("/api/system/exposed-ports")
async def exposed_ports(session=Depends(require_permission("admin"))):
    """Servers whose Portainer Agent answers outside of the WireGuard network. Only an open connection counts as proof."""
    settings = get_endpoint_settings()

    async def probe(endpoint_id, host):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, 9001), 2)
            writer.close()
            return {"endpoint_id": endpoint_id, "address": host}
        except (OSError, asyncio.TimeoutError):
            return None
    targets = [(i, s["lan_ip"]) for i, s in settings.items() if s["role"] in ("NODE", "PROXY") and s["lan_ip"] and not s["lan_ip"].startswith("10.200.")]
    found = [x for x in await asyncio.gather(*(probe(*t) for t in targets)) if x]
    names = {int(e["Id"]): e.get("Name") for e in await get_endpoints()} if found else {}
    return [{**x, "name": names.get(x["endpoint_id"]) or "Server " + str(x["endpoint_id"])} for x in found]


@app.get("/api/system/ssh-hosts")
async def ssh_hosts_list(session=Depends(require_permission("admin"))):
    return known_hosts()


@app.delete("/api/system/ssh-hosts")
async def ssh_hosts_delete(host: str, session=Depends(require_csrf)):
    if "admin" not in user_permissions(session.get("user", "")):
        raise HTTPException(403, "Permission denied")
    with db() as conn:
        conn.execute("DELETE FROM ssh_host_keys WHERE host=?", (host,))
    return {"ok": True}
