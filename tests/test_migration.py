import asyncio
import json

import pytest
from fastapi import HTTPException

from app import core
from app.dns_cutover import plan_dns_cutover
from app.routes import capacity, migration, operations, settings

DOMAINS = [{"host": "shop.example.cz"}]


def step(job, name):
    return next((s for s in job["steps"] if s["name"] == name), None)


def locked():
    with core.db() as conn:
        return conn.execute("SELECT COUNT(*) FROM migration_locks").fetchone()[0]


def admin():
    core.sessions["s"] = {"user": "admin", "csrf": "c"}
    if core.setup_required():
        core.create_admin("admin", "long-password")
    return core.sessions["s"]


def assert_source_restored(world):
    assert world.stacks[10]["Status"] == 1
    assert all(c["State"] == "running" for c in world.project(1))
    assert world.records["3"]["content"] == "proxy1.example.cz"
    assert not locked()


def assert_target_clean(world):
    assert not [s for s in world.stacks.values() if s["EndpointId"] == 2]
    assert not world.containers[2] and not world.volumes[2]


# --- DNS ------------------------------------------------------------------

def test_cname_is_switched_and_rolled_back(world, migrate):
    with core.db() as conn:
        conn.execute("INSERT INTO managed_dns_records(stack_name,route_id,host,zone,provider_record_id,record_type,expected_content,created_at)"
                     " VALUES('shop',1,'shop.example.cz','example.cz','3','CNAME','proxy1.example.cz','x')")
    expected = lambda: core.db().execute("SELECT expected_content FROM managed_dns_records").fetchone()[0]
    job = migrate()
    assert job["status"] == "success", job["error"]
    assert world.records["3"]["content"] == expected() == "proxy2.example.cz"
    asyncio.run(capacity.rollback_migration(job["id"], admin()))
    assert expected() == "proxy1.example.cz"
    assert_source_restored(world); assert_target_clean(world)


def test_confirm_keeps_new_dns_and_removes_source(world, migrate):
    job = migrate()
    asyncio.run(capacity.confirm_migration(job["id"], admin()))
    assert world.records["3"]["content"] == "proxy2.example.cz"
    assert 10 not in world.stacks and not locked()


def test_a_record_still_works(world, migrate):
    world.records["3"].update(type="A", content="1.1.1.10")
    assert migrate()["status"] == "success"
    assert world.records["3"]["content"] == "2.2.2.20"


@pytest.mark.parametrize("change, message", [
    (lambda r: r.pop("3"), "není záznam A ani CNAME"),
    (lambda r: r.pop("2"), "chybí A záznam na 2.2.2.20"),
    (lambda r: r["3"].update(content="elsewhere.example.cz"), "není PROXY zdrojové lokality"),
    (lambda r: r["3"].update(type="A", content="9.9.9.9"), "očekáváno 1.1.1.10"),
    (lambda r: r.update({"9": {"name": "shop.example.cz", "type": "AAAA", "content": "::1", "ttl": 60}}), "není jednoznačné"),
])
def test_dns_problem_stops_migration_before_source_is_touched(world, migrate, change, message):
    change(world.records)
    job = migrate()
    assert job["status"] == "failed" and message in job["error"]
    assert not any(c.endswith("/stop") for c in world.calls)
    assert not locked()


def test_relative_record_name_and_legacy_anchor(world):
    world.records["3"].update(name="shop", content="old-proxy.example.cz")
    world.records["4"] = {"name": "old-proxy.example.cz", "type": "A", "content": "1.1.1.10", "ttl": 60}
    plan = asyncio.run(plan_dns_cutover(DOMAINS, 1, 2))
    assert plan["changes"][0]["new_content"] == "proxy2.example.cz"


def test_no_cutover_for_shared_public_ip(world):
    core.save_endpoint_setting(2, True, "10.200.2.11", "DC2", "1.1.1.10", role="NODE", lan_ip="192.168.2.11")
    assert asyncio.run(plan_dns_cutover(DOMAINS, 1, 2))["needed"] is False


def test_preflight_reports_dns(world, monkeypatch):
    async def ready(*_): return {"ready": True, "data_disk": {"free": 1}}
    monkeypatch.setattr(operations, "node_readiness", ready); monkeypatch.setattr(operations, "node_capacity", ready)
    result = asyncio.run(operations._stack_preflight(10, 2))
    assert result["ready"], result["checks"]
    del world.records["2"]
    result = asyncio.run(operations._stack_preflight(10, 2))
    assert not result["ready"]
    assert [c["name"] for c in result["checks"] if not c["ok"]] == ["dns_cutover"]


# --- cleanup after a failure ----------------------------------------------

def test_failed_create_cleans_target_and_can_be_repeated(world, migrate):
    world.fail["POST /api/stacks/create"] = (500, "boom")
    job = migrate()
    assert job["status"] == "failed" and "boom" in job["error"]
    assert_source_restored(world); assert_target_clean(world)
    world.fail.clear()
    assert migrate()["status"] == "success"


def test_failed_health_removes_target(world, migrate, monkeypatch):
    original = migration.wait_stack_deployed

    async def unhealthy(stack_id):
        await original(stack_id)
        for c in world.project(2):
            c["Status"] = "Up (unhealthy)"
    monkeypatch.setattr(migration, "wait_stack_deployed", unhealthy)
    job = migrate()
    assert "unhealthy" in job["error"] and step(job, "Vyčištění cíle")["state"] == "ok"
    assert_source_restored(world); assert_target_clean(world)


