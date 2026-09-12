"""SSM transport and strict per-command results, without exporting credentials."""

import json
import shlex
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict

from tools.testing.labs.k3s.cluster import Cluster
from tools.testing.labs.k3s.model import Config
from tools.testing.labs.registry.aws import AWS
from tools.testing.labs.registry.local import Journal, command, write_json
from tools.testing.labs.registry.model import LabError
from tools.testing.labs.registry.provision import Provision

from .model import GUEST, TIMEOUTS, successful, validate_identity, validate_result


@contextmanager
def components(record):
    config = Config(**record.data["config"])
    with ExitStack() as locks:
        parent = Journal(record.path / "lab")
        locks.enter_context(parent.lock())
        if parent.data["config"] != record.data["config"]:
            raise LabError("lab target differs from installation record")
        rc, nc = config.registry_config(), config.node_config()
        children = []
        for name, c, tags, values in [
            ("registry", rc, rc.tags, asdict(rc)),
            ("node", nc.inputs, nc.tags, nc.record()),
        ]:
            j = Journal(parent.path / name)
            locks.enter_context(j.lock())
            if j.data["config"] != values:
                raise LabError("child target differs from installation record")
            children.append(AWS(c, j, tags=tags, parameter_root=rc.parameter_root))
        registry = Provision(children[0])
        node = Cluster(children[1], config, registry)
        for component in (registry, node):
            component.aws.target()
            instances, _ = component.aws.discover_and_record()
            active = [i for i in instances if i["State"]["Name"] == "running"]
            if len(active) != 1 or component.j.data["instance_ids"] != [active[0]["InstanceId"]]:
                raise LabError("expected one owned running instance")
        node.bind_registry()
        yield registry, node


def transfer(record, node, files):
    # Rebuild the connection from recorded inputs, not editable inventory fields.
    host = {
        "ansible_host": node.j.data["instance_ids"][0],
        "ansible_connection": "amazon.aws.aws_ssm",
        "ansible_aws_ssm_profile": node.c.aws_profile,
        "ansible_aws_ssm_region": node.c.aws_region,
        "ansible_aws_ssm_bucket_name": node.c.ansible_bucket,
        "ansible_aws_ssm_bucket_sse_mode": "AES256",
        "ansible_aws_ssm_timeout": node.c.timeout,
        "ansible_aws_ssm_retries": 0,
        "ansible_python_interpreter": "/usr/bin/python3",
        "install_files": [
            {"source": str(source), "name": name, "mode": "0700" if name == "molejoctl" else "0600"}
            for name, source in files.items()
        ],
    }
    path = record.path / "scratch/transfer.json"
    write_json(path, {"all": {"hosts": {"node": host}}})
    env = node.env.copy()
    if sys.platform == "darwin":
        env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    command(
        [
            "ansible-playbook",
            "-i",
            str(path),
            str(record.path / "scratch/source/tools/testing/labs/k3s_install/transfer.yml"),
        ],
        env,
        node.c.timeout,
    )


def execute(record, node, action, invocation=None):
    timeout = 90 if action == "identity" else TIMEOUTS[invocation["request"]["action"]] + 60
    response = node.aws.ssm.send_command(
        InstanceIds=node.j.data["instance_ids"],
        DocumentName="AWS-RunShellScript",
        Parameters={
            "commands": [shlex.join(["/usr/bin/python3", GUEST + "/guest.py", action])],
            "executionTimeout": [str(timeout)],
        },
    )
    identifier = response["Command"]["CommandId"]
    if invocation is not None:
        invocation["command_id"] = identifier
        record.save()
    deadline = time.monotonic() + timeout + 30
    while time.monotonic() < deadline:
        try:
            result = node.aws.ssm.get_command_invocation(
                CommandId=identifier, InstanceId=node.j.data["instance_ids"][0]
            )
        except node.aws.ssm.exceptions.InvocationDoesNotExist:
            time.sleep(2)
            continue
        if result["Status"] == "Success" and result["ResponseCode"] == 0:
            return json.loads(result["StandardOutputContent"])
        if result["Status"] in {"Failed", "Cancelled", "TimedOut"}:
            raise LabError("SSM installation invocation failed; result inconclusive")
        time.sleep(2)
    raise LabError("SSM installation deadline exceeded; result inconclusive")


def prepare(record, node):
    source = record.path / "scratch/source/tools/testing/labs/k3s_install"
    files = {name: record.path / "scratch" / name for name in record.data["files"]}
    files.update({name: source / name for name in ("guest.py", "model.py")})
    transfer(record, node, files)
    target = execute(record, node, "identity")
    validate_identity(target)
    if target["instance_id"] != node.j.data["instance_ids"][0]:
        raise LabError("remote identity differs from owned node")
    record.data["target"] = target
    record.save()


def install_once(record, node):
    for action in ("runtime", "control-plane"):
        request = {
            "invocation": uuid.uuid4().hex,
            "revision": record.data["revision"],
            "version": record.data["version"],
            "action": action,
            "target": record.data["target"],
            "files": record.data["files"],
            "storage_class": record.data["storage_class"],
        }
        invocation = {"request": request}
        record.data["invocations"].append(invocation)
        record.save()
        path = record.path / "scratch/request.json"
        write_json(path, request)
        transfer(record, node, {"request.json": path})
        result = execute(record, node, "install", invocation)
        validate_result(request, result)
        invocation["result"] = result
        record.save()
        if not successful(result):
            record.data["installation"] = "failed"
            raise LabError("Molejo " + action + " installation failed")
