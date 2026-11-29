"""Building an image inside the gVisor sandbox (tenant mode).

`docker build` runs every step on this machine's own kernel. A stranger's build runs a builder of its own instead: a
BuildKit container with the sandbox runtime, which builds and hands the result back as an image archive. One builder
per build, gone afterwards; its cache is a volume of the app's own, so apps share nothing.

* The capabilities the builder gets exist inside the sandbox only. They are never given without the sandbox runtime.
* It runs on Docker's default bridge, where the tenant firewall keeps builds off private addresses
  (scripts/cloudbase-quota).
* The archive it hands back is not loaded as it is: whoever controls a build controls what comes out of it, also the
  names of the images in it. Only the blobs are taken, each checked against its digest, and the archive that is
  loaded is written here, with this app's name (rewrap).
"""
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
from collections import deque

import psutil

from containers import disk_area, sandbox_dns
from containers.buildkit import _BUILD_SECRET_ID, PROTECTED_ENV

log = logging.getLogger("cloudbase.docker")

BUILDER_IMAGE = "moby/buildkit:v0.25.1"
SANDBOX_RUNTIME = "runsc"
OVERHEAD_MB = 384            # the builder itself, on top of what the build may use
CACHE_KEEP_MB = 4096         # what an app's build cache may keep
DISK_MAX_MB = 12 * 1024      # a build that takes more disk than this is stopped
DISK_RESERVE_MB = 2 * 1024   # and every build is when less than this is left
DISK_CHECK_SECONDS = 2
MAX_METADATA = 16 * 1024 * 1024

_BLOB = re.compile(r"blobs/sha256/([0-9a-f]{64})")
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")

# What runs in the builder. The build args come in as environment variables of the builder, named in CB_ARGS, so their
# values are on no command line of this machine; labels likewise.
SCRIPT = r"""
set -eu
# A cache that grew too big starts again (pruning it piece by piece also threw away what the next build needs)
if [ "$(du -sm /var/lib/buildkit 2>/dev/null | cut -f1)" -gt KEEP_MB ]; then rm -rf /var/lib/buildkit/* || true; fi
set -- build --progress=plain --frontend dockerfile.v0 --local context=/cb/context --local dockerfile=/cb/context \
    --output type=oci,dest=/cb/out/image.tar,compression=uncompressed
for name in ${CB_ARGS:-}; do eval "value=\${$name}"; set -- "$@" --opt "build-arg:$name=$value"; done
i=0
while [ "$i" -lt "${CB_LABELS:-0}" ]; do eval "value=\$CB_LABEL_$i"; set -- "$@" --opt "label:$value"; i=$((i + 1)); done
if [ -f /cb/secret/env ]; then set -- "$@" --secret id=SECRET_ID,src=/cb/secret/env; fi
exec buildctl-daemonless.sh "$@"
""".replace("SECRET_ID", _BUILD_SECRET_ID).replace("KEEP_MB", str(CACHE_KEEP_MB))


class UnsafeArchive(RuntimeError):
    pass


class DiskFull(RuntimeError):
    pass


def _free_mb(paths) -> dict:
    """Free space of the file systems these paths are on."""
    found = {}
    for path in paths:
        try:
            usage = psutil.disk_usage(path)
            found[usage.total] = usage.free // (1024 * 1024)      # by size: two paths on one disk count once
        except OSError:
            pass
    return found


class DiskGuard:
    """Stops a build that fills the disk: what it writes (its cache volume, its result) has no limit of its own."""

    def __init__(self, paths, stop):
        self.paths, self.stop, self.why = paths, stop, None
        self.start = _free_mb(paths)
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def check(self) -> None:
        now = _free_mb(self.paths)
        used = sum(max(0, self.start[k] - free) for k, free in now.items() if k in self.start)
        if any(free < DISK_RESERVE_MB and free < self.start.get(k, free) for k, free in now.items()):
            self.why = "The disk of the server is almost full, so the build was stopped"
        elif used > DISK_MAX_MB:
            self.why = f"The build used more than {DISK_MAX_MB // 1024} GB of disk space and was stopped"

    def _watch(self) -> None:
        while not self._done.wait(DISK_CHECK_SECONDS):
            self.check()
            if self.why:
                self.stop()
                return

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._done.set()


def cache_volume(app_id: int) -> str:
    return f"cloudbase-buildcache-app-{app_id}"


def builder_name(app_id: int) -> str:
    return f"cloudbase-build-app-{app_id}"


