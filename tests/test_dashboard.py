import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import core
from app.routes import capacity

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


@pytest.fixture
def api(world):
    if core.setup_required():
        core.create_admin("admin", "long-password")
    core.sessions["dash"] = {"user": "admin", "csrf": "c"}
    capacity._disk_usage.clear(); capacity._cluster.update(at=None, data=None)
    return TestClient(core.app, cookies={core.SESSION_COOKIE: "dash"})


def cluster(api, refresh=1):
    r = api.get("/api/cluster?refresh=%d" % refresh); assert r.status_code == 200, r.text
    return r.json()


def test_cluster_counts_containers_and_problems(world, api):
    world.add(1, "shop-job-1", "shop", state="exited")
    [stack] = cluster(api)["stacks"]
    assert (stack["running"], stack["containers"], stack["problems"], stack["size_bytes"]) == (1, 1, [], 1500)
    world.project(1)[0]["Status"] = "Up 5 minutes (unhealthy)"
    [stack] = cluster(api)["stacks"]
    assert stack["problems"] == ["shop-web-1 · Up 5 minutes (unhealthy)"]


def test_stopped_stack_is_not_a_problem(world, api):
    world.stacks[10]["Status"] = 2
    world.project(1)[0].update(State="exited", Status="Exited (137)")
    assert cluster(api)["stacks"][0]["problems"] == []


def test_refresh_is_shared_and_disk_usage_cached(world, api):
    count = lambda part: sum(part in c for c in world.calls)
    first = cluster(api, 0); assert cluster(api, 0) == first
    assert count("/system/df") == 2 and count("/stats") == 1
    cluster(api)
    assert count("/system/df") == 2 and count("/stats") == 2, "measuring volumes again would load the NODE"


def test_unreachable_node_does_not_hide_the_other(world, api):
    world.fail["GET /api/endpoints/2/docker/info"] = (502, "timeout")
    nodes = {n["id"]: n for n in cluster(api)["nodes"]}
    assert "timeout" in nodes[2]["error"] and "error" not in nodes[1]


def test_disk_usage_failure_is_not_a_stack_problem(world, api):
    world.fail["system/df"] = (500, "busy")
    [stack] = cluster(api)["stacks"]
    assert "error" not in stack and not stack["problems"]


def test_every_tab_has_a_panel_and_every_script_id_exists():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    nav = (STATIC / "nav.js").read_text(encoding="utf-8")
    panels = set(re.findall(r'data-panel="([^"]+)"', html))
    wanted, page = set(), None
    for line in nav[:nav.index("let navView")].splitlines():
        if m := re.match(r' \{id:"(\w+)"', line):
            page = "stack" if "STACK_TABS" in nav[:nav.index(line)].rsplit("const ", 1)[-1] else m[1]
            if page == "stack":
                wanted.add("stack/" + m[1])
        elif m := re.match(r'  \{id:"(\w+)"', line):
            wanted.add(page + "/" + m[1])
    assert wanted == panels
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    for handler in set(re.findall(r'on(?:click|change|input)="(\w+)\(', html)):
        assert any(re.search(r"function " + handler + r"\(", f.read_text(encoding="utf-8")) for f in STATIC.glob("*.js")) or "function " + handler in html, handler
