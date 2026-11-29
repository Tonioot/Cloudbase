"""Tenant mode's last lines of defence: no start without the firewall or a disk limit, databases off private
addresses and in the sandbox when their users are administrators, and builds that can't fill the disk."""
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

from containers import firewall, hardening, sandbox_build
from core import config as _cfg, tenant

real_ensure = firewall.ensure          # taken before the tests replace it (conftest)
QUOTA = Path(__file__).resolve().parent.parent / "scripts" / "cloudbase-quota"


@pytest.fixture
def helpers(monkeypatch):
    done = []
    monkeypatch.setattr(firewall, "_good_until", 0.0)
    monkeypatch.setattr(firewall.helper, "isolate_apps", lambda: done.append("isolate"))
    monkeypatch.setattr(firewall.quota, "tenant_firewall", lambda on: done.append(f"tenant {on}"))
    monkeypatch.setattr(firewall.egress, "ensure", lambda: done.append("egress"))
    return done


def test_the_firewall_is_set_before_a_start_and_trusted_for_a_while(helpers):
    real_ensure()
    real_ensure()
    assert helpers == ["isolate", "tenant True", "egress"]


@pytest.mark.parametrize("broken", ["isolate_apps", "tenant_firewall", "ensure"])
def test_nothing_starts_when_a_part_of_the_firewall_fails(helpers, monkeypatch, broken):
    def fail(*_):
        raise RuntimeError("helper too old")
    owner = {"isolate_apps": firewall.helper, "tenant_firewall": firewall.quota, "ensure": firewall.egress}[broken]
    monkeypatch.setattr(owner, broken, fail)
    with pytest.raises(firewall.FirewallMissing):
        real_ensure()
    with pytest.raises(firewall.FirewallMissing):          # a failure is never trusted
        real_ensure()


def test_a_hardened_container_asks_the_firewall_first(monkeypatch):
    def fail():
        raise firewall.FirewallMissing("no rules")
    monkeypatch.setattr(hardening.firewall, "ensure", fail)
    kwargs = {}
    with pytest.raises(firewall.FirewallMissing):
        hardening.apply(kwargs, {"cap_add": []})
    assert kwargs == {}
    hardening.apply(kwargs, None)                          # without tenant mode nothing changes


@pytest.mark.parametrize("required", [True, False])
def test_a_server_without_disk_limits_starts_nothing_unless_that_is_accepted(monkeypatch, required):
    monkeypatch.setattr(hardening.disk_area, "limit_supported", lambda info: False)
    given = {"disk_mb": 1024, "require_disk_limit": required}
    if required:
        with pytest.raises(hardening.DiskLimitMissing):
            hardening.apply({}, given)
    else:
        kwargs = {}
        hardening.apply(kwargs, given)
        assert "storage_opt" not in kwargs


@pytest.mark.parametrize("engine,sandboxed", [("redis", True), ("valkey", True), ("mongodb", True),
                                              ("postgres", False), ("mysql", False), ("mariadb", False)])
def test_databases_whose_users_are_administrators_run_in_the_sandbox(monkeypatch, engine, sandboxed):
    settings = {**_cfg.get_tenant(), "enabled": True, "runtime": "runsc", "sandbox_databases": False}
    monkeypatch.setattr(_cfg, "get_tenant", lambda: settings)
    assert tenant.hardening(database=True, engine=engine)["runtime"] == ("runsc" if sandboxed else "")
    assert tenant.hardening()["require_disk_limit"] is True


class _Old:
    labels = {"cloudbase.engine": "redis"}                  # made with an older setup: due to be replaced
    attrs, status, id = {}, "running", "old"

    def __init__(self):
        self.removed = False

    def stop(self, timeout=None):
        pass

    def remove(self, **kwargs):
        self.removed = True


def _database(monkeypatch, old, initialized):
    from dbs import lifecycle
    monkeypatch.setattr(lifecycle, "_client", lambda: None)
    monkeypatch.setattr(lifecycle, "_ensure_disk", lambda spec: False)
    monkeypatch.setattr(lifecycle, "_get_container", lambda client, db_id: None if old.removed else old)
    monkeypatch.setattr(lifecycle, "publish_address", lambda: None)
    monkeypatch.setattr(lifecycle, "_volume_exists", lambda client, db_id: True)
    started = []

    def run(client, spec):
        hardening.apply({}, spec.get("hardening"))
        started.append(spec)
        return _Old()
    monkeypatch.setattr(lifecycle, "_run_container", run)
    monkeypatch.setattr(lifecycle, "_container_state", lambda c: "running")
    monkeypatch.setattr(hardening.disk_area, "limit_supported", lambda info: False)
    spec = {"database_id": 1, "engine": "redis", "version": "7.4", "initialized": initialized,
            "hardening": {"require_disk_limit": True, "disk_mb": 1024, "cap_add": []}}
    return lifecycle, spec, started