def command(app_id: int, context: str, out_dir: str, secret_dir: str | None, resolv: str, arg_names: list[str],
            labels: int, limits: dict | None, runtime: str) -> list[str]:
    """The `docker run` of one build."""
    if runtime != SANDBOX_RUNTIME:        # the rights below are only harmless inside the sandbox
        raise RuntimeError(f"Builds can only be sandboxed with gVisor ({SANDBOX_RUNTIME}), not with '{runtime}'")
    cmd = ["docker", "run", "--rm", "--name", builder_name(app_id), "--runtime", runtime, "--network", "bridge",
           "--cap-add", "ALL", "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined",
           "--security-opt", "systempaths=unconfined", "--label", "cloudbase.managed=true",
           "--mount", f"type=volume,source={cache_volume(app_id)},target=/var/lib/buildkit",
           "--mount", f"type=bind,source={context},target=/cb/context,readonly",
           "--mount", f"type=bind,source={out_dir},target=/cb/out",
           "--mount", f"type=bind,source={resolv},target=/etc/resolv.conf,readonly",
           "--env", "BUILDKITD_FLAGS=--oci-worker-net=host"]
    if secret_dir:
        cmd += ["--mount", f"type=bind,source={secret_dir},target=/cb/secret,readonly"]
    memory = (limits or {}).get("memory_mb")
    if memory:
        total = int(memory) + OVERHEAD_MB
        cmd += ["--memory", f"{total}m", "--memory-swap", f"{total + int(memory)}m"]
    if (limits or {}).get("cpu"):
        cmd += ["--cpus", str(float(limits["cpu"]))]
    if arg_names:
        cmd += ["--env", "CB_ARGS=" + " ".join(arg_names)]
        for name in arg_names:
            cmd += ["--env", name]                 # the value comes from the docker CLI's environment
    if labels:
        cmd += ["--env", f"CB_LABELS={labels}"]
        for i in range(labels):
            cmd += ["--env", f"CB_LABEL_{i}"]
    return cmd + ["--entrypoint", "sh", BUILDER_IMAGE, "-c", SCRIPT]


def _json_member(archive: tarfile.TarFile, member) -> dict:
    if member is None or not member.isfile() or member.size > MAX_METADATA:
        raise UnsafeArchive("the build handed back an archive without its description")
    try:
        value = json.loads(archive.extractfile(member).read())
    except ValueError:
        raise UnsafeArchive("the build handed back a description that cannot be read") from None
    if not isinstance(value, dict):
        raise UnsafeArchive("the build handed back a description that cannot be read")
    return value


def rewrap(source: str, dest: str, image: str) -> None:
    """Write to `dest` an image archive with exactly one image, called `image`, from the one the builder handed back."""
    with tarfile.open(source, "r:") as archive:
        members: dict[str, tarfile.TarInfo] = {}
        for member in archive:
            if member.name in members:
                raise UnsafeArchive("the build handed back a file twice")
            members[member.name] = member
        index = _json_member(archive, members.get("index.json"))
        described = index.get("manifests")
        if not isinstance(described, list) or len(described) != 1 or not isinstance(described[0], dict) \
                or described[0].get("mediaType") not in MANIFEST_TYPES:
            raise UnsafeArchive("the build must hand back exactly one image")

        def blob(descriptor) -> tuple[str, tarfile.TarInfo]:
            digest = _DIGEST.fullmatch(str((descriptor or {}).get("digest")) if isinstance(descriptor, dict) else "")
            member = members.get(f"blobs/sha256/{digest.group(1)}") if digest else None
            if member is None or not member.isfile():
                raise UnsafeArchive("the image refers to a part the build did not hand back")
            return digest.group(1), member

        wanted: dict[str, tarfile.TarInfo] = {}
        manifest_digest, manifest_member = blob(described[0])
        manifest = _json_member(archive, manifest_member)
        wanted[manifest_digest] = manifest_member
        config_digest, wanted_config = blob(manifest.get("config"))
        wanted[config_digest] = wanted_config
        layers = []
        for layer in manifest.get("layers") or []:
            digest, member = blob(layer)
            wanted[digest] = member
            layers.append(digest)

        for digest, member in wanted.items():
            check, stream = hashlib.sha256(), archive.extractfile(member)
            while chunk := stream.read(1 << 20):
                check.update(chunk)
            if check.hexdigest() != digest:
                raise UnsafeArchive("a part of the image is not what its name says")

        name = image if ":" in image.rsplit("/", 1)[-1] else image + ":latest"
        descriptor = {k: described[0][k] for k in ("mediaType", "digest", "size", "platform") if k in described[0]}
        descriptor["annotations"] = {"io.containerd.image.name": f"docker.io/{name}",
                                     "org.opencontainers.image.ref.name": name.rsplit(":", 1)[1]}
        files = {
            "oci-layout": {"imageLayoutVersion": "1.0.0"},
            "index.json": {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                           "manifests": [descriptor]},
            "manifest.json": [{"Config": f"blobs/sha256/{config_digest}", "RepoTags": [name],
                               "Layers": [f"blobs/sha256/{d}" for d in layers]}],      # for Docker's older image store
        }
        with tarfile.open(dest, "w:") as out:
            for filename, content in files.items():
                data = json.dumps(content).encode()
                info = tarfile.TarInfo(filename)
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
            for digest, member in wanted.items():
                info = tarfile.TarInfo(f"blobs/sha256/{digest}")
                info.size = member.size
                out.addfile(info, archive.extractfile(member))


