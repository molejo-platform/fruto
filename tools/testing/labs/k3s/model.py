"""Concrete registry + single-server K3s inputs and pure network decisions."""

import ipaddress
import re
from dataclasses import asdict, dataclass, replace

from tools.testing.labs.registry.model import Config as RegistryConfig
from tools.testing.labs.registry.model import LabError


@dataclass(frozen=True)
class NodeConfig(RegistryConfig):
    registry_run_id: str = ""

    @property
    def tags(self):
        return {"ManagedBy": "molejo-k3s-lab", "LabRun": self.run_id}

    @property
    def parameter_root(self):
        return f"{self.parameter_prefix}/{self.registry_run_id}/registry"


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
            **asdict(
                replace(
                    c,
                    run_id=c.run_id + "-k3s",
                    ami_id=self.node_ami_id,
                    instance_profile=self.node_instance_profile,
                    instance_type=self.node_instance_type,
                    disk_gib=self.node_disk_gib,
                )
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
