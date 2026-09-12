"""OpenTofu owns compute/SG; Ansible owns the host; the journal owns secrets."""

import re
import secrets
import shutil
import sys

from tools.testing.labs.compute import Compute, cleanup

from .local import ROOT, command, environment, write_json
from .model import LabError


class Provision:
    instance_address = "aws_instance.registry"
    group_address = "aws_security_group.registry"

    def __init__(self, aws):
        self.aws, self.c, self.j = aws, aws.c, aws.j
        self.env = environment(self.c, self.j.path)
        self.stack = self.j.path / "tofu"
        self.compute = Compute(aws, self.env, self.stack, self.instance_address, self.group_address)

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
        return self.compute.tofu(*args, allowed=allowed)

    def up(self):
        self.j.phase("preflight")
        self.aws.preflight(probe=True)
        self.prepare()
        instances, groups = self.aws.discover_and_record()
        if instances or groups:
            raise LabError("run tags already exist; recover with down, never blind reapply")
        self.tofu("plan", "-input=false", "-out=apply.plan")
        self.j.phase("provisioning")
        try:
            self.tofu("apply", "-input=false", "apply.plan")
        finally:
            self.aws.discover_and_record()
        self.j.phase("credentials")
        self.aws.reserve_parameter(self.c.parameter_root + "/username", "String", "lab")
        self.aws.reserve_parameter(
            self.c.parameter_root + "/password", "SecureString", secrets.token_urlsafe(36)
        )
        instances, _ = self.aws.discover_and_record()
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
        cleanup(self.aws, self.j, self._destroy_compute)

    def _destroy_compute(self):
        if self.compute.recover(self.prepare) is not None:
            for resource in self.compute.resources():
                self.compute.validate_resource(resource)
            self.compute.destroy()
        self.compute.wait_removed()
