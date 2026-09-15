"""Strict, side-effect-free contracts for the aws-fargate-k3s composition."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, ClassVar

COMPOSITION = "aws-fargate-k3s"
CONFIG_SCHEMA_VERSION = 1
LOCATOR_SCHEMA_VERSION = 2
RESOLVED_SCHEMA_VERSION = 1
CONTROL_SCHEMA_VERSION = 1
ENVIRONMENT_RECORD_SCHEMA_VERSION = 1
OPERATION_RECORD_SCHEMA_VERSION = 1
STAGES = (
    "environment",
    "registry",
    "database",
    "control_plane_host",
    "control_plane",
    "cluster",
    "runtime",
    "stateless_application",
    "stateful_application",
)

_ACCOUNT_RE = re.compile(r"\d{12}")
_ENVIRONMENT_ID_RE = re.compile(r"[a-z2-7]{5}")
_REGION_RE = re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-\d")
_S3_BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_DYNAMODB_TABLE_RE = re.compile(r"[A-Za-z0-9_.-]{3,255}")
_SHA256_RE = re.compile(r"[a-f0-9]{64}")
_SECRET_KEYS = {"password", "secret", "token", "database_url", "private_key"}


@dataclass(frozen=True, order=True)
class ValidationIssue:
    path: str
    code: str
    message: str


class ContractError(ValueError):
    """Aggregated safe validation errors without received values."""

    def __init__(self, issues: list[ValidationIssue] | tuple[ValidationIssue, ...]):
        self.issues = tuple(sorted(issues, key=lambda issue: (issue.path, issue.code)))
        super().__init__("; ".join(f"{i.path}: {i.code}: {i.message}" for i in self.issues))


class EnvironmentOperationError(RuntimeError):
    """Safe operational failure for this composition."""


class _Pairs(list):
    pass


def decode_json(document: str) -> dict[str, Any]:
    """Decode JSON while preserving enough information to reject duplicate keys."""
    try:
        value = json.loads(document, object_pairs_hook=_Pairs)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ContractError(
            [_issue("$", "invalid_json", "expected a valid JSON document")]
        ) from exc

    issues: list[ValidationIssue] = []

    def convert(item: Any, path: str) -> Any:
        if isinstance(item, _Pairs):
            result: dict[str, Any] = {}
            for key, child in item:
                child_path = f"{path}.{key}"
                if key in result:
                    issues.append(
                        _issue(child_path, "duplicate_field", "field occurs more than once")
                    )
                else:
                    result[key] = convert(child, child_path)
            return result
        if isinstance(item, list):
            return [convert(child, f"{path}[{index}]") for index, child in enumerate(item)]
        return item

    converted = convert(value, "$")
    if issues:
        raise ContractError(issues)
    if not isinstance(converted, dict):
        raise ContractError([_issue("$", "invalid_type", "expected an object")])
    return converted


def _issue(path: str, code: str, message: str) -> ValidationIssue:
    return ValidationIssue(path=path, code=code, message=message)


def _raise_if_issues(issues: list[ValidationIssue]) -> None:
    if issues:
        raise ContractError(issues)


class _Reader:
    def __init__(self, value: Any, path: str, allowed: set[str], issues: list[ValidationIssue]):
        self.path = path
        self.issues = issues
        if not isinstance(value, dict):
            issues.append(_issue(path, "invalid_type", "expected an object"))
            self.value: dict[str, Any] = {}
            return
        self.value = value
        for key in sorted(set(value) - allowed):
            issues.append(_issue(f"{path}.{key}", "unknown_field", "field is not supported"))

    def raw(self, name: str, *, required: bool = True) -> Any:
        if name not in self.value:
            if required:
                self.issues.append(
                    _issue(f"{self.path}.{name}", "missing_field", "field is required")
                )
            return None
        return self.value[name]

    def text(
        self,
        name: str,
        *,
        required: bool = True,
        pattern: re.Pattern[str] | None = None,
    ) -> str:
        value = self.raw(name, required=required)
        if value is None and not required:
            return ""
        if not isinstance(value, str):
            if name in self.value:
                self.issues.append(
                    _issue(f"{self.path}.{name}", "invalid_type", "expected a string")
                )
            return ""
        if not value or (pattern is not None and pattern.fullmatch(value) is None):
            self.issues.append(
                _issue(f"{self.path}.{name}", "invalid_value", "string has an invalid format")
            )
        return value

    def integer(self, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
        value = self.raw(name)
        if type(value) is not int:
            if name in self.value:
                self.issues.append(
                    _issue(f"{self.path}.{name}", "invalid_type", "expected an integer")
                )
            return 0
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            self.issues.append(
                _issue(
                    f"{self.path}.{name}", "invalid_value", "integer is outside the allowed range"
                )
            )
        return value

    def boolean(self, name: str) -> bool:
        value = self.raw(name)
        if type(value) is not bool:
            if name in self.value:
                self.issues.append(
                    _issue(f"{self.path}.{name}", "invalid_type", "expected a boolean")
                )
            return False
        return value


def _scan_secret_material(value: Any, path: str, issues: list[ValidationIssue]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key in _SECRET_KEYS:
                issues.append(
                    _issue(
                        child_path,
                        "secret_material_forbidden",
                        "configuration must contain a reference",
                    )
                )
            _scan_secret_material(child, child_path, issues)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _scan_secret_material(child, f"{path}[{index}]", issues)


def _check_version(reader: _Reader, supported_version: int) -> int:
    version = reader.integer("schema_version", minimum=1)
    if type(reader.value.get("schema_version")) is int and version != supported_version:
        reader.issues.append(
            _issue(
                f"{reader.path}.schema_version",
                "unsupported_schema_version",
                "schema version is not supported",
            )
        )
    return version


def _check_literal(reader: _Reader, name: str, expected: str, *, option: bool = False) -> str:
    value = reader.text(name)
    if value and value != expected:
        code = "unsupported_option" if option else "invalid_value"
        reader.issues.append(_issue(f"{reader.path}.{name}", code, "value is not supported"))
    return value


def _optional_object(reader: _Reader, name: str) -> dict[str, Any] | None:
    if name not in reader.value:
        return None
    value = reader.value[name]
    if not isinstance(value, dict):
        reader.issues.append(_issue(f"{reader.path}.{name}", "invalid_type", "expected an object"))
        return {}
    return value


@dataclass(frozen=True)
class EnvironmentConfig:
    owner: str
    expires_at: str


@dataclass(frozen=True)
class AwsConfig:
    account_id: str
    region: str


@dataclass(frozen=True)
class BackendConfig:
    records_bucket: str
    records_region: str
    lock_table: str
    state_prefix: str


@dataclass(frozen=True)
class RegistryConfig:
    type: str


@dataclass(frozen=True)
class ArtifactsConfig:
    source_revision: str
    image_platform: str


@dataclass(frozen=True)
class SubnetConfig:
    subnet_id: str
    availability_zone: str


@dataclass(frozen=True)
class NetworkConfig:
    vpc_id: str
    public_subnets: tuple[SubnetConfig, ...]


@dataclass(frozen=True)
class DatabaseConfig:
    postgres_version: str
    instance_class: str
    storage_gib: int
    multi_az: bool


@dataclass(frozen=True)
class DomainConfig:
    type: str
    base_domain: str
    hosted_zone_id: str
    certificate_arn: str


@dataclass(frozen=True)
class ControlPlaneHostConfig:
    type: str
    architecture: str
    cpu: int
    memory_mib: int
    log_retention_days: int


@dataclass(frozen=True)
class ControlPlaneConfig:
    replicas: int


@dataclass(frozen=True)
class ClusterConfig:
    type: str
    ami_id: str
    architecture: str
    instance_type: str
    root_disk_gib: int
    k3s_version: str
    credential_provider_version: str


@dataclass(frozen=True)
class StatefulApplicationConfig:
    authorized_cidr: str


@dataclass(frozen=True)
class CompositionConfig:
    schema_version: int
    composition: str
    environment: EnvironmentConfig
    aws: AwsConfig
    backend: BackendConfig
    evidence_retention_days: int
    registry: RegistryConfig | None = None
    artifacts: ArtifactsConfig | None = None
    network: NetworkConfig | None = None
    database: DatabaseConfig | None = None
    domain: DomainConfig | None = None
    control_plane_host: ControlPlaneHostConfig | None = None
    control_plane: ControlPlaneConfig | None = None
    cluster: ClusterConfig | None = None
    stateful_application: StatefulApplicationConfig | None = None

    @classmethod
    def from_json(cls, document: str) -> CompositionConfig:
        return cls.from_dict(decode_json(document))

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> CompositionConfig:
        issues: list[ValidationIssue] = []
        _scan_secret_material(value, "$", issues)
        root = _Reader(
            value,
            "$",
            {
                "schema_version",
                "composition",
                "environment",
                "aws",
                "backend",
                "evidence_retention_days",
                "registry",
                "artifacts",
                "network",
                "database",
                "domain",
                "control_plane_host",
                "control_plane",
                "cluster",
                "stateful_application",
            },
            issues,
        )
        version = _check_version(root, CONFIG_SCHEMA_VERSION)
        composition = _check_literal(root, "composition", COMPOSITION)
        retention = root.integer("evidence_retention_days", minimum=1, maximum=30)

        environment = _parse_environment(root.raw("environment"), "$.environment", issues)
        aws = _parse_aws(root.raw("aws"), "$.aws", issues)
        backend = _parse_backend(root.raw("backend"), "$.backend", issues)
        registry = _parse_optional(root, "registry", _parse_registry, issues)
        artifacts = _parse_optional(root, "artifacts", _parse_artifacts, issues)
        network = _parse_optional(root, "network", _parse_network, issues)
        database = _parse_optional(root, "database", _parse_database, issues)
        domain = _parse_optional(root, "domain", _parse_domain, issues)
        host = _parse_optional(root, "control_plane_host", _parse_host, issues)
        control_plane = _parse_optional(root, "control_plane", _parse_control_plane, issues)
        cluster = _parse_optional(root, "cluster", _parse_cluster, issues)
        stateful_application = _parse_optional(
            root, "stateful_application", _parse_stateful_application, issues
        )

        if (
            host
            and artifacts
            and host.architecture != _platform_architecture(artifacts.image_platform)
        ):
            issues.append(
                _issue(
                    "$.control_plane_host.architecture",
                    "unsupported_combination",
                    "host architecture must match the image platform",
                )
            )
        if (
            cluster
            and artifacts
            and cluster.architecture != _platform_architecture(artifacts.image_platform)
        ):
            issues.append(
                _issue(
                    "$.cluster.architecture",
                    "unsupported_combination",
                    "cluster architecture must match the image platform",
                )
            )
        if domain and aws:
            arn_parts = domain.certificate_arn.split(":")
            if len(arn_parts) == 6:
                if arn_parts[3] != aws.region:
                    issues.append(
                        _issue(
                            "$.domain.certificate_arn",
                            "reference_mismatch",
                            "certificate region does not match the AWS target",
                        )
                    )
                if arn_parts[4] != aws.account_id:
                    issues.append(
                        _issue(
                            "$.domain.certificate_arn",
                            "reference_mismatch",
                            "certificate account does not match the AWS target",
                        )
                    )

        _raise_if_issues(issues)
        return cls(
            schema_version=version,
            composition=composition,
            environment=environment,
            aws=aws,
            backend=backend,
            evidence_retention_days=retention,
            registry=registry,
            artifacts=artifacts,
            network=network,
            database=database,
            domain=domain,
            control_plane_host=host,
            control_plane=control_plane,
            cluster=cluster,
            stateful_application=stateful_application,
        )

    def to_dict(self) -> dict[str, Any]:
        return _without_none(asdict(self))


def _parse_optional(reader: _Reader, name: str, parser, issues: list[ValidationIssue]):
    value = _optional_object(reader, name)
    if value is None:
        return None
    return parser(value, f"$.{name}", issues)


def _parse_environment(value: Any, path: str, issues: list[ValidationIssue]) -> EnvironmentConfig:
    reader = _Reader(value, path, {"owner", "expires_at"}, issues)
    owner = reader.text("owner")
    expires_at = reader.text("expires_at")
    if expires_at:
        try:
            parsed = datetime.fromisoformat(expires_at)
            if not expires_at.endswith("Z") or parsed.utcoffset() is None:
                raise ValueError
        except ValueError:
            issues.append(_issue(f"{path}.expires_at", "invalid_value", "expected RFC 3339 UTC"))
    return EnvironmentConfig(owner=owner, expires_at=expires_at)


def _parse_aws(value: Any, path: str, issues: list[ValidationIssue]) -> AwsConfig:
    reader = _Reader(value, path, {"account_id", "region"}, issues)
    return AwsConfig(
        account_id=reader.text("account_id", pattern=_ACCOUNT_RE),
        region=reader.text("region", pattern=_REGION_RE),
    )


def _parse_backend(value: Any, path: str, issues: list[ValidationIssue]) -> BackendConfig:
    reader = _Reader(
        value, path, {"records_bucket", "records_region", "lock_table", "state_prefix"}, issues
    )
    state_prefix = reader.text("state_prefix")
    if state_prefix and (
        state_prefix.startswith("/") or not state_prefix.endswith("/") or "//" in state_prefix
    ):
        issues.append(
            _issue(
                f"{path}.state_prefix",
                "invalid_value",
                "expected a relative prefix ending in slash",
            )
        )
    return BackendConfig(
        records_bucket=reader.text("records_bucket", pattern=_S3_BUCKET_RE),
        records_region=reader.text("records_region", pattern=_REGION_RE),
        lock_table=reader.text("lock_table", pattern=_DYNAMODB_TABLE_RE),
        state_prefix=state_prefix,
    )


def _parse_registry(value: Any, path: str, issues: list[ValidationIssue]) -> RegistryConfig:
    reader = _Reader(value, path, {"type"}, issues)
    return RegistryConfig(type=_check_literal(reader, "type", "ecr", option=True))


def _parse_artifacts(value: Any, path: str, issues: list[ValidationIssue]) -> ArtifactsConfig:
    reader = _Reader(value, path, {"source_revision", "image_platform"}, issues)
    revision = reader.text("source_revision", pattern=re.compile(r"[a-f0-9]{40}"))
    platform = _check_literal(reader, "image_platform", "linux/arm64", option=True)
    return ArtifactsConfig(source_revision=revision, image_platform=platform)


def _parse_network(value: Any, path: str, issues: list[ValidationIssue]) -> NetworkConfig:
    reader = _Reader(value, path, {"vpc_id", "public_subnets"}, issues)
    vpc_id = reader.text("vpc_id", pattern=re.compile(r"vpc-[a-f0-9]+"))
    raw_subnets = reader.raw("public_subnets")
    subnets: list[SubnetConfig] = []
    if not isinstance(raw_subnets, list):
        if raw_subnets is not None:
            issues.append(_issue(f"{path}.public_subnets", "invalid_type", "expected an array"))
    else:
        for index, raw_subnet in enumerate(raw_subnets):
            subnet_path = f"{path}.public_subnets[{index}]"
            subnet_reader = _Reader(
                raw_subnet, subnet_path, {"subnet_id", "availability_zone"}, issues
            )
            subnets.append(
                SubnetConfig(
                    subnet_id=subnet_reader.text(
                        "subnet_id", pattern=re.compile(r"subnet-[a-f0-9]+")
                    ),
                    availability_zone=subnet_reader.text(
                        "availability_zone", pattern=re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-\d[a-z]")
                    ),
                )
            )
        if len(subnets) < 2 or len({subnet.availability_zone for subnet in subnets}) < 2:
            issues.append(
                _issue(
                    f"{path}.public_subnets",
                    "unsupported_combination",
                    "at least two subnets in distinct availability zones are required",
                )
            )
    return NetworkConfig(vpc_id=vpc_id, public_subnets=tuple(subnets))


def _parse_database(value: Any, path: str, issues: list[ValidationIssue]) -> DatabaseConfig:
    reader = _Reader(
        value, path, {"postgres_version", "instance_class", "storage_gib", "multi_az"}, issues
    )
    instance_class = reader.text("instance_class")
    if instance_class and instance_class != "db.t4g.micro":
        issues.append(
            _issue(
                f"{path}.instance_class", "unsupported_option", "database class is not supported"
            )
        )
    multi_az = reader.boolean("multi_az")
    if multi_az is True:
        issues.append(_issue(f"{path}.multi_az", "unsupported_option", "multi-AZ is not supported"))
    return DatabaseConfig(
        postgres_version=reader.text("postgres_version", pattern=re.compile(r"\d+\.\d+")),
        instance_class=instance_class,
        storage_gib=reader.integer("storage_gib", minimum=20, maximum=20),
        multi_az=multi_az,
    )


def _parse_domain(value: Any, path: str, issues: list[ValidationIssue]) -> DomainConfig:
    reader = _Reader(
        value, path, {"type", "base_domain", "hosted_zone_id", "certificate_arn"}, issues
    )
    return DomainConfig(
        type=_check_literal(reader, "type", "public_aws", option=True),
        base_domain=reader.text("base_domain", pattern=re.compile(r"[a-z0-9.-]+\.[a-z]{2,}")),
        hosted_zone_id=reader.text("hosted_zone_id", pattern=re.compile(r"Z[A-Z0-9]+")),
        certificate_arn=reader.text(
            "certificate_arn",
            pattern=re.compile(
                r"arn:aws(?:-us-gov)?:acm:[a-z0-9-]+:\d{12}:certificate/[a-zA-Z0-9-]+"
            ),
        ),
    )


def _parse_host(value: Any, path: str, issues: list[ValidationIssue]) -> ControlPlaneHostConfig:
    reader = _Reader(
        value, path, {"type", "architecture", "cpu", "memory_mib", "log_retention_days"}, issues
    )
    architecture = _check_literal(reader, "architecture", "arm64", option=True)
    return ControlPlaneHostConfig(
        type=_check_literal(reader, "type", "ecs_fargate", option=True),
        architecture=architecture,
        cpu=reader.integer("cpu", minimum=512, maximum=512),
        memory_mib=reader.integer("memory_mib", minimum=1024, maximum=1024),
        log_retention_days=reader.integer("log_retention_days", minimum=1, maximum=30),
    )


def _parse_control_plane(
    value: Any, path: str, issues: list[ValidationIssue]
) -> ControlPlaneConfig:
    reader = _Reader(value, path, {"replicas"}, issues)
    replicas = reader.integer("replicas", minimum=1, maximum=1)
    return ControlPlaneConfig(replicas=replicas)


def _parse_cluster(value: Any, path: str, issues: list[ValidationIssue]) -> ClusterConfig:
    reader = _Reader(
        value,
        path,
        {
            "type",
            "ami_id",
            "architecture",
            "instance_type",
            "root_disk_gib",
            "k3s_version",
            "credential_provider_version",
        },
        issues,
    )
    architecture = _check_literal(reader, "architecture", "arm64", option=True)
    return ClusterConfig(
        type=_check_literal(reader, "type", "ec2_k3s", option=True),
        ami_id=reader.text("ami_id", pattern=re.compile(r"ami-[a-f0-9]+")),
        architecture=architecture,
        instance_type=_check_literal(reader, "instance_type", "t4g.small", option=True),
        root_disk_gib=reader.integer("root_disk_gib", minimum=20, maximum=20),
        k3s_version=reader.text("k3s_version", pattern=re.compile(r"v1\.\d+\.\d+\+k3s\d+")),
        credential_provider_version=reader.text(
            "credential_provider_version", pattern=re.compile(r"v\d+\.\d+\.\d+")
        ),
    )


def _parse_stateful_application(
    value: Any, path: str, issues: list[ValidationIssue]
) -> StatefulApplicationConfig:
    reader = _Reader(value, path, {"authorized_cidr"}, issues)
    authorized_cidr = reader.text("authorized_cidr")
    if authorized_cidr:
        try:
            network = ipaddress.ip_network(authorized_cidr, strict=True)
            if network.version != 4 or network.prefixlen != 32:
                raise ValueError
        except ValueError:
            issues.append(
                _issue(
                    f"{path}.authorized_cidr",
                    "invalid_value",
                    "expected one authorized public IPv4 /32",
                )
            )
    return StatefulApplicationConfig(authorized_cidr=authorized_cidr)


def _platform_architecture(platform: str) -> str:
    return platform.removeprefix("linux/")


def _without_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_none(child) for key, child in value.items() if child is not None}
    if isinstance(value, (list, tuple)):
        return [_without_none(child) for child in value]
    return value


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def document_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def environment_state_key(state_prefix: str, environment_id: str) -> str:
    return f"{state_prefix}molejo/{environment_id}/environment/terraform.tfstate"


def stage_state_key(state_prefix: str, environment_id: str, stage: str) -> str:
    if stage not in STAGES:
        raise EnvironmentOperationError("state stage is not supported")
    return f"{state_prefix}molejo/{environment_id}/{stage}/terraform.tfstate"


@dataclass(frozen=True)
class EnvironmentIdentity:
    environment_id: str
    account_id: str
    region: str

    def validate(self, path: str = "$.identity") -> None:
        issues: list[ValidationIssue] = []
        for name, value, pattern in (
            ("environment_id", self.environment_id, _ENVIRONMENT_ID_RE),
            ("account_id", self.account_id, _ACCOUNT_RE),
            ("region", self.region, _REGION_RE),
        ):
            if not isinstance(value, str):
                issues.append(_issue(f"{path}.{name}", "invalid_type", "expected a string"))
            elif pattern.fullmatch(value) is None:
                issues.append(
                    _issue(f"{path}.{name}", "invalid_value", "string has an invalid format")
                )
        _raise_if_issues(issues)

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class EnvironmentLocator:
    schema_version: int
    composition: str
    environment_id: str
    expected_account_id: str
    records_bucket: str
    records_region: str
    lock_table: str

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> EnvironmentLocator:
        issues: list[ValidationIssue] = []
        reader = _Reader(
            value,
            "$",
            {
                "schema_version",
                "composition",
                "environment_id",
                "expected_account_id",
                "records_bucket",
                "records_region",
                "lock_table",
            },
            issues,
        )
        version = _check_version(reader, LOCATOR_SCHEMA_VERSION)
        composition = _check_literal(reader, "composition", COMPOSITION)
        environment_id = reader.text("environment_id", pattern=_ENVIRONMENT_ID_RE)
        account_id = reader.text("expected_account_id", pattern=_ACCOUNT_RE)
        bucket = reader.text("records_bucket")
        region = reader.text("records_region", pattern=_REGION_RE)
        lock_table = reader.text("lock_table")
        _raise_if_issues(issues)
        return cls(version, composition, environment_id, account_id, bucket, region, lock_table)

    @property
    def record_key(self) -> str:
        return f"tests/molejo/environments/{self.environment_id}/environment.json"

    @property
    def control_key(self) -> str:
        return f"molejo-env/{self.environment_id}"

    def operation_key(self, operation_id: str) -> str:
        return f"tests/molejo/environments/{self.environment_id}/operations/{operation_id}.json"

    @property
    def delivery_key(self) -> str:
        return f"tests/molejo/environments/{self.environment_id}/artifacts/delivery.json"

    def evidence_key(self, stage: str) -> str:
        if stage not in STAGES:
            raise EnvironmentOperationError("evidence stage is not supported")
        return f"tests/molejo/environments/{self.environment_id}/checks/{stage}.json"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EnvironmentRecord:
    schema_version: int
    record_type: str
    composition: str
    identity: EnvironmentIdentity
    owner: str
    expires_at: str
    evidence_retention_days: int
    completed_through: str
    resolved_config: dict[str, Any]
    config_sha256: str
    state_keys: dict[str, str]
    created_at: str

    @classmethod
    def from_dict(
        cls, value: Any, expected_locator: EnvironmentLocator | None = None
    ) -> EnvironmentRecord:
        issues: list[ValidationIssue] = []
        reader = _Reader(
            value,
            "$",
            {
                "schema_version",
                "record_type",
                "composition",
                "identity",
                "owner",
                "expires_at",
                "evidence_retention_days",
                "completed_through",
                "resolved_config",
                "config_sha256",
                "state_keys",
                "created_at",
            },
            issues,
        )
        version = _check_version(reader, ENVIRONMENT_RECORD_SCHEMA_VERSION)
        record_type = _check_literal(reader, "record_type", "environment")
        composition = _check_literal(reader, "composition", COMPOSITION)
        identity_value = reader.raw("identity")
        identity_reader = _Reader(
            identity_value, "$.identity", {"environment_id", "account_id", "region"}, issues
        )
        identity = EnvironmentIdentity(
            identity_reader.text("environment_id", pattern=_ENVIRONMENT_ID_RE),
            identity_reader.text("account_id", pattern=_ACCOUNT_RE),
            identity_reader.text("region", pattern=_REGION_RE),
        )
        owner = reader.text("owner")
        expires_at = reader.text("expires_at")
        retention = reader.integer("evidence_retention_days", minimum=1, maximum=30)
        through = reader.text("completed_through")
        if through and through not in STAGES:
            issues.append(
                _issue("$.completed_through", "unsupported_option", "stage is not supported")
            )
        resolved_config = reader.raw("resolved_config")
        if not isinstance(resolved_config, dict):
            if resolved_config is not None:
                issues.append(_issue("$.resolved_config", "invalid_type", "expected an object"))
            resolved_config = {}
        config_sha256 = reader.text("config_sha256", pattern=_SHA256_RE)
        state_keys_value = reader.raw("state_keys")
        state_reader = _Reader(state_keys_value, "$.state_keys", set(STAGES), issues)
        state_keys = {
            stage: state_reader.text(stage, required=False)
            for stage in STAGES
            if stage in state_reader.value
        }
        if "environment" not in state_keys:
            issues.append(_issue("$.state_keys.environment", "missing_field", "field is required"))
        created_at = reader.text("created_at")
        for path, timestamp in (("$.expires_at", expires_at), ("$.created_at", created_at)):
            _validate_utc(timestamp, path, issues)
        if resolved_config and document_sha256(resolved_config) != config_sha256:
            issues.append(_issue("$.config_sha256", "reference_mismatch", "config digest differs"))
        if resolved_config:
            try:
                config = CompositionConfig.from_dict(resolved_config)
            except ContractError as exc:
                issues.extend(
                    _issue(f"$.resolved_config{issue.path[1:]}", issue.code, issue.message)
                    for issue in exc.issues
                )
            else:
                required_stages = STAGES[: STAGES.index(through) + 1] if through in STAGES else ()
                for path, actual, expected in (
                    ("$.identity.account_id", identity.account_id, config.aws.account_id),
                    ("$.identity.region", identity.region, config.aws.region),
                    ("$.owner", owner, config.environment.owner),
                    ("$.expires_at", expires_at, config.environment.expires_at),
                    (
                        "$.evidence_retention_days",
                        retention,
                        config.evidence_retention_days,
                    ),
                ):
                    if actual != expected:
                        issues.append(
                            _issue(path, "reference_mismatch", "record differs from configuration")
                        )
                for stage in required_stages:
                    if stage not in state_keys:
                        issues.append(
                            _issue(
                                f"$.state_keys.{stage}",
                                "missing_field",
                                "state key is required through completed stage",
                            )
                        )
                for stage, actual in state_keys.items():
                    expected_key = stage_state_key(
                        config.backend.state_prefix, identity.environment_id, stage
                    )
                    if actual != expected_key:
                        issues.append(
                            _issue(
                                f"$.state_keys.{stage}",
                                "reference_mismatch",
                                "state key differs from resolved backend",
                            )
                        )
        if expected_locator is not None:
            for path, actual, expected in (
                (
                    "$.identity.environment_id",
                    identity.environment_id,
                    expected_locator.environment_id,
                ),
                (
                    "$.identity.account_id",
                    identity.account_id,
                    expected_locator.expected_account_id,
                ),
            ):
                if actual != expected:
                    issues.append(_issue(path, "reference_mismatch", "record identity differs"))
            if resolved_config:
                backend = resolved_config.get("backend", {})
                for path, actual, expected in (
                    (
                        "$.resolved_config.backend.records_bucket",
                        backend.get("records_bucket"),
                        expected_locator.records_bucket,
                    ),
                    (
                        "$.resolved_config.backend.records_region",
                        backend.get("records_region"),
                        expected_locator.records_region,
                    ),
                    (
                        "$.resolved_config.backend.lock_table",
                        backend.get("lock_table"),
                        expected_locator.lock_table,
                    ),
                ):
                    if actual != expected:
                        issues.append(_issue(path, "reference_mismatch", "record backend differs"))
        _raise_if_issues(issues)
        return cls(
            version,
            record_type,
            composition,
            identity,
            owner,
            expires_at,
            retention,
            through,
            resolved_config,
            config_sha256,
            state_keys,
            created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return _without_none(asdict(self))


@dataclass(frozen=True)
class OperationRecord:
    schema_version: int
    record_type: str
    operation_id: str
    environment_id: str
    action: str
    status: str
    phase: str
    started_at: str
    updated_at: str
    error: str | None = None

    @classmethod
    def from_dict(cls, value: Any, expected_environment_id: str) -> OperationRecord:
        issues: list[ValidationIssue] = []
        reader = _Reader(
            value,
            "$",
            {
                "schema_version",
                "record_type",
                "operation_id",
                "environment_id",
                "action",
                "status",
                "phase",
                "started_at",
                "updated_at",
                "error",
            },
            issues,
        )
        version = _check_version(reader, OPERATION_RECORD_SCHEMA_VERSION)
        record_type = _check_literal(reader, "record_type", "operation")
        operation_id = reader.text("operation_id", pattern=re.compile(r"[a-f0-9]{32}"))
        environment_id = reader.text("environment_id", pattern=_ENVIRONMENT_ID_RE)
        action = reader.text("action")
        if action and action not in {"setup", "teardown"}:
            issues.append(_issue("$.action", "unsupported_option", "action is not supported"))
        status = reader.text("status")
        if status and status not in {"running", "succeeded", "failed"}:
            issues.append(_issue("$.status", "unsupported_option", "status is not supported"))
        phase = reader.text("phase")
        started_at = reader.text("started_at")
        updated_at = reader.text("updated_at")
        error = None
        if "error" in reader.value:
            error = reader.text("error")
        for path, timestamp in (("$.started_at", started_at), ("$.updated_at", updated_at)):
            _validate_utc(timestamp, path, issues)
        if environment_id and environment_id != expected_environment_id:
            issues.append(
                _issue("$.environment_id", "reference_mismatch", "operation environment differs")
            )
        _raise_if_issues(issues)
        return cls(
            version,
            record_type,
            operation_id,
            environment_id,
            action,
            status,
            phase,
            started_at,
            updated_at,
            error,
        )

    def to_dict(self) -> dict[str, Any]:
        return _without_none(asdict(self))


def _validate_utc(value: str, path: str, issues: list[ValidationIssue]) -> None:
    if not value:
        return
    try:
        parsed = datetime.fromisoformat(value)
        if not value.endswith("Z") or parsed.utcoffset() is None:
            raise ValueError
    except ValueError:
        issues.append(_issue(path, "invalid_value", "expected RFC 3339 UTC"))


@dataclass(frozen=True)
class LifecycleEntry:
    logical_resource: str
    stage: str
    lifecycle_scope: str
    created_by: str
    consumed_by: tuple[str, ...]
    on_environment_teardown: str


@dataclass(frozen=True)
class ResolvedComposition:
    schema_version: int
    composition: str
    identity: EnvironmentIdentity
    through: str
    stages: tuple[str, ...]
    lifecycle: tuple[LifecycleEntry, ...]
    config: CompositionConfig

    def to_dict(self) -> dict[str, Any]:
        return _without_none(asdict(self))


_STAGE_SECTIONS = {
    "registry": ("registry", "artifacts"),
    "database": ("network", "database"),
    "control_plane_host": ("domain", "control_plane_host"),
    "control_plane": ("control_plane",),
    "cluster": ("cluster",),
    "runtime": ("control_plane", "cluster"),
    "stateless_application": ("domain", "control_plane", "cluster"),
    "stateful_application": (
        "domain",
        "control_plane",
        "cluster",
        "stateful_application",
    ),
}

_LIFECYCLE = (
    LifecycleEntry(
        "records_bucket", "environment", "provided", "foundation", ("composition",), "preserve"
    ),
    LifecycleEntry(
        "lock_table", "environment", "provided", "foundation", ("composition",), "preserve"
    ),
    LifecycleEntry(
        "vpc",
        "database",
        "provided",
        "foundation",
        (
            "database",
            "control_plane_host",
            "cluster",
            "runtime",
            "stateless_application",
            "stateful_application",
        ),
        "preserve",
    ),
    LifecycleEntry(
        "public_subnets",
        "database",
        "provided",
        "foundation",
        ("database", "control_plane_host", "control_plane", "cluster", "stateful_application"),
        "preserve",
    ),
    LifecycleEntry(
        "ecr_repositories",
        "registry",
        "environment",
        "registry",
        ("artifact_publisher", "control_plane", "cluster", "stateful_application"),
        "delete",
    ),
    LifecycleEntry("database", "database", "environment", "database", ("control_plane",), "delete"),
    LifecycleEntry(
        "hosted_zone",
        "control_plane_host",
        "provided",
        "foundation",
        ("control_plane_host", "stateless_application", "stateful_application"),
        "preserve",
    ),
    LifecycleEntry(
        "certificate",
        "control_plane_host",
        "provided",
        "foundation",
        ("control_plane_host", "stateless_application", "stateful_application"),
        "preserve",
    ),
    LifecycleEntry(
        "control_plane_host",
        "control_plane_host",
        "environment",
        "control_plane_host",
        ("control_plane", "runtime", "stateless_application", "stateful_application"),
        "delete",
    ),
    LifecycleEntry(
        "control_plane_service",
        "control_plane",
        "environment",
        "control_plane",
        ("molejoctl", "console", "cluster_agent", "stateless_application", "stateful_application"),
        "delete",
    ),
    LifecycleEntry(
        "cluster_host",
        "cluster",
        "environment",
        "cluster",
        (
            "installer",
            "substrate_checks",
            "runtime",
            "stateless_application",
            "stateful_application",
        ),
        "delete",
    ),
    LifecycleEntry(
        "runtime_channel",
        "runtime",
        "environment",
        "runtime",
        ("control_plane", "cluster_agent", "stateless_application", "stateful_application"),
        "delete",
    ),
    LifecycleEntry(
        "application_edge",
        "stateless_application",
        "environment",
        "stateless_application",
        ("conformance",),
        "delete",
    ),
    LifecycleEntry(
        "stateful_application",
        "stateful_application",
        "environment",
        "stateful_application",
        ("stateful_acceptance",),
        "delete",
    ),
)


def resolve(
    config: CompositionConfig, through: str, identity: EnvironmentIdentity
) -> ResolvedComposition:
    issues: list[ValidationIssue] = []
    if through not in STAGES:
        issues.append(_issue("$.through", "unsupported_option", "stage is not supported"))
        _raise_if_issues(issues)
    identity.validate()
    if identity.account_id != config.aws.account_id:
        issues.append(
            _issue(
                "$.identity.account_id",
                "reference_mismatch",
                "identity does not match configuration",
            )
        )
    if identity.region != config.aws.region:
        issues.append(
            _issue(
                "$.identity.region", "reference_mismatch", "identity does not match configuration"
            )
        )
    stage_index = STAGES.index(through)
    stages = STAGES[: stage_index + 1]
    for stage in stages:
        for section in _STAGE_SECTIONS.get(stage, ()):
            if getattr(config, section) is None:
                issues.append(
                    _issue(
                        f"$.{section}", "dependency_missing", f"section is required through {stage}"
                    )
                )
    _raise_if_issues(issues)
    lifecycle = tuple(entry for entry in _LIFECYCLE if STAGES.index(entry.stage) <= stage_index)
    return ResolvedComposition(
        schema_version=RESOLVED_SCHEMA_VERSION,
        composition=COMPOSITION,
        identity=identity,
        through=through,
        stages=stages,
        lifecycle=lifecycle,
        config=config,
    )


@dataclass(frozen=True)
class SecretRef:
    type: str
    name: str
    version: int

    @classmethod
    def from_dict(cls, value: Any, path: str, environment_id: str) -> SecretRef:
        issues: list[ValidationIssue] = []
        reader = _Reader(value, path, {"type", "name", "version"}, issues)
        ref_type = _check_literal(reader, "type", "ssm_secure_string", option=True)
        name = reader.text("name")
        version = reader.integer("version", minimum=1)
        prefix = f"/molejo/labs/{environment_id}/secrets/"
        if name and (not name.startswith(prefix) or name == prefix):
            issues.append(
                _issue(
                    f"{path}.name",
                    "reference_mismatch",
                    "secret is outside the environment namespace",
                )
            )
        _raise_if_issues(issues)
        return cls(ref_type, name, version)


@dataclass(frozen=True)
class ArtifactRef:
    uri: str
    sha256: str

    @classmethod
    def from_dict(cls, value: Any, path: str) -> ArtifactRef:
        issues: list[ValidationIssue] = []
        reader = _Reader(value, path, {"uri", "sha256"}, issues)
        uri = reader.text("uri")
        sha256 = reader.text("sha256", pattern=_SHA256_RE)
        _raise_if_issues(issues)
        return cls(uri, sha256)


@dataclass(frozen=True)
class RepositoryRef:
    name: str
    uri: str
    arn: str


@dataclass(frozen=True)
class ImageRef:
    repository: str
    reference: str
    digest: str


@dataclass(frozen=True)
class DeliveryRecord:
    schema_version: int
    record_type: str
    composition: str
    identity: EnvironmentIdentity
    source_revision: str
    image_platform: str
    images: dict[str, ImageRef]
    artifacts: dict[str, ArtifactRef]

    IMAGE_ROLES: ClassVar[tuple[str, ...]] = (
        "platform_operator",
        "cluster_agent",
        "control_plane_api",
        "console_web",
    )
    ARTIFACT_ROLES: ClassVar[tuple[str, ...]] = (
        "molejoctl",
        "molejo_cluster_chart",
        "molejo_control_plane_chart",
    )

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> DeliveryRecord:
        issues: list[ValidationIssue] = []
        reader = _Reader(
            value,
            "$",
            {
                "schema_version",
                "record_type",
                "composition",
                "identity",
                "source_revision",
                "image_platform",
                "images",
                "artifacts",
            },
            issues,
        )
        version = _check_version(reader, 1)
        record_type = _check_literal(reader, "record_type", "delivery")
        composition = _check_literal(reader, "composition", COMPOSITION)
        raw_identity = reader.raw("identity")
        identity_reader = _Reader(
            raw_identity, "$.identity", {"environment_id", "account_id", "region"}, issues
        )
        identity = EnvironmentIdentity(
            identity_reader.text("environment_id", pattern=_ENVIRONMENT_ID_RE),
            identity_reader.text("account_id", pattern=_ACCOUNT_RE),
            identity_reader.text("region", pattern=_REGION_RE),
        )
        source_revision = reader.text("source_revision", pattern=re.compile(r"[a-f0-9]{40}"))
        image_platform = reader.text("image_platform")
        if image_platform and image_platform not in {"linux/amd64", "linux/arm64"}:
            issues.append(
                _issue("$.image_platform", "unsupported_option", "image platform is not supported")
            )
        images = _parse_delivery_images(reader.raw("images"), cls.IMAGE_ROLES, issues)
        artifacts = _parse_delivery_artifacts(reader.raw("artifacts"), cls.ARTIFACT_ROLES, issues)
        if expected_identity is not None:
            for name, actual, expected in (
                ("environment_id", identity.environment_id, expected_identity.environment_id),
                ("account_id", identity.account_id, expected_identity.account_id),
                ("region", identity.region, expected_identity.region),
            ):
                if actual and actual != expected:
                    issues.append(
                        _issue(
                            f"$.identity.{name}",
                            "reference_mismatch",
                            "delivery identity does not match environment",
                        )
                    )
        _raise_if_issues(issues)
        return cls(
            version,
            record_type,
            composition,
            identity,
            source_revision,
            image_platform,
            images,
            artifacts,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "composition": self.composition,
            "identity": self.identity.to_dict(),
            "source_revision": self.source_revision,
            "image_platform": self.image_platform,
            "images": {key: asdict(value) for key, value in self.images.items()},
            "artifacts": {key: asdict(value) for key, value in self.artifacts.items()},
        }


def _parse_delivery_images(
    value: Any, roles: tuple[str, ...], issues: list[ValidationIssue]
) -> dict[str, ImageRef]:
    reader = _Reader(value, "$.images", set(roles), issues)
    result: dict[str, ImageRef] = {}
    for role in roles:
        path = f"$.images.{role}"
        if role not in reader.value:
            issues.append(_issue(path, "missing_field", "image role is required"))
            continue
        item = _Reader(reader.value[role], path, {"repository", "reference", "digest"}, issues)
        digest = item.text("digest", pattern=re.compile(r"sha256:[a-f0-9]{64}"))
        reference = item.text("reference")
        if digest and reference and not reference.endswith("@" + digest):
            issues.append(
                _issue(
                    f"{path}.reference", "reference_mismatch", "image reference is not immutable"
                )
            )
        result[role] = ImageRef(item.text("repository"), reference, digest)
    return result


def _parse_delivery_artifacts(
    value: Any, roles: tuple[str, ...], issues: list[ValidationIssue]
) -> dict[str, ArtifactRef]:
    reader = _Reader(value, "$.artifacts", set(roles), issues)
    result: dict[str, ArtifactRef] = {}
    for role in roles:
        path = f"$.artifacts.{role}"
        if role not in reader.value:
            issues.append(_issue(path, "missing_field", "artifact role is required"))
            continue
        try:
            result[role] = ArtifactRef.from_dict(reader.value[role], path)
        except ContractError as exc:
            issues.extend(exc.issues)
    return result


@dataclass(frozen=True)
class _OutputEnvelope:
    schema_version: int
    composition: str
    component: str
    environment_id: str
    account_id: str
    region: str

    COMPONENT: ClassVar[str]
    SCHEMA_VERSION: ClassVar[int]

    def _envelope_dict(self, data: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "composition": self.composition,
            "component": self.component,
            "environment_id": self.environment_id,
            "account_id": self.account_id,
            "region": self.region,
            "data": data,
        }


def _parse_envelope(
    value: Any,
    component: str,
    schema_version: int,
    expected_identity: EnvironmentIdentity | None,
) -> tuple[tuple[int, str, str, str, str, str], Any]:
    issues: list[ValidationIssue] = []
    reader = _Reader(
        value,
        "$",
        {
            "schema_version",
            "composition",
            "component",
            "environment_id",
            "account_id",
            "region",
            "data",
        },
        issues,
    )
    version = _check_version(reader, schema_version)
    composition = _check_literal(reader, "composition", COMPOSITION)
    parsed_component = _check_literal(reader, "component", component)
    environment_id = reader.text("environment_id", pattern=_ENVIRONMENT_ID_RE)
    account_id = reader.text("account_id", pattern=_ACCOUNT_RE)
    region = reader.text("region", pattern=_REGION_RE)
    data = reader.raw("data")
    if not isinstance(data, dict):
        if data is not None:
            issues.append(_issue("$.data", "invalid_type", "expected an object"))
        data = {}
    if expected_identity is not None:
        for name, actual, expected in (
            ("environment_id", environment_id, expected_identity.environment_id),
            ("account_id", account_id, expected_identity.account_id),
            ("region", region, expected_identity.region),
        ):
            if actual and actual != expected:
                issues.append(
                    _issue(
                        f"$.{name}", "reference_mismatch", "output identity does not match consumer"
                    )
                )
    _raise_if_issues(issues)
    return (version, composition, parsed_component, environment_id, account_id, region), data


@dataclass(frozen=True)
class RegistryOutput(_OutputEnvelope):
    repositories: dict[str, RepositoryRef]

    COMPONENT: ClassVar[str] = "registry"
    SCHEMA_VERSION: ClassVar[int] = 1
    ROLES: ClassVar[tuple[str, ...]] = (
        "platform_operator",
        "cluster_agent",
        "control_plane_api",
        "console_web",
    )

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> RegistryOutput:
        envelope, data = _parse_envelope(
            value, cls.COMPONENT, cls.SCHEMA_VERSION, expected_identity
        )
        issues: list[ValidationIssue] = []
        reader = _Reader(data, "$.data", {"repositories"}, issues)
        raw_repositories = reader.raw("repositories")
        repositories: dict[str, RepositoryRef] = {}
        if not isinstance(raw_repositories, dict):
            if raw_repositories is not None:
                issues.append(_issue("$.data.repositories", "invalid_type", "expected an object"))
        else:
            for role in sorted(set(raw_repositories) - set(cls.ROLES)):
                issues.append(
                    _issue(
                        f"$.data.repositories.{role}",
                        "unknown_field",
                        "repository role is not supported",
                    )
                )
            for role in cls.ROLES:
                path = f"$.data.repositories.{role}"
                if role not in raw_repositories:
                    issues.append(_issue(path, "missing_field", "repository role is required"))
                    continue
                item = _Reader(raw_repositories[role], path, {"name", "uri", "arn"}, issues)
                repositories[role] = RepositoryRef(
                    name=item.text("name"), uri=item.text("uri"), arn=item.text("arn")
                )
        _raise_if_issues(issues)
        return cls(*envelope, repositories)

    def to_dict(self) -> dict[str, Any]:
        return self._envelope_dict(
            {"repositories": {key: asdict(value) for key, value in self.repositories.items()}}
        )


@dataclass(frozen=True)
class DatabaseOutput(_OutputEnvelope):
    database_url_ref: SecretRef
    ca_bundle_ref: ArtifactRef

    COMPONENT: ClassVar[str] = "database"
    SCHEMA_VERSION: ClassVar[int] = 1

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> DatabaseOutput:
        envelope, data = _parse_envelope(
            value, cls.COMPONENT, cls.SCHEMA_VERSION, expected_identity
        )
        issues: list[ValidationIssue] = []
        reader = _Reader(data, "$.data", {"database_url_ref", "ca_bundle_ref"}, issues)
        database_ref = _capture(
            lambda: SecretRef.from_dict(
                reader.raw("database_url_ref"), "$.data.database_url_ref", envelope[3]
            ),
            issues,
        )
        ca_ref = _capture(
            lambda: ArtifactRef.from_dict(reader.raw("ca_bundle_ref"), "$.data.ca_bundle_ref"),
            issues,
        )
        _raise_if_issues(issues)
        return cls(*envelope, database_ref, ca_ref)

    def to_dict(self) -> dict[str, Any]:
        return self._envelope_dict(
            {
                "database_url_ref": asdict(self.database_url_ref),
                "ca_bundle_ref": asdict(self.ca_bundle_ref),
            }
        )


@dataclass(frozen=True)
class ControlPlaneHostOutput(_OutputEnvelope):
    cluster_arn: str
    execution_role_arn: str
    task_role_arn: str
    log_group: str
    alb_arn: str
    alb_dns_name: str
    listener_arn: str
    target_group_arn: str
    task_security_group_id: str
    hostname: str
    container_port: int

    COMPONENT: ClassVar[str] = "control_plane_host"
    SCHEMA_VERSION: ClassVar[int] = 1

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> ControlPlaneHostOutput:
        envelope, data = _parse_envelope(
            value, cls.COMPONENT, cls.SCHEMA_VERSION, expected_identity
        )
        issues: list[ValidationIssue] = []
        fields = {
            "cluster_arn",
            "execution_role_arn",
            "task_role_arn",
            "log_group",
            "alb_arn",
            "alb_dns_name",
            "listener_arn",
            "target_group_arn",
            "task_security_group_id",
            "hostname",
            "container_port",
        }
        reader = _Reader(data, "$.data", fields, issues)
        values = (
            reader.text("cluster_arn"),
            reader.text("execution_role_arn"),
            reader.text("task_role_arn"),
            reader.text("log_group"),
            reader.text("alb_arn"),
            reader.text("alb_dns_name"),
            reader.text("listener_arn"),
            reader.text("target_group_arn"),
            reader.text("task_security_group_id", pattern=re.compile(r"sg-[a-f0-9]+")),
            reader.text("hostname"),
            reader.integer("container_port", minimum=1, maximum=65535),
        )
        _raise_if_issues(issues)
        return cls(*envelope, *values)

    def to_dict(self) -> dict[str, Any]:
        return self._envelope_dict(
            {
                "cluster_arn": self.cluster_arn,
                "execution_role_arn": self.execution_role_arn,
                "task_role_arn": self.task_role_arn,
                "log_group": self.log_group,
                "alb_arn": self.alb_arn,
                "alb_dns_name": self.alb_dns_name,
                "listener_arn": self.listener_arn,
                "target_group_arn": self.target_group_arn,
                "task_security_group_id": self.task_security_group_id,
                "hostname": self.hostname,
                "container_port": self.container_port,
            }
        )


@dataclass(frozen=True)
class ControlPlaneOutput(_OutputEnvelope):
    api_origin: str
    console_origin: str
    agent_enrollment_url: str
    agent_ca_bundle_ref: ArtifactRef
    agent_grpc_address: str
    agent_grpc_server_name: str

    COMPONENT: ClassVar[str] = "control_plane"
    SCHEMA_VERSION: ClassVar[int] = 1

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> ControlPlaneOutput:
        envelope, data = _parse_envelope(
            value, cls.COMPONENT, cls.SCHEMA_VERSION, expected_identity
        )
        issues: list[ValidationIssue] = []
        reader = _Reader(
            data,
            "$.data",
            {
                "api_origin",
                "console_origin",
                "agent_enrollment_url",
                "agent_ca_bundle_ref",
                "agent_grpc_address",
                "agent_grpc_server_name",
            },
            issues,
        )
        values = (
            reader.text("api_origin"),
            reader.text("console_origin"),
            reader.text("agent_enrollment_url"),
            _capture(
                lambda: ArtifactRef.from_dict(
                    reader.raw("agent_ca_bundle_ref"), "$.data.agent_ca_bundle_ref"
                ),
                issues,
            ),
            reader.text("agent_grpc_address"),
            reader.text("agent_grpc_server_name"),
        )
        _raise_if_issues(issues)
        return cls(*envelope, *values)

    def to_dict(self) -> dict[str, Any]:
        return self._envelope_dict(
            {
                "api_origin": self.api_origin,
                "console_origin": self.console_origin,
                "agent_enrollment_url": self.agent_enrollment_url,
                "agent_ca_bundle_ref": asdict(self.agent_ca_bundle_ref),
                "agent_grpc_address": self.agent_grpc_address,
                "agent_grpc_server_name": self.agent_grpc_server_name,
            }
        )


@dataclass(frozen=True)
class ClusterOutput(_OutputEnvelope):
    instance_id: str
    cluster_uid: str
    k3s_version: str
    architecture: str

    COMPONENT: ClassVar[str] = "cluster"
    SCHEMA_VERSION: ClassVar[int] = 1

    @classmethod
    def from_dict(
        cls, value: Any, expected_identity: EnvironmentIdentity | None = None
    ) -> ClusterOutput:
        envelope, data = _parse_envelope(
            value, cls.COMPONENT, cls.SCHEMA_VERSION, expected_identity
        )
        issues: list[ValidationIssue] = []
        reader = _Reader(
            data, "$.data", {"instance_id", "cluster_uid", "k3s_version", "architecture"}, issues
        )
        values = (
            reader.text("instance_id", pattern=re.compile(r"i-[a-f0-9]+")),
            reader.text("cluster_uid"),
            reader.text("k3s_version", pattern=re.compile(r"v1\.\d+\.\d+\+k3s\d+")),
            reader.text("architecture"),
        )
        if values[3] and values[3] not in {"amd64", "arm64"}:
            issues.append(
                _issue("$.data.architecture", "unsupported_option", "architecture is not supported")
            )
        _raise_if_issues(issues)
        return cls(*envelope, *values)

    def to_dict(self) -> dict[str, Any]:
        return self._envelope_dict(
            {
                "instance_id": self.instance_id,
                "cluster_uid": self.cluster_uid,
                "k3s_version": self.k3s_version,
                "architecture": self.architecture,
            }
        )


def _capture(factory, issues: list[ValidationIssue]):
    try:
        return factory()
    except ContractError as exc:
        issues.extend(exc.issues)
        return None
