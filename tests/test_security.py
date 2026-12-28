import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import paramiko
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import core, crypto, security

PUBLIC = {"/health", "/", "/api/setup", "/api/setup/status", "/api/login", "/api/logout", "/api/app/update", "/api/app/webhook/{token}"}


@pytest.fixture
def user(world):
    with core.db() as conn:
        conn.execute("DELETE FROM app_users WHERE username IN ('eva','adam')")
        for name, perms in (("eva", "dashboard_read"), ("adam", "admin")):
            conn.execute("INSERT INTO app_users(username,password_hash,updated_at,permissions,enabled) VALUES(?,?,?,?,1)", (name, core.password_hash("correct-horse"), core.utcnow(), perms))
    security._failures.clear(); security._trusted.clear(); core.sessions.clear()
    return "eva"


def client(name=None, **headers):
    c = TestClient(core.app)
    c.headers.update(headers)
    if name:
        r = c.post("/api/login", json={"username": name, "password": "correct-horse"}); assert r.status_code == 200
        c.headers["X-CSRF-Token"] = r.json()["csrf"]
    return c


def routes():
    result, stack = [], list(core.app.routes)
    while stack:
        r = stack.pop()
        if isinstance(r, APIRoute):
            result += [(m, r.path) for m in r.methods]
        stack += getattr(r, "routes", None) or []
    return result


def fill(path):
    return path.replace("{", "").replace("}", "") if "_id" not in path else __import__("re").sub(r"\{\w+\}", "1", path)


def test_every_address_requires_login(world):
    found = routes(); assert len(found) > 80
    c = TestClient(core.app)
    for method, path in found:
        if path not in PUBLIC and method != "HEAD":
            assert c.request(method, fill(path), json={}).status_code == 401, method + " " + path


def test_reader_cannot_change_anything(user):
    c = client("eva")
    for method, path in routes():
        if method in ("POST", "PUT", "DELETE") and path not in PUBLIC and path != "/api/account/password":
            assert c.request(method, fill(path), params={"host": "x", "repo": "x"}, json={}).status_code == 403, method + " " + path


def test_changes_need_csrf_token(user):
    c = client("adam"); del c.headers["X-CSRF-Token"]
    for method, path in routes():
        if method in ("POST", "PUT", "DELETE") and path not in PUBLIC:
            assert c.request(method, fill(path), params={"host": "x", "repo": "x"}, json={}).status_code == 403, method + " " + path


def test_api_description_is_not_public(world):
    c = TestClient(core.app)
    assert [c.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404] * 3


def test_guessing_is_stopped_even_with_right_password(user):
    c = client()
    for _ in range(security.PER_ADDRESS):
        assert c.post("/api/login", json={"username": user, "password": "wrong"}).status_code == 401
    assert c.post("/api/login", json={"username": user, "password": "correct-horse"}).status_code == 429
    for entries in security._failures.values():
        for i in range(len(entries)):
            entries[i] -= security.WINDOW + 1
    assert c.post("/api/login", json={"username": user, "password": "correct-horse"}).status_code == 200


def test_distributed_guessing_does_not_lock_out_owner(user):
    assert security.login_allowed(user, "192.168.1.5"); security.login_succeeded(user, "192.168.1.5")
    for i in range(security.PER_ACCOUNT):
        assert security.login_allowed(user, "203.0.113." + str(i))
    assert not security.login_allowed(user, "198.51.100.1")
    assert security.login_allowed(user, "192.168.1.5")


@pytest.mark.parametrize("peer, forwarded, expected", [("192.168.1.10", "1.1.1.1, 203.0.113.5", "203.0.113.5"), ("8.8.8.8", "1.1.1.1", "8.8.8.8"), ("192.168.1.10", "", "192.168.1.10"), ("192.168.1.10", "nonsense", "192.168.1.10")])
def test_client_address(peer, forwarded, expected):
    request = type("R", (), {"client": type("C", (), {"host": peer})(), "headers": {"x-forwarded-for": forwarded}})()
    assert security.client_address(request) == expected


def test_login_accepts_any_text(user):
    assert client().post("/api/login", json={"username": "žluťoučký", "password": "kůň"}).status_code == 401


def test_session_expires(user):
    c = client("eva"); assert c.get("/api/session").status_code == 200
    next(iter(core.sessions.values()))["created"] -= core.SESSION_SECONDS + 1
    assert c.get("/api/session").status_code == 401 and not core.sessions


