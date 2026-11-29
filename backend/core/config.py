"""Load and expose Cloudbase configuration from config.yaml."""
import os
import yaml

from core import paths as _paths

_REPO_CONFIG_PATH = _paths.REPO_CONFIG_FILE
_USER_CONFIG_PATH = os.path.expanduser("~/.cloudbase/config.yaml")

# User config takes precedence over the repo default; if it doesn't exist yet
# we copy the repo config there on first load so it survives updates.
def _resolve_config_path() -> str:
    if os.path.exists(_USER_CONFIG_PATH):
        return _USER_CONFIG_PATH
    # Bootstrap: copy repo config to user directory so future saves go there.
    import shutil
    os.makedirs(os.path.dirname(_USER_CONFIG_PATH), exist_ok=True)
    if os.path.exists(_REPO_CONFIG_PATH):
        shutil.copy2(_REPO_CONFIG_PATH, _USER_CONFIG_PATH)
    return _USER_CONFIG_PATH

_CONFIG_PATH = _resolve_config_path()

_DEFAULTS = {
    "server": {
        "port": 7823,
    },
    "auth": {
        "token_expire_seconds": 3600,
    },
    "ports": {
        "instance_min": 8000,
        "instance_max": 17999,
        # The port a database publishes on its node's address on the node network, for apps on other nodes
        # (port = db_proxy_min + database id; the name is from when these were proxies).
        "db_proxy_min": 30000,
        "db_proxy_max": 30999,
        # Public database access on the primary: each database takes one free port from this range.
        "db_public_min": 31000,
        "db_public_max": 31999,
    },
    "limits": {
        "max_apps": 1000,
        "max_instances": 10000,
        "max_nodes": 100,
        "max_restarts_per_window": 5,
        "restart_window_seconds": 60,
        "static_site_mb": 1024,          # the largest a static site may be (apps/static_sites.py)
        "static_site_files": 50000,      # the most files a static site may have
    },
    # App output kept on each machine for searching (containers/output_log.py)
    "logs": {
        "retention_days": 14,
        "max_mb_per_app": 200,
    },
    # Private network between the primary and its nodes (WireGuard, see mesh/)
    "wireguard": {
        "enabled": True,
        "endpoint": "",          # public host name or IP of the primary that nodes connect to
        "port": 51820,
        "subnet": "10.77.0.0/16",
    },
    # Running apps of people you don't know (core/tenant.py). Off: everything as before.
    "tenant": {
        "enabled": False,
        "default_cpu_limit": 1.0,        # for an app or database that has no limit of its own
        "default_memory_limit_mb": 512,
        "pids_limit": 512,               # processes per container: a fork bomb stops there
        "runtime": "",                   # e.g. "runsc" (gVisor, scripts/setup-gvisor.sh); "" = Docker's own
        "sandbox_databases": False,      # the runtime for databases whose users are no administrator too (slower)
        "require_disk_limit": True,      # nothing starts on a server that cannot limit what a container writes
        "build_timeout_seconds": 1800,
        # What a container may write of its own (a ceiling, nothing is reserved). Only where Docker's folder is on XFS
        # with project quotas, as install.sh sets up a new node (containers/disk_area.py). 0 = off
        "container_disk_mb": 1024,
    },
    # Reservations (nodes/capacity.py): what a node may give out, and what everything on it is promised.
    "capacity": {
        "mode": "auto",                  # "on", "off", or "auto": on in tenant mode
        "reserve_cpu": 0.5,              # cores of every node kept for the system (Docker, gVisor, the agent)
        "reserve_memory_mb": 1024,       # memory of every node kept for the system
        "reserve_disk_gb": 10,           # disk of every node kept for the system and images
        "cpu_ratio": 2.0,                # CPU promised may be this many times the cores (memory: never more than there is)
        "deploy_room": True,             # keep room on every node to start one new instance next to the old during a deploy
    },
}


def _load() -> dict:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        # Merge with defaults so missing keys always have a value
        result = {section: dict(values) for section, values in _DEFAULTS.items()}
        for section, values in data.items():
            if isinstance(values, dict) and section in result:
                result[section] = {**result[section], **values}
            else:
                result[section] = values
        return result
    except FileNotFoundError:
        return {section: dict(values) for section, values in _DEFAULTS.items()}


