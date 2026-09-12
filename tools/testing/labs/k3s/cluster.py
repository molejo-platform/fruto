"""Concrete K3s host lifecycle, using the registry lab's AWS safety checks."""

import hashlib
import re
import shutil
import sys

from botocore.exceptions import ClientError
from tools.testing.labs.compute import Compute, cleanup
from tools.testing.labs.registry.local import ROOT, command, environment, write_json
from tools.testing.labs.registry.model import LabError, owned

from .model import registry_binding, validate_cidrs, validate_registry_rule


class Cluster:
    instance_address = "aws_instance.node"
    group_address = "aws_security_group.node"

    def __init__(self, aws, config, registry):
        self.aws, self.c, self.j = aws, aws.c, aws.j
        self.env = environment(self.c, self.j.path)
        self.stack = self.j.path / "tofu"
        self.compute = Compute(aws, self.env, self.stack, self.instance_address, self.group_address)
        self.config, self.registry = config, registry

    def tofu(self, *args, allowed=(0,)):
        return self.compute.tofu(*args, allowed=allowed)

    def preflight(self):
        self.aws.preflight()
        vpc = self.aws.ec2.describe_vpcs(VpcIds=[self.c.vpc_id])["Vpcs"][0]
        validate_cidrs(
            self.config.pod_cidr,
            self.config.service_cidr,
            [
                a["CidrBlock"]
                for a in vpc["CidrBlockAssociationSet"]
                if a["CidrBlockState"]["State"] == "associated"
            ],
        )
        offers = self.aws.ec2.describe_instance_types(InstanceTypes=[self.c.instance_type])
        shape = offers["InstanceTypes"][0]
        if shape["VCpuInfo"]["DefaultVCpus"] < 2 or shape["MemoryInfo"]["SizeInMiB"] < 2048:
            raise LabError("K3s requires at least two vCPUs and 2 GiB RAM")
        self.j.check("k3s-network-and-sizing")

    def bind_registry(self):
        p = self.registry
        p.aws.target()
        instances, groups = p.aws.discover_and_record()
        ca = p.j.path / "ca.crt"
        if not ca.exists():
            raise LabError("registry must be ready before binding K3s")
        binding = registry_binding(
            instances,
            groups,
            hashlib.sha256(ca.read_bytes()).hexdigest(),
            self.c.vpc_id,
            p.c.run_id,
            p.c.parameter_root,
            self.j.data.get("registry_binding"),
        )
        self.j.data["registry_binding"] = binding
        self.j.save()
        return binding

    def prepare(self):
        self.stack.mkdir(exist_ok=True)
        for name in ("main.tf", ".terraform.lock.hcl"):
            shutil.copyfile(ROOT / "tools/testing/labs/opentofu/aws-k3s" / name, self.stack / name)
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
                "registry_sg_id": self.j.data["registry_binding"]["sg_id"],
            },
        )
        self.tofu("init", "-input=false")
        self.tofu("validate")

    def up(self):
        self.preflight()
        self.bind_registry()
        self.prepare()
        instances, groups = self.aws.discover_and_record()
        if instances or groups:
            raise LabError("K3s run already exists; recover with down")
        self.tofu("plan", "-input=false", "-out=apply.plan")
        self.j.phase("provisioning-k3s")
        try:
            self.tofu("apply", "-input=false", "apply.plan")
        finally:
            self.aws.discover_and_record()
        self.aws.wait_ssm(self.j.data["instance_ids"][0])
        self.ansible()
        self.j.phase("k3s-ready")

    def ansible(self):
        binding = self.bind_registry()
        c, cfg = self.c, self.config
        inventory = {
            "all": {
                "hosts": {
                    "node": {
                        "ansible_host": self.j.data["instance_ids"][0],
                        "ansible_connection": "amazon.aws.aws_ssm",
                        "ansible_aws_ssm_profile": c.aws_profile,
                        "ansible_aws_ssm_region": c.aws_region,
                        "ansible_aws_ssm_timeout": c.timeout,
                        "ansible_aws_ssm_retries": 0,
                        "ansible_aws_ssm_bucket_name": c.ansible_bucket,
                        "ansible_aws_ssm_bucket_sse_mode": "AES256",
                        "ansible_python_interpreter": "/usr/bin/python3",
                        "registry_region": c.aws_region,
                        "registry_parameters": binding["parameter_root"],
                        "registry_endpoint": binding["endpoint"],
                        "registry_ca_source": str(self.registry.j.path / "ca.crt"),
                        "k3s_version": cfg.k3s_version,
                        "k3s_sha256": cfg.k3s_sha256,
                        "installer_sha256": cfg.installer_sha256,
                        "pod_cidr": cfg.pod_cidr,
                        "service_cidr": cfg.service_cidr,
                    }
                }
            }
        }
        path = self.j.path / "inventory.json"
        write_json(path, inventory)
        env = self.env.copy()
        if sys.platform == "darwin":
            env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
        output, _ = command(
            [
                "ansible-playbook",
                "-i",
                str(path),
                str(ROOT / "tools/testing/labs/ansible/aws-k3s-lab.yml"),
            ],
            env,
            c.timeout,
        )
        self.j.data["ansible_idempotent"] = bool(
            re.search(r"changed=0\s+unreachable=0\s+failed=0", output)
        )
        self.j.save()
        return output

    def read_owned_registry_rules(self):
        pages = self.aws.ec2.get_paginator("describe_security_group_rules").paginate(
            Filters=[{"Name": f"tag:{k}", "Values": [v]} for k, v in self.aws.tags.items()]
        )
        rules = [r for page in pages for r in page["SecurityGroupRules"]]
        if len(rules) > 1:
            raise LabError("ambiguous owned registry ingress rules")
        for rule in rules:
            self.validate_rule(rule)
        return rules

    def validate_rule(self, rule):
        validate_registry_rule(
            rule, self.aws.tags, self.j.data["registry_binding"]["sg_id"], self.j.data["sg_ids"]
        )

    def _recover_registry_ingress(self, state):
        rules = self.read_owned_registry_rules()
        if rules and "aws_vpc_security_group_ingress_rule.registry_pull" not in state:
            self.tofu(
                "import",
                "-input=false",
                "aws_vpc_security_group_ingress_rule.registry_pull",
                rules[0]["SecurityGroupRuleId"],
            )
            self.j.check("recovered-registry-ingress-state")

    def _validate_ingress_resource(self, resource):
        if resource["address"] != "aws_vpc_security_group_ingress_rule.registry_pull":
            return False
        values = resource["values"]
        if not (
            owned(values.get("tags", {}), self.aws.tags)
            and values["security_group_id"] == self.j.data["registry_binding"]["sg_id"]
            and values["referenced_security_group_id"] in self.j.data["sg_ids"]
        ):
            raise LabError("persisted registry ingress ownership mismatch")
        try:
            rules = self.aws.ec2.describe_security_group_rules(SecurityGroupRuleIds=[values["id"]])[
                "SecurityGroupRules"
            ]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidSecurityGroupRuleId.NotFound":
                raise
        else:
            for rule in rules:
                self.validate_rule(rule)
        return True

    def down(self):
        cleanup(self.aws, self.j, self._destroy_compute)
        if self.read_owned_registry_rules():
            self.j.data["cleanup"] = "failed"
            self.j.save()
            raise LabError("owned registry ingress remains")
        self.j.check("registry-ingress-removed")

    def _destroy_compute(self):
        state = self.compute.recover(self.prepare)
        if state is not None:
            self._recover_registry_ingress(state)
            for resource in self.compute.resources():
                if resource["type"] not in ("aws_instance", "aws_security_group"):
                    if self._validate_ingress_resource(resource):
                        continue
                    raise LabError("unexpected resource in local state")
                self.compute.validate_resource(resource)
            self.compute.destroy()
        self.compute.wait_removed()
