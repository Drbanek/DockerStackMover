"""Catalog of applications: one folder = one application (app.yml + compose.yml).

The basic catalog is a part of DSM (app/catalog_apps), others are GitHub repositories
with the same folders under catalog/. A template never runs anything by itself, it
only gives a Compose file and a list of variables to the ordinary deployment.
"""
import io
import tarfile
from pathlib import Path

import yaml

from .core import *
from .stacks import VARIABLE

BUILTIN = "dsm"
FOLDER = Path(__file__).parent / "catalog_apps"
CACHE_SECONDS = 1800
MAX_ARCHIVE = 20 * 1024 * 1024
MAX_FILE = 100 * 1024
MAX_APPS = 500
APP_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
VERSION = re.compile(r"\d+\.\d+\.\d+")
HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
AUTOMATIC = {"APP_VERSION", "APP_DOMAIN"}

with db() as _conn:
    _conn.execute("CREATE TABLE IF NOT EXISTS catalog_cache (repo TEXT PRIMARY KEY COLLATE NOCASE, apps_json TEXT NOT NULL, error TEXT, fetched_at TEXT NOT NULL)")


def _text(data, key, required=False, limit=1000):
    value = str(data.get(key) if data.get(key) is not None else "").strip()
    if required and not value:
        raise ValueError("chybí " + key)
    return value[:limit]


def _field(raw):
    if not isinstance(raw, dict) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(raw.get("name") or "")):
        raise ValueError("pole musí mít name velkými písmeny")
    name, kind = raw["name"], str(raw.get("type") or "text")
    if name in AUTOMATIC:
        raise ValueError("proměnnou " + name + " doplňuje DSM")
    if kind not in ("text", "secret", "select"):
        raise ValueError("pole " + name + " má neznámý typ " + kind)
    field = {"name": name, "type": kind, "label": _text(raw, "label") or name, "default": _text(raw, "default"), "required": raw.get("required", True) is not False}
    if kind == "select":
        if not isinstance(raw.get("options"), dict) or not raw["options"]:
            raise ValueError("pole " + name + " nemá options")
        field["options"] = {str(k): str(v) for k, v in raw["options"].items()}
        if field["default"] not in field["options"]:
            field["default"] = next(iter(field["options"]))
    if kind == "secret":
        field["length"] = max(16, min(128, int(raw.get("length") or 32)))
    if raw.get("pattern"):
        field["pattern"] = str(raw["pattern"])[:200]
        re.compile(field["pattern"])
    return field


def parse_app(app_id, description, compose):
    """Check a template completely, so that a broken one is refused before anyone installs it."""
    if not APP_ID.fullmatch(app_id):
        raise ValueError("název složky smí mít jen malá písmena, číslice a pomlčku")
    data = yaml.safe_load(description)
    if not isinstance(data, dict):
        raise ValueError("app.yml není platný popis aplikace")
    services = (yaml.safe_load(compose) or {}).get("services")
    result = {"id": app_id, "name": _text(data, "name", True, 80), "description": _text(data, "description", True, 300), "category": _text(data, "category", False, 60) or "Ostatní",
              "website": _text(data, "website"), "version": _text(data, "version", True), "notes": _text(data, "notes"), "service": _text(data, "service", True),
              "port": int(data.get("port") or 0), "domain": _text(data, "domain") or "optional", "one_major_at_a_time": bool(data.get("one_major_at_a_time")),
              "versions": [str(v) for v in data.get("versions") or []], "check": _text(data, "check") or "/", "check_text": _text(data, "check_text"),
              "fields": [_field(f) for f in data.get("fields") or []], "compose": compose}
    if not all(VERSION.fullmatch(v) for v in [result["version"], *result["versions"]]):
        raise ValueError("version musí mít tvar 1.2.3")
    if result["website"] and not re.fullmatch(r"https://\S+", result["website"]):
        raise ValueError("website musí začínat https://")
    if not isinstance(services, dict) or result["service"] not in services:
        raise ValueError("služba " + result["service"] + " v compose není")
    if not 1 <= result["port"] <= 65535:
        raise ValueError("chybí port")
    if result["domain"] not in ("required", "optional"):
        raise ValueError("domain smí být required nebo optional")
    used = {m[2] or m[5] for m in VARIABLE.finditer(compose) if not m[1]}
    names = [f["name"] for f in result["fields"]]
    if len(set(names)) != len(names):
        raise ValueError("pole je uvedené dvakrát")
    if used - set(names) - AUTOMATIC:
        raise ValueError("compose používá proměnné bez pole: " + ", ".join(sorted(used - set(names) - AUTOMATIC)))
    if "APP_VERSION" not in used:
        raise ValueError("image musí mít verzi ${APP_VERSION}")
    if "APP_DOMAIN" in used and result["domain"] != "required":
        raise ValueError("compose používá APP_DOMAIN, domain proto musí být required")
    return result


def parse_folder(files):
    """{application: {file name: text}} -> (applications, problems)"""
    apps, problems = [], []
    for app_id, content in sorted(files.items()):
        try:
            if set(content) != {"app.yml", "compose.yml"}:
                raise ValueError("složka musí mít app.yml a compose.yml")
            apps.append(parse_app(app_id, content["app.yml"], content["compose.yml"]))
        except (ValueError, TypeError, AttributeError, re.error, yaml.YAMLError) as exc:
            problems.append(app_id + ": " + " ".join(str(exc).split())[:300])
    return apps, problems