def test_password_change_ends_other_sessions(user):
    here, elsewhere = client("eva"), client("eva")
    assert here.put("/api/account/password", json={"current_password": "correct-horse", "new_password": "new-long-password"}).status_code == 200
    assert here.get("/api/session").status_code == 200 and elsewhere.get("/api/session").status_code == 401


def test_administrator_change_ends_sessions(user):
    admin, eva = client("adam"), client("eva")
    admin.put("/api/users/eva", json={"permissions": ["dashboard_read"], "enabled": False})
    assert eva.get("/api/session").status_code == 401
    admin.put("/api/users/eva", json={"permissions": ["dashboard_read"], "enabled": True, "password": "another-password"})
    assert eva.get("/api/session").status_code == 401
    assert admin.delete("/api/users/eva").status_code == 200


def test_cookie_and_headers(user):
    r = client().post("/api/login", json={"username": user, "password": "correct-horse"}, headers={"X-Forwarded-Proto": "https"})
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert "secure" not in client().post("/api/login", json={"username": user, "password": "correct-horse"}).headers["set-cookie"].lower()
    page = client().get("/")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"] and page.headers["x-content-type-options"] == "nosniff"
    assert client().get("/api/setup/status").headers["cache-control"] == "no-store"


def test_old_password_hash_works_and_is_upgraded(user):
    import hashlib
    old = "abcd$" + hashlib.pbkdf2_hmac("sha256", b"correct-horse", b"abcd", 310000).hex()
    with core.db() as conn:
        conn.execute("UPDATE app_users SET password_hash=? WHERE username='eva'", (old,))
    assert not core.authenticate("eva", "wrong") and core.authenticate("eva", "correct-horse")
    with core.db() as conn:
        assert conn.execute("SELECT password_hash FROM app_users WHERE username='eva'").fetchone()[0].startswith("600000$")
    assert core.authenticate("eva", "correct-horse")


# --- encryption ---------------------------------------------------------------------------

def run_dsm(folder, code, **env):
    r = subprocess.run([sys.executable, "-c", "from app import main, core\n" + code], cwd=os.path.dirname(os.path.dirname(__file__)), capture_output=True, text=True,
                       env={**os.environ, "MOVER_DB_PATH": str(folder / "mover.db"), **env})
    assert r.returncode == 0, r.stderr
    return r.stdout


SECRETS = ["ptr_plain", "agent_plain", "gh_plain", "env_plain", "restic_plain", "nas_plain", "own_plain"]
FILL = """
now=core.utcnow()
with core.db() as c:
    c.execute("INSERT OR REPLACE INTO app_settings VALUES('portainer_token','ptr_plain',1,?)",(now,))
    c.execute("INSERT OR REPLACE INTO app_settings VALUES('github_token:shop','own_plain',1,?)",(now,))
    c.execute("INSERT OR REPLACE INTO app_settings VALUES('portainer_url','https://p',0,?)",(now,))
    c.execute("INSERT INTO endpoint_settings(endpoint_id,agent_token,updated_at) VALUES(1,'agent_plain',?)",(now,))
    c.execute("INSERT INTO github_repos(repo,token,updated_at) VALUES('a/b','gh_plain',?)",(now,))
    c.execute("INSERT INTO stack_versions(stack_name,endpoint_id,compose,env_json,created_at,username,kind,status) VALUES('s',1,'x','[{\\"name\\":\\"A\\",\\"value\\":\\"env_plain\\"}]',?,'u','create','ok')",(now,))
    c.execute("INSERT INTO backup_destinations(id,name,type,endpoint_id,config_json,updated_at) VALUES('d','n','sftp',1,'{\\"host\\":\\"nas\\",\\"password\\":\\"restic_plain\\",\\"sftp_password\\":\\"nas_plain\\"}',?)",(now,))
"""
READ = """
from app.updates import get_repos, github_token
from app.stacks import get_versions
from app.backup_tool import get_destination
c=get_destination('d')['config']
print(core.setting_get('portainer_token'),core.setting_get('portainer_url'),core.get_endpoint_settings()[1]['agent_token'],get_repos()['a/b'],github_token('shop','a/b')[0],get_versions('stack_name=?',('s',))[0]['env'],c['password'],c['sftp_password'],c['host'])
"""