def _stop(app_id: int) -> None:
    subprocess.run(["docker", "rm", "-f", builder_name(app_id)], capture_output=True)


def _have_builder(app_id: int, push_line_fn) -> None:
    """The builder's own image is on this machine (fetched once)."""
    if subprocess.run(["docker", "image", "inspect", BUILDER_IMAGE], capture_output=True).returncode == 0:
        return
    push_line_fn(app_id, "[Docker] Fetching the builder (once on this server)…")
    pulled = subprocess.run(["docker", "pull", "--quiet", BUILDER_IMAGE], capture_output=True, text=True, timeout=600)
    if pulled.returncode != 0:
        raise RuntimeError(f"the builder could not be fetched: {(pulled.stderr or pulled.stdout).strip()[:300]}")


def build(app_id: int, app_dir: str, image: str, push_line_fn, buildargs=None, labels=None, secret_file: str | None = None,
          timeout_seconds=None, limits=None, runtime: str = SANDBOX_RUNTIME) -> tuple[int, list[str], bool]:
    """Build `app_dir` in a sandboxed builder and load the result as `image`. Returns (exit code, last output lines,
    whether it was stopped for taking too long). Raises RuntimeError when the result cannot be loaded."""
    work = tempfile.mkdtemp(prefix="cb-build-", dir=_work_root())
    try:
        out_dir = os.path.join(work, "out")
        os.makedirs(out_dir)
        secret_dir = None
        if secret_file:
            secret_dir = os.path.join(work, "secret")
            os.makedirs(secret_dir)
            shutil.copyfile(secret_file, os.path.join(secret_dir, "env"))
        env = dict(os.environ)
        names = []
        for key, value in (buildargs or {}).items():
            reserved = key in PROTECTED_ENV or key.startswith(("DOCKER_", "BUILDKIT")) \
                or (key.startswith("CB_") and key != "CB_ENV_HASH")      # this script's own
            if reserved or not _NAME.fullmatch(key):
                log.warning("[docker] Skipping build arg %s: name is reserved", key)
                continue
            names.append(key)
            env[key] = str(value)                       # the docker CLI passes it on to the builder
        for i, (key, value) in enumerate((labels or {}).items()):
            env[f"CB_LABEL_{i}"] = f"{key}={value}"
        cmd = command(app_id, os.path.abspath(app_dir), out_dir, secret_dir, sandbox_dns.resolv_conf(), names,
                      len(labels or {}), limits, runtime)
        _stop(app_id)                                     # one left over from a build that was cut off
        _have_builder(app_id, push_line_fn)
        push_line_fn(app_id, "[Docker] Building in the gVisor sandbox…")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, env=env)
        timed_out = threading.Event()

        def too_long():
            timed_out.set()
            _stop(app_id)
            proc.kill()
        timer = threading.Timer(timeout_seconds, too_long) if timeout_seconds else None
        if timer:
            timer.daemon = True
            timer.start()
        tail: deque = deque(maxlen=60)

        def stop_now():
            _stop(app_id)
            proc.kill()
        guard = DiskGuard([disk_area.ROOT, work], stop_now)
        try:
            with guard:
                for raw in proc.stdout:
                    line = raw.rstrip()
                    if line:
                        tail.append(line)
                        push_line_fn(app_id, f"[Docker build] {line}")
                proc.wait()
        finally:
            if timer:
                timer.cancel()
            if proc.poll() is None:
                _stop(app_id)
                proc.kill()
        if guard.why:
            _stop(app_id)
            subprocess.run(["docker", "volume", "rm", "-f", cache_volume(app_id)], capture_output=True)   # what filled it
            raise DiskFull(guard.why)
        if proc.returncode != 0 or timed_out.is_set():
            return proc.returncode or 1, list(tail), timed_out.is_set()
        archive, checked = os.path.join(out_dir, "image.tar"), os.path.join(work, "checked.tar")
        try:
            rewrap(archive, checked, image)
        except (OSError, tarfile.TarError) as exc:
            raise UnsafeArchive(f"the result of the build cannot be read: {exc}") from None
        os.remove(archive)
        loaded = subprocess.run(["docker", "load", "--input", checked], capture_output=True, text=True, timeout=900)
        if loaded.returncode != 0:
            raise RuntimeError(f"the built image could not be loaded: {(loaded.stderr or loaded.stdout).strip()[:300]}")
        return 0, list(tail), False
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _work_root() -> str:
    """Where builds put their archives: with Cloudbase's own data, not in a /tmp that may be small or in memory."""
    root = os.path.expanduser("~/.cloudbase/build-tmp")
    os.makedirs(root, exist_ok=True)
    return root


def forget(app_id: int) -> None:
    """The app is gone: its builder and its cache."""
    try:
        _stop(app_id)
        subprocess.run(["docker", "volume", "rm", "-f", cache_volume(app_id)], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("[docker] Could not remove the build cache of app %s: %s", app_id, exc)
