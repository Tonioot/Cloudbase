import logging
import re
from typing import Optional
from dbs import engines as db_engines
from containers import hardening, naming, quota, stats_logs as containers_stats_logs
from dbs.docker import STOP_TIMEOUT_SECONDS, VolumeConflictError, VolumeMissingError, _client, _container_state, _get_container, _progress, _run_container, publish_address, published_binding, published_port, _volume_exists, container_name, volume_name

log = logging.getLogger("cloudbase.databases")


def ensure_running(spec: dict) -> dict:
    """Start the database, creating its container (and on first use its volume).

    Never initialises an empty database over a missing volume of a database that
    has been running before: that raises VolumeMissingError instead.
    """
    client = _client()
    db_id = int(spec["database_id"])
    if spec.get("initialized"):            # it ran before: an update or a restart never leaves it without a container
        spec = {**spec, "hardening": hardening.for_existing(spec.get("hardening"))}
    disk_ready = _ensure_disk(spec)

    container = _get_container(client, db_id)
    if container is not None and (_publishes_elsewhere(container, db_id, spec.get("node_port"))
                                  or _on_removed_network(container) or _outdated(container)):
        hardening.check(spec.get("hardening"))         # a replacement that cannot be made leaves this one as it is
    if container is not None and _publishes_elsewhere(container, db_id, spec.get("node_port")):
        log.info("[db] %s publishes on another address than this node's; replacing it (the data stays)", container_name(db_id))
        container.remove(force=True, v=True)
        container = None
    elif container is not None and _on_removed_network(container):
        log.info("[db] %s is set to a network that no longer exists; replacing it (the data stays)", container_name(db_id))
        container.remove(force=True, v=True)
        container = None
    elif container is not None and _outdated(container):
        log.info("[db] %s was made with an older setup; replacing it (the data stays)", container_name(db_id))
        try:
            container.stop(timeout=STOP_TIMEOUT_SECONDS)
        except Exception:
            pass
        container.remove(force=True, v=True)
        container = None
    if container is not None:
        if _container_state(container) == "stopped":
            container.start()
        return {"container_id": container.id, "state": _container_state(container)}

    token = spec.get("volume_token") or ""
    if not _volume_exists(client, db_id):
        # With a disk limit the data lives on the database's own disk, not in the volume: a lost volume is only a
        # lost pointer to it, and is made again.
        if spec.get("initialized") and not disk_ready:
            raise VolumeMissingError(
                f"Data volume {volume_name(db_id)} is missing on this node. "
                "Cloudbase does not create an empty database in its place; restore from a backup instead."
            )
        labels = {"cloudbase.database_id": str(db_id), "cloudbase.engine": spec["engine"],
                  "cloudbase.volume_token": token}
        if disk_ready:
            client.volumes.create(volume_name(db_id), driver="local", labels={**labels, "cloudbase.disk": "true"},
                                  driver_opts={"type": "none", "o": "bind", "device": quota.data_path(db_id)})
        else:
            client.volumes.create(volume_name(db_id), labels=labels)
        log.info("[db] Created volume %s%s", volume_name(db_id), " on its own disk" if disk_ready else "")
    elif not spec.get("initialized"):
        # A new database must start empty. A volume left by another (deleted) database
        # would bring its data and its old credentials along.
        labels = client.volumes.get(volume_name(db_id)).attrs.get("Labels") or {}
        if labels.get("cloudbase.volume_token") != token:
            raise VolumeConflictError(
                f"Data volume {volume_name(db_id)} already exists on this node and belongs to an earlier "
                f"database. Remove it (docker volume rm {volume_name(db_id)}) or keep it and delete this database."
            )

    try:
        container = _run_container(client, spec)
    finally:
        _progress.pop(db_id, None)
    log.info("[db] Started %s (%s %s)", container_name(db_id), spec["engine"], spec["version"])
    return {"container_id": container.id, "state": _container_state(container)}


