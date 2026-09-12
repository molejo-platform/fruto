"""Concrete K3s host lifecycle, using the registry lab's AWS safety checks."""

import hashlib
import re
import shutil
import sys

from botocore.exceptions import ClientError
from tools.testing.labs.registry.local import ROOT, command, write_json
from tools.testing.labs.registry.model import LabError, owned
from tools.testing.labs.registry.provision import Provision

from .model import validate_cidrs


class Cluster(Provision):
    instance_address = "aws_instance.node"
    group_address = "aws_security_group.node"

    def __init__(self, aws, config, registry):
        super().__init__(aws)
        self.config, self.registry = config, registry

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
        instances, groups = p.aws.discover()
        active = [i for i in instances if i["State"]["Name"] == "running"]
        if len(active) != 1 or len(groups) != 1 or not (p.j.path / "ca.crt").exists():
            raise LabError("registry must be ready before binding K3s")
        instance = active[0]
        if instance["VpcId"] != self.c.vpc_id or groups[0]["VpcId"] != self.c.vpc_id:
            raise LabError("registry and K3s must share the selected VPC")
        binding = {
            "version": 1,
            "run_id": p.c.run_id,
            "sg_id": groups[0]["GroupId"],
            "endpoint": instance["PrivateIpAddress"] + ":5000",
            "parameter_root": p.c.parameter_root,
            "ca_sha256": hashlib.sha256((p.j.path / "ca.crt").read_bytes()).hexdigest(),
        }
        previous = self.j.data.get("registry_binding")
        if previous and previous != binding:
            raise LabError("registry incarnation changed; create a new lab")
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
        instances, groups = self.aws.discover()
        if instances or groups:
            raise LabError("K3s run already exists; recover with down")
        self.tofu("plan", "-input=false", "-out=apply.plan")
        self.j.phase("provisioning-k3s")
        try:
            self.tofu("apply", "-input=false", "apply.plan")
        finally:
            self.aws.discover()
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

    def rules(self):
        pages = self.aws.ec2.get_paginator("describe_security_group_rules").paginate(
            Filters=[{"Name": f"tag:{k}", "Values": [v]} for k, v in self.c.tags.items()]
        )
        rules = [r for page in pages for r in page["SecurityGroupRules"]]
        if len(rules) > 1:
            raise LabError("ambiguous owned registry ingress rules")
        for rule in rules:
            self.validate_rule(rule)
        return rules

    def validate_rule(self, rule):
        if not (
            owned({t["Key"]: t["Value"] for t in rule.get("Tags", [])}, self.c)
            and rule["GroupId"] == self.j.data["registry_binding"]["sg_id"]
            and not rule["IsEgress"]
            and rule["IpProtocol"] == "tcp"
            and rule.get("FromPort") == 5000
            and rule.get("ToPort") == 5000
            and rule.get("ReferencedGroupInfo", {}).get("GroupId") in self.j.data["sg_ids"]
            and not rule.get("CidrIpv4")
            and not rule.get("CidrIpv6")
        ):
            raise LabError("registry ingress rule ownership or boundaries changed")

    def _recover_extra_state(self, state):
        rules = self.rules()
        if rules and "aws_vpc_security_group_ingress_rule.registry_pull" not in state:
            self.tofu(
                "import",
                "-input=false",
                "aws_vpc_security_group_ingress_rule.registry_pull",
                rules[0]["SecurityGroupRuleId"],
            )
            self.j.check("recovered-registry-ingress-state")

    def _validate_extra_resource(self, resource):
        if resource["address"] != "aws_vpc_security_group_ingress_rule.registry_pull":
            return False
        values = resource["values"]
        if not (
            owned(values.get("tags", {}), self.c)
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
        super().down()
        if self.rules():
            self.j.data["cleanup"] = "failed"
            self.j.save()
            raise LabError("owned registry ingress remains")
        self.j.check("registry-ingress-removed")