def test_existing_secrets_are_encrypted_on_start(tmp_path):
    run_dsm(tmp_path, FILL)
    assert all(s.encode() in (tmp_path / "mover.db").read_bytes() for s in SECRETS)
    out = run_dsm(tmp_path, READ)
    raw = (tmp_path / "mover.db").read_bytes()
    assert all(s in out for s in SECRETS) and "https://p" in out and "nas" in out
    assert not [s for s in SECRETS if s.encode() in raw], "nothing readable may stay in the file, not even in free pages"
    assert (tmp_path / "secret.key").stat().st_mode & 0o777 == 0o600 and (tmp_path / "mover.db").stat().st_mode & 0o777 == 0o600
    assert run_dsm(tmp_path, READ) == out, "a second start changes nothing"
    (tmp_path / "secret.key").unlink()
    lost = run_dsm(tmp_path, "print(repr(core.setting_get('portainer_token')))")
    assert "''" in lost and "secret.key" in lost


def test_key_from_environment_leaves_no_file(tmp_path):
    out = run_dsm(tmp_path, "core.setting_set('t','hodnota',True); print(core.setting_get('t'))", MOVER_SECRET_KEY="vlastní klíč")
    assert "hodnota" in out and not (tmp_path / "secret.key").exists()


def test_new_secrets_are_stored_encrypted(world):
    core.setting_set("github_token", "gh-value", True)
    core.save_endpoint_setting(77, False, agent_token="agent-value"); core.save_endpoint_setting(77, False, agent_token=None)
    with core.db() as conn:
        assert conn.execute("SELECT value FROM app_settings WHERE key='github_token'").fetchone()[0].startswith(crypto.PREFIX)
        assert conn.execute("SELECT agent_token FROM endpoint_settings WHERE endpoint_id=77").fetchone()[0].startswith(crypto.PREFIX)
    assert core.get_endpoint_settings()[77]["agent_token"] == "agent-value"
    with core.db() as conn:
        conn.execute("DELETE FROM endpoint_settings WHERE endpoint_id=77"); conn.execute("DELETE FROM app_settings WHERE key='github_token'")


# --- SSH ---------------------------------------------------------------------------------------

class Server(paramiko.ServerInterface):
    def __init__(self): self.passwords = []
    def get_allowed_auths(self, _u): return "password"
    def check_auth_password(self, _u, password):
        self.passwords.append(password); return paramiko.AUTH_SUCCESSFUL


@pytest.fixture
def ssh(world):
    with core.db() as conn:
        conn.execute("DELETE FROM ssh_host_keys")
    listener = socket.create_server(("127.0.0.1", 0)); server = Server()
    state = type("S", (), {"key": paramiko.ECDSAKey.generate(), "server": server, "port": listener.getsockname()[1]})()

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            t = paramiko.Transport(conn); t.add_server_key(state.key)
            try:
                t.start_server(server=server)
            except Exception:
                pass
    threading.Thread(target=serve, daemon=True).start()
    yield state
    listener.close()


def test_changed_ssh_key_gets_no_password(ssh):
    connect = lambda: security.ssh_connect("127.0.0.1", ssh.port, "u", "tajne").close()
    connect(); connect()
    assert len(ssh.server.passwords) == 2 and security.known_hosts()[0]["fingerprint"].startswith("SHA256:")
    ssh.key = paramiko.ECDSAKey.generate()
    with pytest.raises(RuntimeError, match="jiným SSH klíčem"):
        connect()
    assert len(ssh.server.passwords) == 2, "the password must not be sent"
    security.forget_host("127.0.0.1", ssh.port); connect()
    assert len(ssh.server.passwords) == 3


# --- management ports ------------------------------------------------------------------------------

def test_exposed_agent_is_reported(user, monkeypatch):
    async def connection(host, port):
        if host != "192.168.50.11":
            raise ConnectionRefusedError
        return None, type("W", (), {"close": lambda self: None})()
    monkeypatch.setattr(security.asyncio, "open_connection", connection)
    monkeypatch.setattr(security, "get_endpoint_settings", lambda: {1: {"role": "NODE", "lan_ip": "192.168.50.11"}, 2: {"role": "NODE", "lan_ip": "192.168.50.12"}, 3: {"role": "CONTROL", "lan_ip": "192.168.50.11"}})
    found = client("adam").get("/api/system/exposed-ports").json()
    assert [(x["endpoint_id"], x["address"]) for x in found] == [(1, "192.168.50.11")]
