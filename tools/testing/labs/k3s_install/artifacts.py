"""Concrete local build and private Registry publication."""

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from tools.testing.labs.registry.local import ROOT, command, write_json
from tools.testing.labs.registry.model import LabError
from tools.testing.labs.registry.verify import tunnel

from .model import CHARTS, IMAGES, version_for


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def revision(root=None, status_path=None):
    root = root or ROOT
    env = os.environ.copy()
    status, _ = command(["git", "status", "--porcelain"], env, cwd=root)
    if status.strip():
        if status_path:
            status_path.write_text(status)
        raise LabError("installation build requires a clean checkout")
    head, _ = command(["git", "rev-parse", "HEAD"], env, cwd=root)
    return head.strip()


def snapshot(record):
    head = revision(status_path=record.path / "source-status.txt")
    source = record.path / "scratch/source"
    source.mkdir(mode=0o700)
    # Git honors umask, and Docker COPY preserves file modes. Source files need
    # their normal readable modes for non-root images, inside the private root.
    previous = os.umask(0o022)
    try:
        command(
            ["git", "clone", "--shared", "--no-checkout", str(ROOT), str(source)],
            os.environ.copy(),
            120,
        )
        command(["git", "checkout", "--detach", head], os.environ.copy(), 120, cwd=source)
    finally:
        os.umask(previous)
    if revision(source, record.path / "source-status.txt") != head:
        raise LabError("source snapshot differs from selected revision")
    return head, source


def prepare(record):
    for name in (
        "go",
        "docker",
        "skopeo",
        "helm",
        "kubectl",
        "aws",
        "tofu",
        "ansible-playbook",
        "session-manager-plugin",
    ):
        if not shutil.which(name):
            raise LabError("missing dependency: " + name)
    scratch = record.path / "scratch"
    scratch.mkdir(mode=0o700)
    head, source = snapshot(record)
    version = version_for(head)
    record.data.update(revision=head, version=version)
    env = os.environ | {
        "CGO_ENABLED": "0",
        "GOOS": "linux",
        "GOARCH": "amd64",
        "GOCACHE": str(ROOT / ".local/cache/go"),
    }
    record.save()
    command(
        [
            "go",
            "build",
            "-trimpath",
            "-buildvcs=false",
            "-ldflags",
            f"-s -w -X main.version=v{version} -X main.commit={head}",
            "-o",
            str(scratch / "molejoctl"),
            "./apps/molejoctl",
        ],
        env,
        1800,
        cwd=source,
    )
    record.data["cli_sha256"] = checksum(scratch / "molejoctl")
    for name, dockerfile in IMAGES.items():
        tag = f"molejo-k3s-install/{name}:" + record.data["config"]["registry"]["run_id"]
        record.data["local_images"].append(tag)
        record.save()  # Cleanup intent precedes the Docker effect.
        command(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                "linux/amd64",
                "--load",
                "--provenance=false",
                "--file",
                dockerfile,
                "--tag",
                tag,
                "--build-arg",
                "VERSION=v" + version,
                "--build-arg",
                "COMMIT=" + head,
                "--label",
                "org.opencontainers.image.revision=" + head,
                ".",
            ],
            env,
            1800,
            cwd=source,
        )
        observed, _ = command(
            ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", tag], env
        )
        if observed.strip() != "linux/amd64":
            raise LabError("built image has incorrect architecture")
        command(["docker", "save", "--output", str(scratch / (name + ".tar")), tag], env)
    if revision(source, record.path / "source-status.txt") != head:
        raise LabError("checkout revision changed during preparation")
    record.save()


