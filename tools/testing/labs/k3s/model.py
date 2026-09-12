"""Concrete registry + single-server K3s inputs and pure network decisions."""

import ipaddress
import re
from dataclasses import asdict, dataclass, replace

from tools.testing.labs.registry.model import Config as RegistryConfig
from tools.testing.labs.registry.model import LabError, owned


@dataclass(frozen=True)
class NodeConfig:
    inputs: RegistryConfig
    registry_run_id: str

    def validate(self):
        self.inputs.validate()
        if (
            not isinstance(self.registry_run_id, str)
            or not self.registry_run_id
            or any(c.isspace() for c in self.registry_run_id)
        ):
            raise LabError("invalid input: registry_run_id")

    def record(self):
        # Internal composition must not change the existing flat child ledger.
        return {**asdict(self.inputs), "registry_run_id": self.registry_run_id}

    @property
    def tags(self):
        return {"ManagedBy": "molejo-k3s-lab", "LabRun": self.inputs.run_id}

    @property
    def parameter_root(self):
        return f"{self.inputs.parameter_prefix}/{self.registry_run_id}/registry"


@dataclass(frozen=True)
class Config:
    registry: dict
    k3s_version: str
    k3s_sha256: str
    installer_sha256: str
    node_instance_profile: str
    node_ami_id: str
    node_instance_type: str = "t3.small"
    node_disk_gib: int = 16
    pod_cidr: str = "10.42.0.0/16"
    service_cidr: str = "10.43.0.0/16"
    cycle_timeout: int = 3600

    def registry_config(self):
        return RegistryConfig(**self.registry)

    def node_config(self):
        c = self.registry_config()
        return NodeConfig(
            inputs=replace(
                c,
                run_id=c.run_id + "-k3s",
                ami_id=self.node_ami_id,
                instance_profile=self.node_instance_profile,
                instance_type=self.node_instance_type,
                disk_gib=self.node_disk_gib,
            ),
            registry_run_id=c.run_id,
        )

    def validate(self):
        self.registry_config().validate()
        self.node_config().validate()
        if self.node_instance_type != "t3.small":
            raise LabError("initial K3s profile requires t3.small")
        if not 16 <= self.node_disk_gib <= 32:
            raise LabError("K3s root disk must be 16..32 GiB")
        if not isinstance(self.k3s_version, str) or not re.fullmatch(
            r"v1\.\d+\.\d+\+k3s\d+", self.k3s_version
        ):
            raise LabError("K3s requires an exact release version")
        for value in (self.k3s_sha256, self.installer_sha256):
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                raise LabError("K3s binary and installer require SHA256 pins")
        if type(self.cycle_timeout) is not int or not 600 <= self.cycle_timeout <= 7200:
            raise LabError("cycle timeout must be 600..7200 seconds")
        validate_cidrs(self.pod_cidr, self.service_cidr, [])


def validate_cidrs(pod, service, vpc_cidrs):
    try:
        nets = [ipaddress.IPv4Network(c) for c in (pod, service, *vpc_cidrs)]
    except (ValueError, TypeError) as exc:
        raise LabError("invalid IPv4 network") from exc
    if not 16 <= nets[0].prefixlen <= 24 or not 16 <= nets[1].prefixlen <= 24:
        raise LabError("pod and service CIDRs must be /16../24")
    if nets[0].overlaps(nets[1]) or any(a.overlaps(b) for a in nets[:2] for b in nets[2:]):
        raise LabError("pod, service and VPC networks must not overlap")


def registry_binding(instances, groups, ca_sha256, vpc_id, run_id, parameter_root, previous):
    active = [i for i in instances if i["State"]["Name"] == "running"]
    if len(active) != 1 or len(groups) != 1:
        raise LabError("registry must be ready before binding K3s")
    instance = active[0]
    if instance["VpcId"] != vpc_id or groups[0]["VpcId"] != vpc_id:
        raise LabError("registry and K3s must share the selected VPC")
    binding = {
        "version": 1,
        "run_id": run_id,
        "sg_id": groups[0]["GroupId"],
        "endpoint": instance["PrivateIpAddress"] + ":5000",
        "parameter_root": parameter_root,
        "ca_sha256": ca_sha256,
    }
    if previous and previous != binding:
        raise LabError("registry incarnation changed; create a new lab")
    return binding


def validate_registry_rule(rule, tags, registry_sg, node_sgs):
    if not (
        owned({t["Key"]: t["Value"] for t in rule.get("Tags", [])}, tags)
        and rule["GroupId"] == registry_sg
        and not rule["IsEgress"]
        and rule["IpProtocol"] == "tcp"
        and rule.get("FromPort") == 5000
        and rule.get("ToPort") == 5000
        and rule.get("ReferencedGroupInfo", {}).get("GroupId") in node_sgs
        and not rule.get("CidrIpv4")
        and not rule.get("CidrIpv6")
    ):
        raise LabError("registry ingress rule ownership or boundaries changed")


def validate_remote_result(action, result, expected_digest=None):
    fields = {
        "ready": {"node_ready", "system_deployments_ready"},
        "exercise": {"cold_pull", "pod_ready", "image_digest", "clusterip_dns_content"},
        "negative": {"missing_image_classified"},
        "resources": {"no_node_pressure_or_oom", "private_configuration_modes"},
    }
    if not isinstance(result, dict) or set(result) != fields[action]:
        raise LabError("invalid acceptance response fields: " + action)
    for name in fields[action] - {"image_digest"}:
        if result[name] is not True:
            raise LabError("invalid acceptance success value: " + action)
    if action == "exercise" and (
        not isinstance(result["image_digest"], str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", result["image_digest"])
        or result["image_digest"] != expected_digest
    ):
        raise LabError("acceptance image digest mismatch")
    return result
