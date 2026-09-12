"""AWS effects restricted to the explicit account and this run's ownership tags."""

import secrets
import time

import boto3
from botocore.config import Config as SDKConfig
from botocore.exceptions import ClientError

from .model import LabError, owned, public_route


class AWS:
    def __init__(self, config, journal, *, tags, parameter_root):
        self.c, self.j = config, journal
        self.tags, self.parameter_root = tags, parameter_root
        session = boto3.Session(profile_name=config.aws_profile, region_name=config.aws_region)
        sdk = SDKConfig(
            connect_timeout=10, read_timeout=30, retries={"max_attempts": 3, "mode": "standard"}
        )
        for service in ("sts", "ec2", "iam", "s3", "ssm"):
            setattr(self, service, session.client(service, config=sdk))

    def target(self):
        if self.sts.get_caller_identity()["Account"] != self.c.expected_account_id:
            raise LabError("AWS account differs from expected account")

    def reserve_parameter(self, name, kind, value):
        try:
            self.ssm.get_parameter(Name=name)
        except self.ssm.exceptions.ParameterNotFound:
            pass
        else:
            raise LabError("parameter already exists; refusing to overwrite")
        # Record intent before the API call: timeout does not imply no side effect.
        self.j.data["parameters"].append(name)
        self.j.save()
        self.ssm.put_parameter(
            Name=name,
            Type=kind,
            Value=value,
            Overwrite=False,
            Tier="Standard",
            Tags=[{"Key": k, "Value": v} for k, v in self.tags.items()],
        )

    def delete_parameter(self, name):
        try:
            tags = self.ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name)
        except self.ssm.exceptions.InvalidResourceId:
            # Some SSM endpoints return empty tags for missing resources instead.
            self._require_parameter_absent(name)
            return
        actual = {t["Key"]: t["Value"] for t in tags["TagList"]}
        if not actual:
            self._require_parameter_absent(name)
            return
        if not owned(actual, self.tags):
            raise LabError("parameter ownership mismatch; refusing deletion")
        self.ssm.delete_parameter(Name=name)
        self._require_parameter_absent(name)

    def _require_parameter_absent(self, name):
        try:
            self.ssm.get_parameter(Name=name)
        except self.ssm.exceptions.ParameterNotFound:
            return
        raise LabError("parameter still exists")

    def preflight(self, probe=False):
        self.target()
        self.j.check("expected-account")
        c, ec2 = self.c, self.ec2
        vpc = ec2.describe_vpcs(VpcIds=[c.vpc_id])["Vpcs"][0]
        subnet = ec2.describe_subnets(SubnetIds=[c.subnet_id])["Subnets"][0]
        if (
            vpc["State"] != "available"
            or subnet["VpcId"] != c.vpc_id
            or subnet["State"] != "available"
            or subnet["AvailableIpAddressCount"] < 1
        ):
            raise LabError("VPC/subnet unavailable, mismatched or exhausted")
        tables = ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [c.vpc_id]}])
        explicit = [
            t
            for t in tables["RouteTables"]
            if any(a.get("SubnetId") == c.subnet_id for a in t["Associations"])
        ]
        effective = explicit or [
            t for t in tables["RouteTables"] if any(a.get("Main") for a in t["Associations"])
        ]
        gateways = ec2.describe_internet_gateways(
            Filters=[{"Name": "attachment.vpc-id", "Values": [c.vpc_id]}]
        )
        ids = [g["InternetGatewayId"] for g in gateways["InternetGateways"]]
        if len(effective) != 1 or not public_route(effective[0]["Routes"], ids):
            raise LabError("subnet must have an active default route to its VPC Internet Gateway")
        acls = ec2.describe_network_acls(
            Filters=[{"Name": "association.subnet-id", "Values": [c.subnet_id]}]
        )["NetworkAcls"]
        # Conservative alpha gate: arbitrary ordered ACLs require a separate evaluator.
        for direction in (False, True):
            entries = sorted(
                [
                    r
                    for a in acls
                    for r in a["Entries"]
                    if r["Egress"] == direction and "CidrBlock" in r
                ],
                key=lambda r: r["RuleNumber"],
            )
            if not entries or not (
                entries[0]["RuleAction"] == "allow"
                and entries[0]["Protocol"] == "-1"
                and entries[0]["CidrBlock"] == "0.0.0.0/0"
            ):
                raise LabError(
                    "NACL cannot be proven compatible: unrestricted IPv4 first rule required"
                )
        if not ec2.describe_vpc_attribute(VpcId=c.vpc_id, Attribute="enableDnsSupport")[
            "EnableDnsSupport"
        ]["Value"]:
            raise LabError("VPC DNS support must be enabled")
        self.j.check("existing-public-network")
        ami = ec2.describe_images(ImageIds=[c.ami_id])["Images"][0]
        if (
            ami["State"] != "available"
            or ami["Architecture"] != "x86_64"
            or not ami.get("Name", "").startswith("al2023-ami-")
            or ami.get("ImageOwnerAlias") != "amazon"
        ):
            raise LabError("requires an available official AL2023 x86_64 AMI")
        blocks = ami["BlockDeviceMappings"]
        if len(blocks) != 1 or blocks[0].get("Ebs", {}).get("VolumeSize", 999) > c.disk_gib:
            raise LabError("AMI must have one EBS volume fitting the requested disk size")
        self.j.check("ami-and-disk")
        profile = self.iam.get_instance_profile(InstanceProfileName=c.instance_profile)
        roles = profile["InstanceProfile"]["Roles"]
        if len(roles) != 1:
            raise LabError("instance profile must contain one role")
        role = roles[0]
        trust = role["AssumeRolePolicyDocument"]["Statement"]
        if not any(
            statement.get("Effect") == "Allow"
            and statement.get("Principal", {}).get("Service") == "ec2.amazonaws.com"
            and statement.get("Action") == "sts:AssumeRole"
            and not statement.get("Condition")
            for statement in trust
        ):
            raise LabError("instance role EC2 trust cannot be proven compatible")
        resources = [
            f"arn:aws:ssm:{c.aws_region}:{c.expected_account_id}:parameter{self.parameter_root}/{leaf}"
            for leaf in ("username", "password")
        ]
        checks = [
            (["ssm:GetParameter"], resources),
            (
                [
                    "ssm:UpdateInstanceInformation",
                    "ssmmessages:CreateControlChannel",
                    "ssmmessages:CreateDataChannel",
                    "ssmmessages:OpenControlChannel",
                    "ssmmessages:OpenDataChannel",
                ],
                ["*"],
            ),
        ]
        for actions, resource_arns in checks:
            response = self.iam.simulate_principal_policy(
                PolicySourceArn=role["Arn"], ActionNames=actions, ResourceArns=resource_arns
            )
            if any(r["EvalDecision"] != "allowed" for r in response["EvaluationResults"]):
                raise LabError(
                    "instance role lacks SSM agent or provisioning parameter permissions"
                )
        self.j.check("instance-role-policy-simulation")
        location = self.s3.get_bucket_location(Bucket=c.ansible_bucket)["LocationConstraint"]
        # AWS encodes this region as null; deployment region still comes from explicit input.
        if (location or "us-east-1") != c.aws_region:
            raise LabError("transport bucket must be in the selected region")
        public = self.s3.get_public_access_block(Bucket=c.ansible_bucket)
        if not all(public["PublicAccessBlockConfiguration"].values()):
            raise LabError("transport bucket must block all public access")
        if self.s3.get_bucket_versioning(Bucket=c.ansible_bucket).get("Status"):
            raise LabError("transport bucket must never have had versioning enabled")
        rules = self.s3.get_bucket_encryption(Bucket=c.ansible_bucket)
        if not all(
            r["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
            for r in rules["ServerSideEncryptionConfiguration"]["Rules"]
        ):
            raise LabError("initial transport supports SSE-S3 only")
        self.j.check("existing-private-transport-bucket")
        for api, args in [
            (
                ec2.create_security_group,
                {"GroupName": c.run_id, "Description": "dry run", "VpcId": c.vpc_id},
            ),
            (
                ec2.run_instances,
                {
                    "ImageId": c.ami_id,
                    "InstanceType": c.instance_type,
                    "MinCount": 1,
                    "MaxCount": 1,
                    "SubnetId": c.subnet_id,
                    "IamInstanceProfile": {"Name": c.instance_profile},
                },
            ),
        ]:
            try:
                api(DryRun=True, **args)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "DryRunOperation":
                    raise
            else:
                raise LabError("AWS dry-run returned an unexpected success")
        self.j.check("ec2-dry-run-permissions")
        if probe:
            self.probe()

    def probe(self):
        key = f"registry-lab/{self.c.run_id}/probe"
        self.j.data["probe_key"] = key
        self.j.data["probe_nonce"] = secrets.token_hex(16)
        self.j.save()
        name = self.parameter_root + "/preflight"
        value = secrets.token_urlsafe(32)
        try:
            self.s3.put_object(
                Bucket=self.c.ansible_bucket,
                Key=key,
                Body=b"preflight",
                Metadata={"lab-nonce": self.j.data["probe_nonce"]},
                ServerSideEncryption="AES256",
                IfNoneMatch="*",
            )
            body = self.s3.get_object(Bucket=self.c.ansible_bucket, Key=key)["Body"]
            if body.read() != b"preflight":
                raise LabError("S3 probe mismatch")
            self.reserve_parameter(name, "SecureString", value)
            if (
                self.ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
                != value
            ):
                raise LabError("Parameter Store round trip mismatch")
        finally:
            self.clean_transport()
            if name in self.j.data["parameters"]:
                self.delete_parameter(name)
        self.j.check("s3-parameter-write-read-delete")

    def clean_sessions(self):
        for instance_id in self.j.data["instance_ids"]:
            pages = self.ssm.get_paginator("describe_sessions").paginate(
                State="Active", Filters=[{"key": "Target", "value": instance_id}]
            )
            for page in pages:
                for session in page["Sessions"]:
                    self.ssm.terminate_session(SessionId=session["SessionId"])

    def clean_transport(self):
        prefixes = [f"{i}/" for i in self.j.data["instance_ids"]]
        if self.j.data.get("probe_key"):
            key = self.j.data["probe_key"]
            try:
                obj = self.s3.head_object(Bucket=self.c.ansible_bucket, Key=key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "404":
                    raise
            else:
                if (
                    not self.j.data.get("probe_nonce")
                    or obj.get("Metadata", {}).get("lab-nonce") != self.j.data["probe_nonce"]
                ):
                    raise LabError("probe object ownership mismatch; refusing deletion")
                self.s3.delete_object(Bucket=self.c.ansible_bucket, Key=key)
                try:
                    self.s3.head_object(Bucket=self.c.ansible_bucket, Key=key)
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "404":
                        raise
                else:
                    raise LabError("probe object remains")
        for prefix in prefixes:
            pager = self.s3.get_paginator("list_objects_v2")
            for page in pager.paginate(Bucket=self.c.ansible_bucket, Prefix=prefix):
                for obj in page.get("Contents", []):
                    self.s3.delete_object(Bucket=self.c.ansible_bucket, Key=obj["Key"])
            if self.s3.list_objects_v2(Bucket=self.c.ansible_bucket, Prefix=prefix, MaxKeys=1).get(
                "KeyCount", 0
            ):
                raise LabError("transport objects remain")

    def discover_and_record(self):
        filters = [{"Name": f"tag:{k}", "Values": [v]} for k, v in self.tags.items()]
        pages = self.ec2.get_paginator("describe_instances").paginate(Filters=filters)
        instances = [i for p in pages for r in p["Reservations"] for i in r["Instances"]]
        for i in instances:
            self.j.data["instance_ids"] = sorted(
                set(self.j.data["instance_ids"] + [i["InstanceId"]])
            )
            self.j.data["volume_ids"] = sorted(
                set(
                    self.j.data["volume_ids"]
                    + [b["Ebs"]["VolumeId"] for b in i.get("BlockDeviceMappings", []) if "Ebs" in b]
                )
            )
        groups = self.ec2.describe_security_groups(Filters=filters)["SecurityGroups"]
        self.j.data["sg_ids"] = sorted(set(self.j.data["sg_ids"] + [g["GroupId"] for g in groups]))
        self.j.save()
        return instances, groups

    def wait_ssm(self, instance_id):
        deadline = time.monotonic() + self.c.timeout
        while time.monotonic() < deadline:
            rows = self.ssm.describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
            )["InstanceInformationList"]
            if rows and rows[0]["PingStatus"] == "Online":
                self.j.check("ssm-online")
                return
            time.sleep(5)
        raise LabError("SSM online deadline exceeded")