_builtin = None


def builtin_apps():
    global _builtin
    if _builtin is None:
        apps, problems = parse_folder({d.name: {f.name: f.read_text(encoding="utf-8") for f in d.iterdir()} for d in FOLDER.iterdir() if d.is_dir()})
        if problems:
            print("Katalog DSM:", "; ".join(problems))
        _builtin = apps
    return _builtin


def read_archive(data):
    """Pick only catalog/<application>/{app,compose}.yml; nothing is written to the disk."""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
        total = 0
        for member in archive:
            total += member.size
            if total > 10 * MAX_ARCHIVE:
                raise RuntimeError("Repozitář je pro katalog příliš velký")
            match = re.fullmatch(r"[^/]+/catalog/([^/]+)/(app|compose)\.yml", member.name)
            if not match or not member.isfile():
                continue
            if member.size > MAX_FILE:
                raise RuntimeError(match[1] + ": soubor je příliš velký")
            files.setdefault(match[1], {})[match[2] + ".yml"] = archive.extractfile(member).read().decode("utf-8", "replace")
            if len(files) > MAX_APPS:
                raise RuntimeError("Katalog má víc než " + str(MAX_APPS) + " aplikací")
    return files


async def remote_apps(repo, force=False):
    """Return (applications, error). After a failure the last known content stays available."""
    from .updates import github_archive
    with db() as conn:
        row = conn.execute("SELECT * FROM catalog_cache WHERE repo=?", (repo,)).fetchone()
    if row and not force and (datetime.now(timezone.utc) - datetime.fromisoformat(row["fetched_at"])).total_seconds() < CACHE_SECONDS:
        return json.loads(row["apps_json"]), row["error"]
    try:
        apps, problems = parse_folder(read_archive(await github_archive(repo, MAX_ARCHIVE)))
        error = "Přeskočeno: " + "; ".join(problems) if problems else None if apps else "V repozitáři není žádná aplikace ve složce catalog"
    except Exception as exc:
        apps, error = json.loads(row["apps_json"]) if row else [], "Katalog se nepodařilo načíst: " + (str(exc) or type(exc).__name__)
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO catalog_cache(repo,apps_json,error,fetched_at) VALUES(?,?,?,?)", (repo, json.dumps(apps), error, utcnow()))
    return apps, error


async def all_apps(force=False):
    from .updates import get_catalog_repos
    result, sources = [{**a, "source": BUILTIN} for a in builtin_apps()], []
    repos = get_catalog_repos()
    for repo, (apps, error) in zip(repos, await asyncio.gather(*(remote_apps(r, force) for r in repos))):
        result += [{**a, "source": repo} for a in apps]
        sources.append({"repo": repo, "count": len(apps), "error": error})
    return result, sources


async def find_app(source, app_id):
    from .updates import get_catalog_repos
    if source == BUILTIN:
        apps = builtin_apps()
    elif source in get_catalog_repos():
        apps, _ = await remote_apps(source)
    else:
        raise RuntimeError("Katalog " + str(source)[:100] + " už v DSM není")
    app_ = next((a for a in apps if a["id"] == app_id), None)
    if not app_:
        raise RuntimeError("Aplikace " + str(app_id)[:50] + " už v katalogu není")
    return app_


def next_version(app_, current):
    """Newest verified version that can be installed over the current one."""
    key = lambda v: tuple(int(x) for x in v.split("."))
    if not VERSION.fullmatch(current):
        return None
    newer = sorted((v for v in {app_["version"], *app_["versions"]} if key(v) > key(current)), key=key)
    if app_["one_major_at_a_time"] and newer:
        allowed = [v for v in newer if key(v)[0] <= key(current)[0] + 1]
        if not allowed:
            raise RuntimeError("Z verze " + current + " nejde přejít rovnou na " + newer[-1] + ", hlavní verze se nesmí přeskočit")
        newer = allowed
    return newer[-1] if newer else None


def build_env(app_, values, domain):
    """Variables of the new stack; empty secrets are generated."""
    env = [{"name": "APP_VERSION", "value": app_["version"]}]
    if domain:
        env.append({"name": "APP_DOMAIN", "value": domain})
    for field in app_["fields"]:
        value = str(values.get(field["name"]) or "").strip()
        if re.search(r"[\r\n\0]", value) or len(value) > 2000:
            raise ValueError(field["label"] + ": neplatná hodnota")
        if field["type"] == "secret" and not value:
            value = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789") for _ in range(field["length"]))
        value = value or field["default"]
        if field["required"] and not value:
            raise ValueError("Vyplň pole " + field["label"])
        if field["type"] == "select" and value not in field["options"]:
            raise ValueError(field["label"] + ": vyber jednu z možností")
        if value and field.get("pattern") and field["type"] != "secret" and not re.fullmatch(field["pattern"], value):
            raise ValueError(field["label"] + ": hodnota má nepovolený tvar")
        env.append({"name": field["name"], "value": value})
    return env
