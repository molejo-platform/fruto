"""Pure input and ownership rules; no cloud calls."""

import re
from dataclasses import asdict, dataclass


class LabError(Exception):
    """Safe diagnostic: never attach credential values or raw SDK payloads."""


@dataclass(frozen=True)
class Config:
    aws_profile: str
    aws_region: str
    expected_account_id: str
    vpc_id: str
    subnet_id: str
    instance_profile: str
    ami_id: str
    ansible_bucket: str
    parameter_prefix: str
    run_id: str
    registry_image: str
    instance_type: str = "t3.micro"
    disk_gib: int = 12
    local_port: int = 15000
    timeout: int = 900

    def validate(self):
        integer_fields = {"disk_gib", "local_port", "timeout"}
        for key, value in asdict(self).items():
            if key in integer_fields:
                if type(value) is not int:
                    raise LabError(f"invalid integer input: {key}")
            elif not isinstance(value, str) or not value or any(c.isspace() for c in value):
                raise LabError(f"invalid input: {key}")
        patterns = {
            "expected_account_id": r"\d{12}",
            "run_id": r"[a-z][a-z0-9-]{5,39}",
            "vpc_id": r"vpc-[a-f0-9]+",
            "subnet_id": r"subnet-[a-f0-9]+",
            "ami_id": r"ami-[a-f0-9]+",
            "instance_profile": r"[\w+=,.@-]+",
            "parameter_prefix": r"/[a-zA-Z0-9_./-]+",
            "registry_image": r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}",
        }
        for key, pattern in patterns.items():
            if not re.fullmatch(pattern, getattr(self, key)):
                raise LabError(f"invalid input: {key}")
        if self.parameter_prefix.endswith("/") or "//" in self.parameter_prefix:
            raise LabError("parameter prefix must not end with / or contain //")
        if self.instance_type not in {"t3.micro", "t3.small"}:
            raise LabError("supported instance types: t3.micro, t3.small")
        if not 8 <= self.disk_gib <= 32 or not 60 <= self.timeout <= 3600:
            raise LabError("disk must be 8..32 GiB; timeout must be 60..3600 seconds")
        if not 1024 <= self.local_port <= 65535:
            raise LabError("local port must be 1024..65535")

    @property
    def parameter_root(self):
        return f"{self.parameter_prefix}/{self.run_id}/registry"

    @property
    def tags(self):
        return {"ManagedBy": "molejo-registry-lab", "LabRun": self.run_id}


def owned(tags, expected_tags):
    return all(tags.get(k) == v for k, v in expected_tags.items())


def public_route(routes, gateways):
    return any(
        r.get("DestinationCidrBlock") == "0.0.0.0/0"
        and r.get("State") == "active"
        and r.get("GatewayId") in gateways
        for r in routes
    )


def recovery_candidates(instances, groups):
    active = [i for i in instances if i["State"]["Name"] != "terminated"]
    if len(active) > 1 or len(groups) > 1:
        raise LabError("ambiguous ownership: multiple instances/security groups")
    return active, groups
