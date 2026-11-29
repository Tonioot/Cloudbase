"""Test setup.

Cloudbase modules read and write ~/.cloudbase (config, keys, database) as soon as
they are imported, so the home directory is pointed at a throwaway folder before
anything from backend/ is imported. Tests must never touch the real one.
"""
import atexit
import os
import shutil
import tempfile

_HOME = tempfile.mkdtemp(prefix="cloudbase-test-home-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
for _var in ("HOME", "USERPROFILE"):
    os.environ[_var] = _HOME
os.environ["CLOUDBASE_BUILDKIT"] = "0"  # tests never shell out to docker unless they opt in
# Nor do they ever ask anyone for a Git login: on a desktop the credential manager answers a request to a
# host with a sign-in window
os.environ["GIT_TERMINAL_PROMPT"] = "0"
os.environ["GCM_INTERACTIVE"] = "never"

import pytest  # noqa: E402


@pytest.fixture
def buildkit(monkeypatch):
    """Pretend BuildKit is (un)available, without running docker."""
    from containers import buildkit as docker_manager

    def _set(value: bool):
        monkeypatch.setattr(docker_manager, "_buildkit_available", value)
    return _set


@pytest.fixture(autouse=True)
def _no_real_firewall(monkeypatch):
    """Tests never call the root helpers: a start with hardening finds the firewall in place. test_server_safety.py
    tests the real check."""
    from containers import firewall
    monkeypatch.setattr(firewall, "ensure", lambda: None)


@pytest.fixture(autouse=True)
def _guard_home():
    """Fail loudly if a test ever resolves ~ to somewhere other than the sandbox."""
    assert os.path.expanduser("~") == _HOME
    yield


PASSWORD = "smoke-test-password"


@pytest.fixture(scope="session")
def client():
    """The whole app, started once with its lifespan, against the throwaway home directory."""
    from fastapi.testclient import TestClient
    from core import auth
    auth.save_hashed_password(auth.hash_password(PASSWORD))   # known credentials for the seeded admin
    import main
    with TestClient(main.app, base_url="http://localhost") as c:
        yield c


@pytest.fixture(scope="session")
def admin(client):
    """The same client, logged in as admin."""
    r = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client



@pytest.fixture(autouse=True)
def _no_git_host(monkeypatch):
    """A test that wants a repository's answer says what it is; none reaches a real Git host."""
    from apps import git
    from routers.applications import repo
    from workers import autodeploy

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to reach a Git host: patch apps.git._ls_remote (and the module that imports it)")
    for module in (git, repo):
        monkeypatch.setattr(module, "_ls_remote", refuse)
    monkeypatch.setattr(autodeploy, "_remote_head", refuse)
