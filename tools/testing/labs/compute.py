"""Shared concrete EC2/OpenTofu operations; lab lifecycles keep effect ordering."""

import json
import shutil
import time

from botocore.exceptions import ClientError

from .registry.local import command
from .registry.model import LabError, owned, recovery_candidates


class Compute:
    def __init__(self, aws, env, stack, instance_address, group_address):
        self.aws, self.c, self.j = aws, aws.c, aws.j
        self.env, self.stack = env, stack
        self.instance_address, self.group_address = instance_address, group_address

    def tofu(self, *args, allowed=(0,)):
        return command(
            ["tofu", *args, "-no-color"], self.env, self.c.timeout, cwd=self.stack, allowed=allowed
        )

    def recover(self, prepare):
        instances, groups = self.aws.discover_and_record()
        active, groups = recovery_candidates(instances, groups)
        if not (active or groups or (self.stack / "terraform.tfstate").exists()):
            return None
        if not (self.stack / ".terraform").exists():
            prepare()
        # A failed state read must not be interpreted as an empty state.
        state = ""
        if (self.stack / "terraform.tfstate").exists():
            state, _ = self.tofu("state", "list")
        for address, objects, key in [
            (self.group_address, groups, "GroupId"),
            (self.instance_address, active, "InstanceId"),
        ]:
            if objects and address not in state:
                self.tofu("import", "-input=false", address, objects[0][key])
                self.j.check("recovered-state:" + address)
        return state

    def resources(self):
        output, _ = command(["tofu", "show", "-json"], self.env, self.c.timeout, cwd=self.stack)
        state = json.loads(output)
        return state.get("values", {}).get("root_module", {}).get("resources", [])

    def validate_resource(self, r):
        if r["type"] not in ("aws_instance", "aws_security_group"):
            raise LabError("unexpected resource in local state")
        if not owned(r["values"].get("tags", {}), self.aws.tags):
            raise LabError("state ownership mismatch")
        identifier = r["values"]["id"]
        known = (
            self.j.data["instance_ids"] if r["type"] == "aws_instance" else self.j.data["sg_ids"]
        )
        if identifier not in known:
            raise LabError("state target not found in observed ownership journal")
        try:
            if r["type"] == "aws_instance":
                current = self.aws.ec2.describe_instances(InstanceIds=[identifier])["Reservations"][
                    0
                ]["Instances"][0]
            else:
                current = self.aws.ec2.describe_security_groups(GroupIds=[identifier])[
                    "SecurityGroups"
                ][0]
        except ClientError as exc:
            missing = (
                "InvalidInstanceID.NotFound"
                if r["type"] == "aws_instance"
                else "InvalidGroup.NotFound"
            )
            if exc.response["Error"]["Code"] == missing:
                return
            raise
        if not owned({t["Key"]: t["Value"] for t in current.get("Tags", [])}, self.aws.tags):
            raise LabError("live ownership changed; refusing destruction")

    def destroy(self):
        self.tofu("destroy", "-auto-approve", "-input=false")

    def wait_removed(self):
        for instance_id in self.j.data["instance_ids"]:
            self.aws.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
        for volume_id in self.j.data["volume_ids"]:
            self.wait_absent("volume", volume_id)
        for group_id in self.j.data["sg_ids"]:
            self.wait_absent("group", group_id)
        remaining, groups = self.aws.discover_and_record()
        if groups or any(i["State"]["Name"] != "terminated" for i in remaining):
            raise LabError("owned compute still exists")

    def wait_absent(self, kind, identifier):
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                if kind == "volume":
                    self.aws.ec2.describe_volumes(VolumeIds=[identifier])
                else:
                    self.aws.ec2.describe_security_groups(GroupIds=[identifier])
            except ClientError as exc:
                expected = "InvalidVolume.NotFound" if kind == "volume" else "InvalidGroup.NotFound"
                if exc.response["Error"]["Code"] == expected:
                    return
                raise
            time.sleep(3)
        raise LabError(f"{kind} removal deadline exceeded")


def cleanup(aws, journal, destroy_compute):
    aws.target()
    journal.phase("cleanup")
    errors = []
    # Independent cleanup effects continue even when another effect fails.
    for label, action in [
        ("sessions", aws.clean_sessions),
        ("compute", destroy_compute),
        ("transport", aws.clean_transport),
    ]:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 -- collect independent cleanup failures
            errors.append(f"{label}:{type(exc).__name__}")
    for name in journal.data["parameters"]:
        try:
            aws.delete_parameter(name)
        except Exception as exc:  # noqa: BLE001 -- collect independent cleanup failures
            errors.append(f"parameter:{type(exc).__name__}")
    for scratch in journal.path.glob("registry-verify-*"):
        if scratch.is_dir() and not scratch.is_symlink():
            shutil.rmtree(scratch)
    for name in ("auth.json", "ca.crt"):
        (journal.path / name).unlink(missing_ok=True)
    journal.data["cleanup"] = "failed" if errors else "passed"
    journal.data["cleanup_errors"] = errors
    journal.save()
    if errors:
        raise LabError("cleanup incomplete: " + ", ".join(errors))
    journal.check("owned-resources-removed")