def _ensure_disk(spec: dict) -> bool:
    """A database with a disk limit: its disk is there, mounted and at least as big as the limit. True when it has
    one. A new database gets a new disk; one that ran before and lost its disk does not (that would be an empty
    database in place of the real one)."""
    limit = spec.get("disk_limit_mb")
    if not limit:
        return False
    db_id = int(spec["database_id"])
    if quota.has_disk(db_id):
        if not quota.is_mounted(db_id):            # after a reboot without the boot unit, or by hand
            quota.mount_disk(db_id)
        if int(limit) > quota.image_size_mb(db_id):
            quota.grow_disk(db_id, int(limit))
            log.info("[db] Grew the disk of %s to %s MB", container_name(db_id), limit)
        return True
    if spec.get("initialized"):
        raise VolumeMissingError(
            f"The disk of this database ({quota.image_path(db_id)}) is missing on this node. "
            "Cloudbase does not create an empty database in its place; restore from a backup instead.")
    _progress[db_id] = f"Making its disk of {limit} MB"
    try:
        quota.create_disk(db_id, int(limit))
    finally:
        _progress.pop(db_id, None)
    log.info("[db] Made a disk of %s MB for %s", limit, container_name(db_id))
    return True


def _publishes_elsewhere(container, database_id: int, port: Optional[int] = None) -> bool:
    """Made before this node had its address on the node network, or for another one. Without an address now
    (the network is not up yet) the container is left as it is."""
    address = publish_address()
    if not address:
        return False
    binding = published_binding(container)
    if port is None:                    # without the spec only the address can be compared
        return binding is None or binding[0] != address
    return binding != (address, published_port(database_id, port))


def _outdated(container) -> bool:
    """Made before its engine's current setup, e.g. a PostgreSQL whose app user is still the superuser
    (engines.PG_ROLES_SCRIPT): replaced once, the data stays."""
    labels = container.labels or {}
    return labels.get("cloudbase.setup", "") != db_engines.setup_version(labels.get("cloudbase.engine", ""))


def _on_removed_network(container) -> bool:
    """Made by a version that had one shared network. The database was moved to its own network, but the container
    is still set to start on the shared one, which has been removed since: starting or restarting it fails
    ("network cloudbase not found"), also when the server boots."""
    mode = ((container.attrs.get("HostConfig") or {}).get("NetworkMode") or "")
    return mode == naming.LEGACY_NETWORK


def recreate(spec: dict) -> dict:
    """Replace the container (e.g. after changing limits). The volume is kept."""
    client = _client()
    container = _get_container(client, int(spec["database_id"]))
    if container is not None:
        hardening.check(hardening.for_existing(spec.get("hardening")))
        try:
            container.stop(timeout=STOP_TIMEOUT_SECONDS)
        except Exception:
            pass
        # v=True also drops anonymous volumes the image declares (e.g. MongoDB's
        # /data/configdb); the named data volume is never touched by it.
        container.remove(force=True, v=True)
    return ensure_running(spec)


def stop(database_id: int) -> dict:
    client = _client()
    container = _get_container(client, database_id)
    if container is not None and _container_state(container) != "stopped":
        container.stop(timeout=STOP_TIMEOUT_SECONDS)
    return {"state": "stopped" if container is not None else "missing"}


def restart(spec: dict) -> dict:
    client = _client()
    container = _get_container(client, int(spec["database_id"]))
    if (container is None or _publishes_elsewhere(container, int(spec["database_id"]), spec.get("node_port"))
            or _on_removed_network(container) or _outdated(container)):
        return ensure_running(spec)       # replaces a container that publishes on the wrong address or cannot start
    container.restart(timeout=STOP_TIMEOUT_SECONDS)
    return {"container_id": container.id, "state": _container_state(container)}


def remove(database_id: int, keep_volume: bool = True) -> dict:
    import docker  # type: ignore
    client = _client()
    container = _get_container(client, database_id)
    if container is not None:
        try:
            container.stop(timeout=STOP_TIMEOUT_SECONDS)
        except Exception:
            pass
        # v=True also drops anonymous volumes the image declares (e.g. MongoDB's
        # /data/configdb); the named data volume is never touched by it.
        container.remove(force=True, v=True)
    volume_removed = False
    if not keep_volume:
        try:
            client.volumes.get(volume_name(database_id)).remove(force=True)
            volume_removed = True
        except docker.errors.NotFound:
            pass
        if quota.has_disk(database_id):         # the volume only pointed at it: the data is on the disk
            quota.remove_disk(database_id)
            volume_removed = True
    log.info("[db] Removed %s (volume %s)", container_name(database_id), "removed" if volume_removed else "kept")
    return {"ok": True, "volume_removed": volume_removed}


