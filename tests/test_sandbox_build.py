"""Builds inside the gVisor sandbox (containers/sandbox_build.py): how the builder is run, and that nothing but this
app's image comes out of what it hands back."""
import hashlib
import io
import json
import tarfile

import pytest

from containers import build, sandbox_build

MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _command(**extra):
    given = {"app_id": 7, "context": "/src", "out_dir": "/out", "secret_dir": None, "resolv": "/resolv", "arg_names": [],
             "labels": 0, "limits": None, "runtime": "runsc"}
    given.update(extra)
    return sandbox_build.command(**given)


def test_the_rights_of_the_builder_are_only_given_inside_the_sandbox():
    cmd = _command()
    assert cmd[cmd.index("--runtime") + 1] == "runsc" and "--privileged" not in cmd
    assert cmd[cmd.index("--network") + 1] == "bridge"                    # where the tenant firewall holds builds
    assert "type=volume,source=cloudbase-buildcache-app-7,target=/var/lib/buildkit" in cmd
    assert "type=bind,source=/src,target=/cb/context,readonly" in cmd
    for runtime in ("", "runc", "io.containerd.runc.v2", "kata"):
        with pytest.raises(RuntimeError):
            _command(runtime=runtime)


def test_a_build_gets_the_limits_of_the_app_and_no_values_on_the_command_line():
    cmd = _command(limits={"cpu": 1.5, "memory_mb": 512}, arg_names=["TOKEN"], labels=1, secret_dir="/secret")
    assert cmd[cmd.index("--memory") + 1] == f"{512 + sandbox_build.OVERHEAD_MB}m"
    assert cmd[cmd.index("--cpus") + 1] == "1.5"
    assert "TOKEN" in cmd and "CB_ARGS=TOKEN" in cmd and not any(c.startswith("TOKEN=") for c in cmd)
    assert "type=bind,source=/secret,target=/cb/secret,readonly" in cmd


def test_a_sandboxed_build_never_falls_back_to_the_server(monkeypatch):
    from containers import hardening

    def missing(runtime):
        raise hardening.RuntimeMissing("no runsc")
    monkeypatch.setattr(build.containers_hardening, "check_runtime", missing)
    monkeypatch.setattr(build, "_build_with_cli", lambda *a, **k: pytest.fail("built on the server's own kernel"))
    with pytest.raises(RuntimeError, match="no runsc"):
        build._run_build(1, "/src", "cloudbase/app-1", lambda *a: None, hardening={"runtime": "runsc"})


def _archive(path, images=1, tamper=False, leave_out=None, name="docker.io/cloudbase/app-99:latest", extra=()):
    """An archive as a builder hands it back, which calls its image something else."""
    blobs = {}

    def add(data):
        digest = hashlib.sha256(data).hexdigest()
        blobs[digest] = data
        return {"digest": f"sha256:{digest}", "size": len(data)}
    config, layer = add(b'{"config": {}}'), add(b"layer bytes")
    manifest = add(json.dumps({"config": config, "layers": [layer]}).encode())
    entry = {**manifest, "mediaType": MANIFEST, "annotations": {"io.containerd.image.name": name}}
    if tamper:
        blobs[layer["digest"][7:]] = b"somebody else's"
    if leave_out == "layer":
        del blobs[layer["digest"][7:]]
    files = {"index.json": json.dumps({"manifests": [entry] * images}).encode(),
             "manifest.json": json.dumps([{"RepoTags": ["cloudbase/app-99:latest"]}]).encode(),
             **{f"blobs/sha256/{d}": data for d, data in blobs.items()}}
    with tarfile.open(path, "w:") as out:
        for filename, data in [*files.items(), *extra]:
            info = tarfile.TarInfo(filename)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    return config["digest"][7:], layer["digest"][7:], manifest["digest"][7:]


def test_only_this_apps_name_comes_out_of_what_a_build_hands_back(tmp_path):
    config, layer, manifest = _archive(tmp_path / "in.tar", extra=[("blobs/sha256/" + "0" * 64, b"unused")])
    sandbox_build.rewrap(tmp_path / "in.tar", tmp_path / "out.tar", "cloudbase/app-7")
    with tarfile.open(tmp_path / "out.tar") as out:
        names = set(out.getnames())
        index = json.load(out.extractfile("index.json"))
        listed = json.load(out.extractfile("manifest.json"))
    assert names == {"oci-layout", "index.json", "manifest.json",
                     *(f"blobs/sha256/{d}" for d in (config, layer, manifest))}
    assert index["manifests"][0]["annotations"]["io.containerd.image.name"] == "docker.io/cloudbase/app-7:latest"
    assert listed[0]["RepoTags"] == ["cloudbase/app-7:latest"] and listed[0]["Layers"] == [f"blobs/sha256/{layer}"]
    assert "app-99" not in json.dumps([index, listed])


@pytest.mark.parametrize("wrong", [{"images": 2}, {"images": 0}, {"tamper": True}, {"leave_out": "layer"},
                                   {"extra": [("index.json", b"{}")]}])
def test_an_archive_that_is_not_exactly_one_whole_image_is_refused(tmp_path, wrong):
    _archive(tmp_path / "in.tar", **wrong)
    with pytest.raises(sandbox_build.UnsafeArchive):
        sandbox_build.rewrap(tmp_path / "in.tar", tmp_path / "out.tar", "cloudbase/app-7")


def test_a_failed_sandboxed_build_says_why(monkeypatch):
    monkeypatch.setattr(build.containers_hardening, "check_runtime", lambda runtime: None)
    said = []
    for code, expected in ((137, "ran out of memory"), (1, "docker build failed")):
        monkeypatch.setattr(build.sandbox_build, "build", lambda *a, code=code, **k: (code, ["#5 boom"], False))
        with pytest.raises(RuntimeError, match=expected):
            build._run_build(1, "/src", "img", lambda a, line: said.append(line), hardening={"runtime": "runsc"},
                             limits={"memory_mb": 256})