def test_a_database_that_ran_before_is_replaced_also_without_a_disk_limit(monkeypatch):
    old = _Old()
    lifecycle, spec, started = _database(monkeypatch, old, initialized=True)
    lifecycle.ensure_running(spec)
    assert old.removed and len(started) == 1


def test_a_database_is_not_removed_when_its_replacement_cannot_start(monkeypatch):
    old = _Old()
    lifecycle, spec, started = _database(monkeypatch, old, initialized=True)

    def broken():
        raise firewall.FirewallMissing("no rules")
    monkeypatch.setattr(hardening.firewall, "ensure", broken)
    for action in (lifecycle.ensure_running, lifecycle.recreate):
        with pytest.raises(firewall.FirewallMissing):
            action(spec)
    assert not old.removed and not started


def test_a_new_database_still_needs_the_disk_limit(monkeypatch):
    old = _Old()
    old.removed = True                                      # there is none yet
    lifecycle, spec, started = _database(monkeypatch, old, initialized=False)
    monkeypatch.setattr(lifecycle, "_volume_exists", lambda client, db_id: False)

    class Volumes:
        def create(self, *a, **k):
            pass
    monkeypatch.setattr(lifecycle, "_client", lambda: type("C", (), {"volumes": Volumes()})())
    with pytest.raises(hardening.DiskLimitMissing):
        lifecycle.ensure_running(spec)


@pytest.mark.parametrize("had_container", [True, False])
def test_an_app_that_runs_here_restarts_without_a_disk_limit_a_new_one_does_not(monkeypatch, had_container):
    import asyncio

    from containers import reconciler
    monkeypatch.setattr(hardening.disk_area, "limit_supported", lambda info: False)
    done = []
    monkeypatch.setattr(reconciler.pm, "stop_docker_instance", lambda *a: done.append("removed"))

    def start(app_id, instance_id, internal, external, env, options):
        hardening.apply({}, options.get("hardening"))
        done.append("started")
        return "new-container"
    monkeypatch.setattr(reconciler.pm, "start_docker_instance", start)

    class Machine(reconciler.Reconciler):
        def _network_ready(self):
            return True

        def _bind_host(self):
            return None

        async def _prepare(self, spec, progress):
            pass
    spec = {"app_id": 1, "external_port": 10000,
            "docker_options": {"hardening": {"require_disk_limit": True, "disk_mb": 1024, "cap_add": []}}}
    machine = Machine()
    asyncio.run(machine._start({"instance_id": 7, "spec_hash": "x", "spec": spec}, {"id": "old"} if had_container else None))
    if had_container:
        assert done == ["removed", "started"]
    else:
        assert done == [] and "cannot limit" in machine.observed[7]["error"]


def test_a_database_starts_nothing_towards_a_private_address():
    loader = importlib.machinery.SourceFileLoader("cloudbase_quota", str(QUOTA))
    quota = importlib.util.module_from_spec(importlib.util.spec_from_loader("cloudbase_quota", loader))
    loader.exec_module(quota)
    forward, _ = quota.tenant_rules()
    database = [r for r in forward if r[:2] == ["-i", "cbdb+"] and "--dport" not in r]
    assert database[0][-1] == "RETURN" and "ESTABLISHED,RELATED" in database[0]       # it answers who connects
    drops = database[1:]
    assert [r[r.index("-d") + 1] for r in drops] == list(quota.PRIVATE)
    assert all(r[2:5] == ["!", "-o", "cbdb+"] and r[-1] == "DROP" for r in drops)     # its own network stays


@pytest.mark.parametrize("free,why", [(50_000, None), (30_000, "more than 12 GB"), (1_000, "almost full")])
def test_a_build_that_fills_the_disk_is_stopped(monkeypatch, free, why):
    now = {"free": 50_000}
    monkeypatch.setattr(sandbox_build, "_free_mb", lambda paths: {"disk": now["free"]})
    guard = sandbox_build.DiskGuard(["/x"], stop=lambda: None)
    now["free"] = free
    guard.check()
    assert (guard.why is None) if why is None else (why in guard.why)