_config = _load()


def get_auth(key: str):
    """Return an auth value from the config, e.g. get_auth('token_expire_seconds')."""
    default = _DEFAULTS["auth"].get(key)
    val = _config.get("auth", {}).get(key, default)
    if isinstance(default, int):
        return int(val)
    return val


def get_limit(key: str) -> int:
    """Return a limit value from the config, e.g. get_limit('max_apps')."""
    return int(_config.get("limits", {}).get(key, _DEFAULTS["limits"].get(key, 0)))


def get_port(key: str) -> int:
    """Return a port/range value from the config, e.g. get_port('instance_min')."""
    return int(_config.get("ports", {}).get(key, _DEFAULTS["ports"].get(key, 0)))


def get_logs() -> dict:
    """How long app output is kept, with defaults filled in."""
    merged = {**_DEFAULTS["logs"], **(_config.get("logs") or {})}
    return {k: int(merged[k]) for k in _DEFAULTS["logs"]}


def get_wireguard() -> dict:
    """The WireGuard settings, with defaults filled in."""
    return {**_DEFAULTS["wireguard"], **(_config.get("wireguard") or {})}


def get_tenant() -> dict:
    """The tenant settings, with defaults filled in."""
    return {**_DEFAULTS["tenant"], **(_config.get("tenant") or {})}


def get_capacity() -> dict:
    """The reservation settings, with defaults filled in."""
    return {**_DEFAULTS["capacity"], **(_config.get("capacity") or {})}


def get_server_port() -> int:
    """Return the main Cloudbase server port."""
    return int(_config.get("server", {}).get("port", _DEFAULTS["server"]["port"]))


def get_base_domain() -> str:
    """Return the base domain for auto-subdomains, or empty string if not configured."""
    return str(_config.get("server", {}).get("base_domain", "")).strip()


def get_base_ssl_cert() -> str:
    """Return the wildcard SSL cert path for app auto-subdomains, or ''."""
    return str(_config.get("server", {}).get("base_ssl_cert", "")).strip()


def get_base_ssl_key() -> str:
    """Return the wildcard SSL key path for app auto-subdomains, or ''."""
    return str(_config.get("server", {}).get("base_ssl_key", "")).strip()


def save_config_sections(sections: dict) -> None:
    """Update arbitrary config sections and reload. E.g. {'limits': {'max_apps': 500}}."""
    global _config
    try:
        try:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except FileNotFoundError:
            data = {}
        for section, values in sections.items():
            if isinstance(values, dict):
                data.setdefault(section, {}).update(values)
            else:
                data[section] = values
        with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    except Exception as e:
        raise RuntimeError(f"Failed to update config.yaml: {e}")
    _config = _load()


def validate() -> None:
    """Log warnings for any configuration problems detected at startup."""
    import logging
    log = logging.getLogger("cloudbase.config")

    inst_min = get_port("instance_min")
    inst_max = get_port("instance_max")
    max_inst = get_limit("max_instances")
    max_apps = get_limit("max_apps")

    inst_range = inst_max - inst_min + 1

    if inst_range < max_inst:
        log.warning(
            "CONFIG WARNING: instance port range %d–%d has only %d ports, "
            "but limits.max_instances is %d. "
            "Increase instance_max or reduce max_instances in config.yaml.",
            inst_min, inst_max, inst_range, max_inst,
        )
    elif inst_range < max_apps:
        log.warning(
            "CONFIG WARNING: instance port range %d–%d has only %d ports, "
            "but limits.max_apps is %d. Each app needs at least one port. "
            "Consider increasing instance_max in config.yaml.",
            inst_min, inst_max, inst_range, max_apps,
        )

    server_port = get_server_port()
    if inst_min <= server_port <= inst_max:
        log.warning(
            "CONFIG WARNING: server port %d falls inside the instance port range %d–%d. "
            "Change server.port in config.yaml to avoid conflicts.",
            server_port, inst_min, inst_max,
        )
