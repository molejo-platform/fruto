"""OpenTofu owns compute/SG; Ansible owns the host; the journal owns secrets."""

import json
import re
import secrets
import shutil
import sys
import time

from botocore.exceptions import ClientError

from .local import ROOT, command, environment, write_json
from .model import LabError, owned


class Provision:
    instance_address = "aws_instance.registry"
    group_address = "aws_security_group.registry"

    def __init__(self, aws):
        self.aws, self.c, self.j = aws, aws.c, aws.j
        self.env = environment(self.c, self.j.path)
        self.stack = self.j.path / "tofu"

    def prepare(self):
        source = ROOT / "tools/testing/labs/opentofu/aws-registry"
        self.stack.mkdir(exist_ok=True)
        for name in ("main.tf", ".terraform.lock.hcl"):
            if (source / name).exists():
                shutil.copyfile(source / name, self.stack / name)
        c = self.c
        write_json(
            self.stack / "terraform.tfvars.json",
            {
                "region": c.aws_region,
                "profile": c.aws_profile,
                "account_id": c.expected_account_id,
                "vpc_id": c.vpc_id,
                "subnet_id": c.subnet_id,
                "ami_id": c.ami_id,
                "instance_profile": c.instance_profile,
                "instance_type": c.instance_type,
                "disk_gib": c.disk_gib,
                "run_id": c.run_id,
            },
        )
        self.tofu("init", "-input=false")
        self.tofu("validate")

    def tofu(self, *args, allowed=(0,)):
        return command(
            ["tofu", *args, "-no-color"], self.env, self.c.timeout, cwd=self.stack, allowed=allowed
        )

    def up(self):
        self.j.phase("preflight")
        self.aws.preflight(probe=True)
        self.prepare()
        instances, groups = self.aws.discover()
        if instances or groups:
            raise LabError("run tags already exist; recover with down, never blind reapply")
        self.tofu("plan", "-input=false", "-out=apply.plan")
        self.j.phase("provisioning")
        try:
            self.tofu("apply", "-input=false", "apply.plan")
        finally:
            self.aws.discover()
        self.j.phase("credentials")
        self.aws.reserve_parameter(self.c.parameter_root + "/username", "String", "lab")
        self.aws.reserve_parameter(
            self.c.parameter_root + "/password", "SecureString", secrets.token_urlsafe(36)
        )
        instances, _ = self.aws.discover()
        active = [i for i in instances if i["State"]["Name"] == "running"]
        if len(active) != 1:
            raise LabError("expected exactly one running instance")
        instance = active[0]
        self.j.data["private_ip"] = instance["PrivateIpAddress"]
        self.j.save()
        self.aws.wait_ssm(instance["InstanceId"])
        self.j.phase("configuring")
        self.ansible()
        self.j.phase("ready")

    def ansible(self):
        c = self.c
        inventory = {
            "all": {
                "hosts": {
                    "registry": {
                        "ansible_host": self.j.data["instance_ids"][0],
                        "ansible_connection": "amazon.aws.aws_ssm",
                        "ansible_become_user": "root",
                        "ansible_aws_ssm_profile": c.aws_profile,
                        "ansible_aws_ssm_region": c.aws_region,
                        # The plugin applies this deadline to module execution too.
                        # Package installation on small EC2s can exceed its 60s default.
                        "ansible_aws_ssm_timeout": c.timeout,
                        "ansible_aws_ssm_retries": 0,
                        "ansible_aws_ssm_bucket_name": c.ansible_bucket,
                        "ansible_aws_ssm_bucket_sse_mode": "AES256",
                        "ansible_python_interpreter": "/usr/bin/python3",
                        "registry_image": c.registry_image,
                        "registry_region": c.aws_region,
                        "registry_parameters": c.parameter_root,
                        "registry_private_ip": self.j.data["private_ip"],
                        "registry_ca_destination": str(self.j.path / "ca.crt"),
                    }
                }
            }
        }
        ansible_env = self.env.copy()
        if sys.platform == "darwin":
            # Ansible's fork workers can abort in Apple's Objective-C runtime.
            # Scope the documented workaround to the Ansible child process only.
            ansible_env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
        path = self.j.path / "inventory.json"
        write_json(path, inventory)
        output, _ = command(
            [
                "ansible-playbook",
                "-i",
                str(path),
                str(ROOT / "tools/testing/labs/ansible/aws-registry-lab.yml"),
            ],
            ansible_env,
            self.c.timeout,
        )
        changes, task = [], None
        for line in output.splitlines():
            match = re.match(r"(?:TASK|RUNNING HANDLER) \[([a-zA-Z0-9 /_-]+)\]", line)
            if match:
                task = match[1]
            elif line.startswith("changed: [registry]") and task:
                changes.append(task)
        self.j.data["last_ansible_changes"] = changes
        self.j.save()
        return output

    def down(self):
        self.aws.target()
        self.j.phase("cleanup")
        errors = []
        # Independent cleanup effects continue even when another effect fails.
        for label, action in [
            ("sessions", self.aws.clean_sessions),
            ("compute", self._destroy_compute),
            ("transport", self.aws.clean_transport),
        ]:
            try:
                action()
            except Exception as exc:  # noqa: BLE001 -- collect independent cleanup failures
                errors.append(f"{label}:{type(exc).__name__}")
        for name in self.j.data["parameters"]:
            try:
                self.aws.delete_parameter(name)
            except Exception as exc:  # noqa: BLE001 -- collect independent cleanup failures
                errors.append(f"parameter:{type(exc).__name__}")
        for scratch in self.j.path.glob("registry-verify-*"):
            if scratch.is_dir() and not scratch.is_symlink():
                shutil.rmtree(scratch)
        for name in ("auth.json", "ca.crt"):
            (self.j.path / name).unlink(missing_ok=True)
        self.j.data["cleanup"] = "failed" if errors else "passed"
        self.j.data["cleanup_errors"] = errors
        self.j.save()
        if errors:
            raise LabError("cleanup incomplete: " + ", ".join(errors))
        self.j.check("owned-resources-removed")

    def _destroy_compute(self):
        instances, groups = self.aws.discover()
        # Refresh a missing/partially-written state by importing tag-proven resources.
        active = [i for i in instances if i["State"]["Name"] != "terminated"]
        if len(active) > 1 or len(groups) > 1:
            raise LabError("ambiguous ownership: multiple instances/security groups")
        if active or groups or (self.stack / "terraform.tfstate").exists():
            if not (self.stack / ".terraform").exists():
                self.prepare()
            # Only a missing file is empty state. A failed state read is not absence.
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
            self._recover_extra_state(state)
            # Validate persisted targets before allowing Terraform to destroy them.
            self._validate_state_ownership()
            self.tofu("destroy", "-auto-approve", "-input=false")
        for instance_id in self.j.data["instance_ids"]:
            self.aws.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
        for volume_id in self.j.data["volume_ids"]:
            self._wait_absent("volume", volume_id)
        for group_id in self.j.data["sg_ids"]:
            self._wait_absent("group", group_id)
        remaining, groups = self.aws.discover()
        if groups or any(i["State"]["Name"] != "terminated" for i in remaining):
            raise LabError("owned compute still exists")

    def _validate_state_ownership(self):
        output, _ = command(["tofu", "show", "-json"], self.env, self.c.timeout, cwd=self.stack)
        state = json.loads(output)
        resources = state.get("values", {}).get("root_module", {}).get("resources", [])
        for r in resources:
            if r["type"] not in ("aws_instance", "aws_security_group"):
                if self._validate_extra_resource(r):
                    continue
                raise LabError("unexpected resource in local state")
            if not owned(r["values"].get("tags", {}), self.c):
                raise LabError("state ownership mismatch")
            identifier = r["values"]["id"]
            known = (
                self.j.data["instance_ids"]
                if r["type"] == "aws_instance"
                else self.j.data["sg_ids"]
            )
            if identifier not in known:
                raise LabError("state target not found in observed ownership journal")
            try:
                if r["type"] == "aws_instance":
                    current = self.aws.ec2.describe_instances(InstanceIds=[identifier])[
                        "Reservations"
                    ][0]["Instances"][0]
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
                    continue
                raise
            if not owned({t["Key"]: t["Value"] for t in current.get("Tags", [])}, self.c):
                raise LabError("live ownership changed; refusing destruction")

    def _recover_extra_state(self, state):
        """Standalone registry has no dependent network resources."""

    def _validate_extra_resource(self, resource):
        return False

    def _wait_absent(self, kind, identifier):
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