def test_volumes_kept_when_dns_already_switched(world, migrate, monkeypatch):
    async def broken(*_a, **_k): raise RuntimeError("SSL timeout")
    monkeypatch.setattr(migration, "verify_stack_proxy_tls", broken)
    job = migrate()
    assert_source_restored(world)
    assert not world.project(2) and world.volumes[2] == {"shop_data"}
    assert "shop_data" in step(job, "Vyčištění cíle")["message"]


def test_target_kept_when_source_cannot_start(world, migrate, monkeypatch):
    async def broken(*_a, **_k): raise RuntimeError("SSL timeout")
    monkeypatch.setattr(migration, "verify_stack_proxy_tls", broken)
    world.fail["POST /api/stacks/10/start"] = (500, "down")
    job = migrate()
    assert job["status"] == "failed" and world.project(2)
    assert world.records["3"]["content"] == "proxy2.example.cz"
    assert step(job, "Vyčištění cíle")["state"] == "skipped"


def test_target_kept_when_dns_cannot_be_restored(world, migrate, monkeypatch):
    async def broken(*_a, **_k):
        world.fail["POST .*/dns-records/3"] = (500, "api down"); raise RuntimeError("SSL timeout")
    monkeypatch.setattr(migration, "verify_stack_proxy_tls", broken)
    job = migrate()
    assert world.stacks[10]["Status"] == 1 and world.project(2)
    assert step(job, "Rollback zdroje")["state"] == "error"


def test_foreign_containers_on_target_are_never_touched(world, migrate):
    world.add(2, "shop-web-1", "shop")
    assert "zůstaly kontejnery" in migrate()["error"]
    assert len(world.project(2)) == 1


def test_inactive_source_is_not_started(world, migrate):
    world.stacks[10]["Status"] = 2
    world.fail["POST /api/stacks/10/stop"] = (400, "already inactive")
    assert migrate()["status"] == "failed"
    assert world.stacks[10]["Status"] == 2


# --- DSM restart ----------------------------------------------------------

@pytest.mark.parametrize("where", ["volume_size_mb", "copy_volume", "create_target_stack", "sync_stack_proxy", "verify_stack_proxy_tls"])
def test_restart_during_migration_is_undone(world, monkeypatch, restart, where):
    """CancelledError at any point is what a killed DSM leaves behind."""
    real = getattr(migration, where)

    async def killed(*args, **kwargs):
        if where == "create_target_stack":
            await real(*args, **kwargs)
        raise asyncio.CancelledError
    monkeypatch.setattr(migration, where, killed)

    async def go():
        job = core.new_job(10, 2)
        with pytest.raises(asyncio.CancelledError):
            await migration.migration_worker(job)
        return job["id"]
    job_id = asyncio.run(go())
    world.add(2, "dsm-recv-abc", volumes=["shop_data"])
    world.add(2, "dsm-recv-other", volumes=["other"])
    assert world.stacks[10]["Status"] == 2 and locked()
    restart()
    job = core.load_job(job_id)
    assert job["status"] == "failed" and "restartoval" in job["error"]
    assert_source_restored(world)
    assert [c["Names"][0] for c in world.containers[2].values()] == ["/dsm-recv-other"]
    assert not [s for s in world.stacks.values() if s["EndpointId"] == 2]
    if where != "verify_stack_proxy_tls":
        assert not world.volumes[2]
    if where == "copy_volume":
        assert world.volumes[1] == {"shop_data"}  # incomplete snapshot removed


def test_restart_with_job_from_older_version(world, restart):
    job = core.new_job(10, 2); job["status"] = "running"
    core.job_step(job, "Zastavení zdroje", "ok"); job["context"] = None; core.persist_job(job)
    restart()
    loaded = core.load_job(job["id"])
    assert loaded["status"] == "failed" and "Zkontroluj ručně" in loaded["error"] and not locked()
    assert not world.calls


def test_finished_migration_survives_restart(world, migrate, restart):
    job = migrate(); restart()
    assert core.load_job(job["id"])["status"] == "success" and locked()


def test_startup_hook_runs_recovery(world):
    from fastapi.testclient import TestClient
    job = core.new_job(10, 2); core.migration_jobs.clear()
    with TestClient(core.app) as client:
        assert client.get("/health").status_code == 200
    assert core.load_job(job["id"])["status"] in ("rollback", "failed")


def test_update_refused_during_migration(world):
    core.new_job(10, 2)
    with pytest.raises(HTTPException) as err:
        asyncio.run(settings.update_dsm(admin()))
    assert err.value.status_code == 409 and "migrace" in err.value.detail


def test_backup_refused_during_migration(world):
    core.new_job(10, 2)
    with pytest.raises(HTTPException) as err:
        asyncio.run(operations.create_stack_backup(10, admin()))
    assert err.value.status_code == 409
    assert world.stacks[10]["Status"] == 1


def test_background_deploy_error_fails_migration_with_reason(world, migrate):
    world.deploy_error = "nginx"
    job = migrate()
    assert job["status"] == "failed" and "pull access denied" in job["error"]
    world.volumes[2].discard("shop_new")
    assert_source_restored(world); assert_target_clean(world)


def test_partially_stopped_stack_is_started_again(world):
    from app import recovery
    [container] = world.project(1)
    container["State"] = "exited"
    asyncio.run(recovery.ensure_stack_running({"stack_id": 10, "stack_name": "shop", "source_id": 1, "source_running": [container["Id"]]}))
    assert container["State"] == "running"
