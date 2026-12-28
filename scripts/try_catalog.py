"""Install every application of the catalog with Docker Compose and wait until it answers.

Usage: python scripts/try_catalog.py [application ...]
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

os.environ.setdefault("MOVER_DB_PATH", os.path.join(tempfile.mkdtemp(), "mover.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.catalog import build_env, builtin_apps  # noqa: E402

PORT, TIMEOUT = 18080, 420


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def answer(path):
    # The same headers Traefik sends.
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), headers={"Host": "app.example.com", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "app.example.com"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except OSError as e:
        return 0, str(e)


def try_app(app):
    with tempfile.TemporaryDirectory() as folder:
        def write(name, text):
            with open(os.path.join(folder, name), "w") as f:
                f.write(text)
        write("compose.yml", app["compose"])
        write("ports.yml", json.dumps({"services": {app["service"]: {"ports": ["127.0.0.1:%d:%d" % (PORT, app["port"])]}}}))
        write(".env", "\n".join(e["name"] + "=" + e["value"] for e in build_env(app, {}, "app.example.com")))
        compose = ["docker", "compose", "-p", "catalog-" + app["id"], "--project-directory", folder, "-f", folder + "/compose.yml", "-f", folder + "/ports.yml"]
        started = time.time()
        try:
            subprocess.run(compose + ["pull", "-q"], check=True)
            subprocess.run(compose + ["up", "-d", "--quiet-pull"], check=True)
            status, body = 0, ""
            while time.time() - started < TIMEOUT:
                status, body = answer(app["check"])
                if 200 <= status < 400 and app["check_text"] in body:
                    break
                time.sleep(3)
            else:
                raise RuntimeError("odpověď %s: %s" % (status, body[:300]))
            time.sleep(15)  # a container that keeps crashing shows up here
            for line in subprocess.run(compose + ["ps", "-a", "--format", "json"], check=True, capture_output=True, text=True).stdout.splitlines():
                c = json.loads(line)
                restarts = subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}}", c["ID"]], check=True, capture_output=True, text=True).stdout.strip()
                if c["State"] != "running" or c.get("Health") == "unhealthy" or restarts != "0":
                    raise RuntimeError("%s: %s %s, restartů %s" % (c["Service"], c["State"], c.get("Health") or "", restarts))
            print("OK   %-14s %s · HTTP %d · %d s" % (app["id"], app["version"], status, time.time() - started), flush=True)
            return True
        except (RuntimeError, subprocess.CalledProcessError) as e:
            print("CHYBA %s: %s" % (app["id"], e), flush=True)
            subprocess.run(compose + ["ps", "-a"]); subprocess.run(compose + ["logs", "--tail", "60"])
            return False
        finally:
            subprocess.run(compose + ["down", "-v", "--rmi", "all", "-t", "5"], capture_output=True)


if __name__ == "__main__":
    wanted = sys.argv[1:]
    failed = [a["id"] for a in builtin_apps() if (not wanted or a["id"] in wanted) and not try_app(a)]
    sys.exit("Neprošlo: " + ", ".join(failed) if failed else 0)
