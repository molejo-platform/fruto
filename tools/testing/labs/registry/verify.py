"""Live registry acceptance through a loopback-only SSM tunnel."""

import base64
import gzip
import hashlib
import io
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from .local import command, write_json
from .model import LabError


def fixture(directory, run_id, executable=None):
    blobs = directory / "blobs/sha256"
    blobs.mkdir(parents=True)

    def blob(data, media):
        digest = hashlib.sha256(data).hexdigest()
        (blobs / digest).write_bytes(data)
        return {"mediaType": media, "digest": "sha256:" + digest, "size": len(data)}

    marker = run_id.encode()
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as archive:
        info = tarfile.TarInfo("lab-marker")
        info.size = len(marker)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(marker))
        if executable is not None:
            info = tarfile.TarInfo("lab-app")
            info.size, info.mode = len(executable), 0o755
            archive.addfile(info, io.BytesIO(executable))
    diff_id = "sha256:" + hashlib.sha256(layer.getvalue()).hexdigest()
    layer_desc = blob(
        gzip.compress(layer.getvalue(), mtime=0), "application/vnd.oci.image.layer.v1.tar+gzip"
    )
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {} if executable is None else {"Entrypoint": ["/lab-app"]},
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
    }
    config_desc = blob(json.dumps(config).encode(), "application/vnd.oci.image.config.v1+json")
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": config_desc,
        "layers": [layer_desc],
    }
    descriptor = blob(json.dumps(manifest).encode(), manifest["mediaType"])
    descriptor["annotations"] = {"org.opencontainers.image.ref.name": "test"}
    write_json(directory / "index.json", {"schemaVersion": 2, "manifests": [descriptor]})
    write_json(directory / "oci-layout", {"imageLayoutVersion": "1.0.0"})
    return descriptor["digest"]


def validate_pull(directory, expected):
    index = json.loads((directory / "index.json").read_text())
    descriptor = index["manifests"][0]
    if descriptor["digest"] != expected:
        raise LabError("pulled manifest digest mismatch")
    blobs = directory / "blobs/sha256"
    manifest = json.loads((blobs / expected.split(":")[1]).read_text())
    for entry in [descriptor, manifest["config"], *manifest["layers"]]:
        data = (blobs / entry["digest"].split(":")[1]).read_bytes()
        if (
            "sha256:" + hashlib.sha256(data).hexdigest() != entry["digest"]
            or len(data) != entry["size"]
        ):
            raise LabError("pulled blob integrity mismatch")