def states(database_ids: list[int]) -> dict[str, dict]:
    """{id: {state, volume}} where state is running|starting|unhealthy|restarting|stopped|missing."""
    client = _client()
    out: dict[str, dict] = {}
    for db_id in database_ids:
        container = _get_container(client, int(db_id))
        state = _container_state(container) if container is not None else "missing"
        out[str(db_id)] = {"state": state, "volume": _volume_exists(client, int(db_id)),
                           # False: it publishes its port somewhere else than where this node's address is now
                           "published": container is None or not _publishes_elsewhere(container, int(db_id)),
                           # True: made with an older setup of its engine (replaced by the next ensure)
                           "outdated": container is not None and _outdated(container)}
    return out


def report_all(with_stats: bool, with_disk: bool) -> dict[str, dict]:
    """{id: {state, volume, stats?}} for every database whose container or data volume is on this machine.
    What a node reports on its own (agent/report.py); a database missing from it has neither."""
    client = _client()
    ids = {int(m.group(1)) for c in client.containers.list(all=True, filters={"name": "cloudbase-db-"})
           if (m := re.match(r"^cloudbase-db-(\d+)$", c.name))}
    ids |= {int(m.group(1)) for v in client.volumes.list(filters={"name": "cloudbase-db-"})
            if (m := re.match(r"^cloudbase-db-(\d+)-data$", v.name))}
    out = states(sorted(ids))
    for db_id, info in out.items() if with_stats else ():
        if info["state"] not in ("running", "starting", "unhealthy"):
            continue
        data_dir = None
        if with_disk:
            container = _get_container(client, int(db_id))
            labels = (container.labels or {}) if container is not None else {}
            try:
                data_dir = db_engines.get_engine(labels.get("cloudbase.engine", "")).data_dir(labels.get("cloudbase.version", ""))
            except Exception:
                data_dir = None
        try:
            info["stats"] = stats(int(db_id), data_dir) or {}
        except Exception:
            info["stats"] = {}
    return out


def container_address(database_id: int) -> tuple[str, int]:
    """IP on its own network and port of a running database container."""
    client = _client()
    container = _get_container(client, database_id)
    if container is None:
        raise RuntimeError(f"Database container {container_name(database_id)} does not exist on this node")
    container.reload()
    networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
    ip = (networks.get(naming.database_network_name(database_id)) or next(iter(networks.values()), {})).get("IPAddress")
    if not ip:
        raise RuntimeError(f"{container_name(database_id)} is not running")
    engine = db_engines.get_engine(container.labels.get("cloudbase.engine", ""))
    return ip, engine.port


def stats(database_id: int, data_dir: Optional[str] = None) -> dict:
    data = containers_stats_logs.get_container_stats_by_name(container_name(database_id))
    usage = quota.disk_usage(database_id) if data else None
    if usage:                                   # its own disk: how big, and how full (cheap, unlike du)
        data.update(usage)
    if data and data_dir:
        try:
            client = _client()
            container = _get_container(client, database_id)
            result = container.exec_run(["du", "-sk", data_dir]) if container is not None else None
            if result is not None and result.exit_code == 0:
                data["disk_mb"] = round(int(result.output.split()[0]) / 1024, 1)
        except Exception:
            log.debug("[db] du failed for %s", container_name(database_id), exc_info=True)
    return data


def stats_many(items: list[dict]) -> dict[str, dict]:
    """Stats for several databases: items are {database_id, data_dir or None}.
    Measuring the data size (du) is slower, so callers ask for it only now and then."""
    out: dict[str, dict] = {}
    for item in items:
        try:
            data = stats(int(item["database_id"]), item.get("data_dir"))
        except Exception:
            data = {}
        if data:
            out[str(item["database_id"])] = data
    return out


def logs(database_id: int, lines: int = 300) -> list[str]:
    return containers_stats_logs.get_recent_container_logs_by_name(container_name(database_id), lines)