def publish(record, registry):
    scratch = record.path / "scratch"
    endpoint = f"localhost:{registry.c.local_port}"
    username = registry.aws.ssm.get_parameter(Name=registry.c.parameter_root + "/username")[
        "Parameter"
    ]["Value"]
    password = registry.aws.ssm.get_parameter(
        Name=registry.c.parameter_root + "/password", WithDecryption=True
    )["Parameter"]["Value"]
    # Use the prefix already removed by the Registry's interrupted-run cleanup.
    with tempfile.TemporaryDirectory(prefix="registry-verify-", dir=registry.j.path) as directory:
        auth = Path(directory) / "auth.json"
        write_json(
            auth,
            {
                "auths": {
                    endpoint: {"auth": base64.b64encode(f"{username}:{password}".encode()).decode()}
                }
            },
        )
        del password
        with tunnel(registry):
            for name in IMAGES:
                repository = f"/molejo-install/{name}"
                destination = f"docker://{endpoint}{repository}:" + registry.c.run_id
                digest_file = Path(directory) / (name + ".digest")
                command(
                    [
                        "skopeo",
                        "copy",
                        "--digestfile",
                        str(digest_file),
                        "--authfile",
                        str(auth),
                        "--dest-cert-dir",
                        str(registry.j.path),
                        "docker-archive:" + str(scratch / (name + ".tar")),
                        destination,
                    ],
                    registry.env,
                    900,
                )
                digest, _ = command(
                    [
                        "skopeo",
                        "inspect",
                        "--authfile",
                        str(auth),
                        "--cert-dir",
                        str(registry.j.path),
                        "--format",
                        "{{.Digest}}",
                        destination,
                    ],
                    registry.env,
                    120,
                )
                digest = digest.strip()
                if (
                    not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                    or digest != digest_file.read_text().strip()
                ):
                    raise LabError("invalid destination image digest")
                # Resolve the immutable reference independently of its tag.
                info, _ = command(
                    [
                        "skopeo",
                        "inspect",
                        "--authfile",
                        str(auth),
                        "--cert-dir",
                        str(registry.j.path),
                        f"docker://{endpoint}{repository}@{digest}",
                    ],
                    registry.env,
                    120,
                )
                image = json.loads(info)
                if (
                    image["Architecture"] != "amd64"
                    or image["Os"] != "linux"
                    or image["Digest"] != digest
                ):
                    raise LabError("destination image differs from expected platform/digest")
                record.data["images"][name] = (
                    registry.j.data["private_ip"] + ":5000" + repository + "@" + digest
                )
                record.save()


def bundle(record):
    source = record.path / "scratch/source"
    if revision(source, record.path / "source-status.txt") != record.data["revision"]:
        raise LabError("checkout differs from built revision")
    scratch = record.path / "scratch"
    args = [
        "go",
        "run",
        "./cmd/conformance-bundle",
        "--output",
        str(scratch / "charts"),
        "--version",
        record.data["version"],
    ]
    for name in IMAGES:
        args += ["--image", name + "=" + record.data["images"][name]]
    command(args, os.environ.copy(), 900, cwd=source / "tools")
    for name in CHARTS.values():
        shutil.copyfile(
            scratch / "charts" / f"{name}-{record.data['version']}.tgz", scratch / (name + ".tgz")
        )
    record.data["files"] = {
        name: checksum(scratch / name)
        for name in ["molejoctl", *(name + ".tgz" for name in CHARTS.values())]
    }
    if record.data["files"]["molejoctl"] != record.data["cli_sha256"]:
        raise LabError("CLI changed after preparation")
    record.save()


def clean(record):
    errors = []
    for tag in list(record.data["local_images"]):
        try:
            # Listing successfully distinguishes an absent image from a Docker failure.
            out, _ = command(
                ["docker", "image", "ls", "--quiet", "--filter", "reference=" + tag],
                os.environ.copy(),
                60,
            )
            if out.strip():
                command(["docker", "image", "rm", tag], os.environ.copy(), 60)
            out, _ = command(
                ["docker", "image", "ls", "--quiet", "--filter", "reference=" + tag],
                os.environ.copy(),
                60,
            )
            if out.strip():
                raise LabError("owned local image remains")
            record.data["local_images"].remove(tag)
            record.save()
        except Exception as exc:  # noqa: BLE001 -- attempt cleanup of every owned image
            errors.append(type(exc).__name__)
    scratch = record.path / "scratch"
    if scratch.exists():
        if scratch.is_symlink():
            raise LabError("refusing symlink scratch cleanup")
        shutil.rmtree(scratch)
    if errors:
        raise LabError("local image cleanup incomplete")