@contextmanager
def tunnel(p):
    c, j = p.c, p.j
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", c.local_port))
    args = [
        "aws",
        "ssm",
        "start-session",
        "--profile",
        c.aws_profile,
        "--region",
        c.aws_region,
        "--target",
        j.data["instance_ids"][0],
        "--document-name",
        "AWS-StartPortForwardingSession",
        "--parameters",
        json.dumps({"portNumber": ["5000"], "localPortNumber": [str(c.local_port)]}),
    ]
    process = subprocess.Popen(
        args, env=p.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise LabError("SSM tunnel exited before becoming ready")
            try:
                with socket.create_connection(("127.0.0.1", c.local_port), timeout=1):
                    break
            except OSError:
                time.sleep(1)
        else:
            raise LabError("SSM tunnel deadline exceeded")
        yield
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
        # CLI stdout contains the session ID, never persist the opaque session token.
        match = re.search(rb"Starting session with SessionId: ([\w-]+)", output)
        if match:
            p.aws.ssm.terminate_session(SessionId=match.group(1).decode())


def remote(p, commands, timeout=120):
    response = p.aws.ssm.send_command(
        InstanceIds=p.j.data["instance_ids"],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": ["set -eu", *commands], "executionTimeout": [str(timeout)]},
    )
    identifier = response["Command"]["CommandId"]
    deadline = time.monotonic() + timeout + 30
    while time.monotonic() < deadline:
        try:
            result = p.aws.ssm.get_command_invocation(
                CommandId=identifier, InstanceId=p.j.data["instance_ids"][0]
            )
        except p.aws.ssm.exceptions.InvocationDoesNotExist:
            time.sleep(2)
            continue
        if result["Status"] == "Success":
            return result["StandardOutputContent"].strip()
        if result["Status"] in {"Failed", "Cancelled", "TimedOut"}:
            raise LabError("remote acceptance command failed")
        time.sleep(2)
    raise LabError("remote acceptance command deadline exceeded")


def verify(p):
    c, j = p.c, p.j
    p.aws.target()
    instances, groups = p.aws.discover_and_record()
    active = [i for i in instances if i["State"]["Name"] == "running"]
    if len(active) != 1 or len(groups) != 1 or groups[0]["IpPermissions"]:
        raise LabError("expected one running instance and one security group without ingress")
    if active[0]["MetadataOptions"]["HttpTokens"] != "required":
        raise LabError("instance must require IMDSv2")
    j.check("isolated-instance-and-imdsv2")
    j.phase("verifying")
    ca = j.path / "ca.crt"
    if not ca.exists():
        p.ansible()
    j.data["ca_sha256"] = hashlib.sha256(ca.read_bytes()).hexdigest()
    j.save()
    password = p.aws.ssm.get_parameter(Name=c.parameter_root + "/password", WithDecryption=True)[
        "Parameter"
    ]["Value"]
    username = p.aws.ssm.get_parameter(Name=c.parameter_root + "/username")["Parameter"]["Value"]
    endpoint = f"localhost:{c.local_port}"
    context = ssl.create_default_context(cafile=str(ca))

    def request(auth=None, trusted=True):
        ctx = context if trusted else ssl.create_default_context()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)
        )
        headers = (
            {} if auth is None else {"Authorization": "Basic " + base64.b64encode(auth).decode()}
        )
        req = urllib.request.Request(f"https://{endpoint}/v2/", headers=headers)
        try:
            with opener.open(req, timeout=15) as response:
                return response.status, response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers

    with tempfile.TemporaryDirectory(prefix="registry-verify-", dir=j.path) as scratch, tunnel(p):
        scratch = Path(scratch)
        try:
            request(trusted=False)
        except urllib.error.URLError as exc:
            if not isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise LabError("untrusted TLS test failed for an unrelated reason") from exc
        else:
            raise LabError("registry unexpectedly trusted without lab CA")
        j.check("unknown-ca-rejected")
        status, headers = request()
        if status != 401 or not headers.get("WWW-Authenticate", "").startswith("Basic "):
            raise LabError("expected unauthenticated 401 Basic challenge")
        if request(b"lab:deliberately-incorrect")[0] != 401:
            raise LabError("invalid credentials were not rejected")
        if request(f"{username}:{password}".encode())[0] != 200:
            raise LabError("authenticated registry discovery failed")
        j.check("tls-and-authentication")
        auth = scratch / "auth.json"
        write_json(
            auth,
            {
                "auths": {
                    endpoint: {"auth": base64.b64encode(f"{username}:{password}".encode()).decode()}
                }
            },
        )
        del password
        available = remote(p, ["df -B1 --output=avail /var/lib/molejo-registry | tail -n 1"])
        if int(available) < 2 * 1024**3:
            raise LabError("less than 2 GiB available before image upload")
        digest = fixture(scratch / "source", c.run_id)
        destination = f"docker://{endpoint}/lab/{c.run_id}"
        command(
            [
                "skopeo",
                "--override-os",
                "linux",
                "--override-arch",
                "amd64",
                "copy",
                "--preserve-digests",
                "--authfile",
                str(auth),
                "--dest-cert-dir",
                str(j.path),
                f"oci:{scratch}/source:test",
                destination + ":test",
            ],
            p.env,
            c.timeout,
        )
        j.check("image-pushed")
        for attempt in ("pull", "pull-after-restart"):
            if attempt == "pull-after-restart":
                remote(
                    p,
                    [
                        "systemctl restart molejo-registry-lab",
                        "systemctl is-active --quiet molejo-registry-lab",
                    ],
                )
            command(
                [
                    "skopeo",
                    "--override-os",
                    "linux",
                    "--override-arch",
                    "amd64",
                    "copy",
                    "--retry-times",
                    "3",
                    "--preserve-digests",
                    "--authfile",
                    str(auth),
                    "--src-cert-dir",
                    str(j.path),
                    destination + "@" + digest,
                    f"oci:{scratch}/{attempt}:test",
                ],
                p.env,
                c.timeout,
            )
            validate_pull(scratch / attempt, digest)
            j.check(attempt + "-digest-and-blobs")
        if (
            remote(p, ["docker inspect --format '{{.State.OOMKilled}}' molejo-registry-lab"])
            != "false"
        ):
            raise LabError("registry container was OOM killed")
        j.data["image_digest"] = digest
        j.save()
    output = p.ansible()
    if not re.search(r"changed=0\s+unreachable=0\s+failed=0", output):
        raise LabError(
            "Ansible reapply was not idempotent: "
            + ", ".join(j.data.get("last_ansible_changes", []))
        )
    j.check("ansible-idempotent")
    _, code = p.tofu("plan", "-input=false", "-detailed-exitcode", allowed=(0, 2))
    if code != 0:
        raise LabError("OpenTofu plan has drift")
    j.check("tofu-empty-plan")
    j.phase("verified")
