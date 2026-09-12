"""Prove node-native pulls, execution, service DNS and restart recovery."""

import base64
import json
import secrets
import shlex
import tempfile
from pathlib import Path

from tools.testing.labs.registry.local import ROOT, command, write_json
from tools.testing.labs.registry.model import LabError
from tools.testing.labs.registry.verify import fixture, remote, tunnel

from .model import validate_remote_result


def push_fixture(registry, marker):
    p, c = registry, registry.c
    endpoint = f"localhost:{c.local_port}"
    with tempfile.TemporaryDirectory(prefix="registry-verify-", dir=p.j.path) as tmp:
        scratch = Path(tmp)
        env = p.env | {
            "CGO_ENABLED": "0",
            "GOOS": "linux",
            "GOARCH": "amd64",
            "GOTOOLCHAIN": "local",
            "GOCACHE": str(ROOT / ".local/cache/go"),
        }
        executable = scratch / "lab-app"
        command(
            [
                "go",
                "build",
                "-trimpath",
                "-ldflags=-s -w",
                "-o",
                str(executable),
                str(ROOT / "tools/testing/labs/k3s/testdata/fixture.go"),
            ],
            env,
            c.timeout,
        )
        digest = fixture(scratch / "image", marker, executable.read_bytes())
        password = p.aws.ssm.get_parameter(
            Name=c.parameter_root + "/password", WithDecryption=True
        )["Parameter"]["Value"]
        username = p.aws.ssm.get_parameter(Name=c.parameter_root + "/username")["Parameter"][
            "Value"
        ]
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
        with tunnel(p):
            command(
                [
                    "skopeo",
                    "copy",
                    "--preserve-digests",
                    "--authfile",
                    str(auth),
                    "--dest-cert-dir",
                    str(p.j.path),
                    f"oci:{scratch}/image:test",
                    f"docker://{endpoint}/lab/k3s:{marker}",
                ],
                p.env,
                c.timeout,
            )
    return p.j.data["private_ip"] + ":5000/lab/k3s@" + digest


def run_remote_check(p, action, *args, timeout=360):
    output = remote(
        p,
        [shlex.join(["/usr/bin/python3", "/etc/rancher/k3s/observe.py", action, *args])],
        timeout=timeout,
    )
    try:
        result = json.loads(output)
    except ValueError as exc:
        raise LabError("invalid acceptance response") from exc
    expected_digest = args[0].rsplit("@", 1)[-1] if action == "exercise" else None
    validate_remote_result(action, result, expected_digest)
    p.j.data.setdefault("observations", []).append({"action": action, "result": result})
    p.j.save()
    p.j.check("k3s-" + action)


def verify(p):
    p.aws.target()
    instances, groups = p.aws.discover_and_record()
    if (
        len([i for i in instances if i["State"]["Name"] == "running"]) != 1
        or len(groups) != 1
        or groups[0]["IpPermissions"]
        or len(p.read_owned_registry_rules()) != 1
    ):
        raise LabError("K3s must have no inbound access and exactly one owned registry rule")
    run_remote_check(p, "ready")
    for step in ["initial", "registry-restart", "k3s-restart"]:
        if step == "registry-restart":
            remote(
                p.registry,
                [
                    "systemctl restart molejo-registry-lab",
                    "systemctl is-active --quiet molejo-registry-lab",
                ],
            )
        if step == "k3s-restart":
            remote(p, ["systemctl restart k3s", "systemctl is-active --quiet k3s"])
            run_remote_check(p, "ready")
        marker = p.c.run_id + "-" + secrets.token_hex(4)
        image = push_fixture(p.registry, marker)
        run_remote_check(p, "exercise", image, marker)
        p.j.data.setdefault("images", []).append({"stage": step, "reference": image})
        p.j.save()
    missing = p.j.data["registry_binding"]["endpoint"] + "/lab/missing:" + secrets.token_hex(8)
    run_remote_check(p, "negative", missing, timeout=120)
    run_remote_check(p, "resources")
    p.ansible()
    if not p.j.data["ansible_idempotent"]:
        raise LabError("K3s Ansible reapply changed the host")
    p.j.check("k3s-ansible-idempotent")
    for component in [p, p.registry]:
        _, code = component.tofu("plan", "-input=false", "-detailed-exitcode", allowed=(0, 2))
        if code != 0:
            raise LabError("OpenTofu drift after integration")
    p.j.check("both-tofu-plans-empty")
    p.j.phase("verified")
