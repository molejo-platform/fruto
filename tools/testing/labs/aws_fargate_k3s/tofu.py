"""OpenTofu backend initialization and providerless state proof."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .model import EnvironmentIdentity, EnvironmentOperationError

ROOT = Path(__file__).resolve().parents[4]
STACK = ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-environment"
STACKS = {
    "registry": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-registry",
    "database": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-database",
    "control_plane_host": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-control-plane-host",
    "control_plane": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-control-plane",
    "cluster": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-cluster",
    "runtime": ROOT / "tools/testing/labs/opentofu/aws-fargate-k3s-runtime",
    "stateless_application": ROOT
    / "tools/testing/labs/opentofu/aws-fargate-k3s-stateless-application",
    "stateful_application": ROOT
    / "tools/testing/labs/opentofu/aws-fargate-k3s-stateful-application",
}
TOFU_VERSION = "1.12.6"


class EnvironmentState:
    def __init__(
        self,
        profile: str,
        identity: EnvironmentIdentity,
        bucket: str,
        bucket_region: str,
        lock_table: str,
        state_key: str,
    ):
        self.identity = identity
        self.bucket = bucket
        self.bucket_region = bucket_region
        self.lock_table = lock_table
        self.state_key = state_key
        base = ROOT / ".local/aws-fargate-k3s" / identity.environment_id
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.work = Path(tempfile.mkdtemp(prefix="invocation-", dir=base))
        self.data_dir = self.work / "tofu-data"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("AWS_", "TF_", "TOFU_"))
        }
        self.env.update(
            AWS_PROFILE=profile,
            AWS_REGION=bucket_region,
            AWS_DEFAULT_REGION=bucket_region,
            AWS_SDK_LOAD_CONFIG="1",
            AWS_PAGER="",
            TF_DATA_DIR=str(self.data_dir),
            TF_IN_AUTOMATION="1",
            TF_VAR_environment_id=identity.environment_id,
            TF_VAR_account_id=identity.account_id,
            TF_VAR_region=identity.region,
            TF_VAR_state_key=state_key,
            TF_VAR_lock_table=lock_table,
        )
        self.backend_file = self.work / "backend.hcl"
        self.backend_file.write_text(
            "\n".join(
                (
                    f"bucket = {json.dumps(bucket)}",
                    f"key = {json.dumps(state_key)}",
                    f"region = {json.dumps(bucket_region)}",
                    f"dynamodb_table = {json.dumps(lock_table)}",
                    "encrypt = true",
                    f"allowed_account_ids = [{json.dumps(identity.account_id)}]",
                )
            )
            + "\n"
        )
        self.backend_file.chmod(0o600)

    @staticmethod
    def check_version() -> None:
        result = subprocess.run(
            ["tofu", "version", "-json"], capture_output=True, text=True, timeout=30, check=False
        )
        if result.returncode != 0:
            raise EnvironmentOperationError("tofu version failed")
        try:
            version = json.loads(result.stdout)["terraform_version"]
        except (json.JSONDecodeError, KeyError) as exc:
            raise EnvironmentOperationError("tofu version output is invalid") from exc
        if version != TOFU_VERSION:
            raise EnvironmentOperationError(f"OpenTofu {TOFU_VERSION} is required")

    def initialize(self) -> None:
        self._run(
            "init",
            "-input=false",
            "-reconfigure",
            f"-backend-config={self.backend_file}",
        )

    def ensure(self) -> dict[str, Any]:
        self.initialize()
        if self._state_or_none() is None:
            self._run("apply", "-auto-approve", "-input=false")
        return self._prove_initialized()

    def prove(self) -> dict[str, Any]:
        self.initialize()
        return self._prove_initialized()

    def _prove_initialized(self) -> dict[str, Any]:
        state = self._state_or_none()
        if state is None:
            raise EnvironmentOperationError("environment state is absent")
        if state.get("lineage") in {None, ""} or type(state.get("serial")) is not int:
            raise EnvironmentOperationError("environment state identity is invalid")
        resources = state.get("resources", [])
        if resources:
            raise EnvironmentOperationError("environment state unexpectedly owns resources")
        addresses = self._run("state", "list").stdout.splitlines()
        if addresses:
            raise EnvironmentOperationError("environment state contains resource addresses")
        output = json.loads(self._run("output", "-json").stdout)
        expected = {
            "composition": "aws-fargate-k3s",
            "environment_id": self.identity.environment_id,
            "account_id": self.identity.account_id,
            "region": self.identity.region,
            "state_key": self.state_key,
            "lock_table": self.lock_table,
            "lock_mode": "dynamodb",
            "opentofu_version": TOFU_VERSION,
        }
        observed = output.get("environment_identity", {}).get("value")
        if observed != expected:
            raise EnvironmentOperationError("environment state outputs differ from target")
        self._run("plan", "-input=false", "-detailed-exitcode")
        return {
            "lineage": state["lineage"],
            "serial": state["serial"],
            "resource_addresses": [],
            "outputs": observed,
        }

    def _state_or_none(self) -> dict[str, Any] | None:
        result = self._run("state", "pull", allowed=(0, 1))
        if result.returncode == 1:
            return None
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise EnvironmentOperationError("environment state is not valid JSON") from exc
        if not isinstance(value, dict):
            raise EnvironmentOperationError("environment state must be an object")
        if not value.get("lineage"):
            return None
        return value

    def _run(self, *args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["tofu", *args, "-no-color"],
            cwd=STACK,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if result.returncode not in allowed:
            raise EnvironmentOperationError(f"tofu {args[0]} failed (exit {result.returncode})")
        return result


class CompositionStack:
    """One explicit environment-owned stack for the M3-M9 composition."""

    def __init__(
        self,
        profile: str,
        identity: EnvironmentIdentity,
        bucket: str,
        bucket_region: str,
        lock_table: str,
        state_key: str,
        stage: str,
        values: dict[str, Any],
    ):
        if stage not in STACKS:
            raise EnvironmentOperationError("managed stack stage is not supported")
        self.identity = identity
        self.state_key = state_key
        self.stage = stage
        self.stack = STACKS[stage]
        base = ROOT / ".local/aws-fargate-k3s" / identity.environment_id
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.work = Path(tempfile.mkdtemp(prefix=f"{stage}-", dir=base))
        self.data_dir = self.work / "tofu-data"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("AWS_", "TF_", "TOFU_"))
        }
        self.env.update(
            AWS_PROFILE=profile,
            AWS_REGION=identity.region,
            AWS_DEFAULT_REGION=identity.region,
            AWS_SDK_LOAD_CONFIG="1",
            AWS_PAGER="",
            TF_DATA_DIR=str(self.data_dir),
            TF_IN_AUTOMATION="1",
        )
        self.backend_file = self.work / "backend.hcl"
        self.backend_file.write_text(
            "\n".join(
                (
                    f"bucket = {json.dumps(bucket)}",
                    f"key = {json.dumps(state_key)}",
                    f"region = {json.dumps(bucket_region)}",
                    f"dynamodb_table = {json.dumps(lock_table)}",
                    "encrypt = true",
                    f"allowed_account_ids = [{json.dumps(identity.account_id)}]",
                )
            )
            + "\n"
        )
        self.backend_file.chmod(0o600)
        self.variables_file = self.work / "values.tfvars.json"
        self.variables_file.write_text(json.dumps(values, sort_keys=True) + "\n")
        self.variables_file.chmod(0o600)

    def ensure(self) -> dict[str, Any]:
        self.initialize()
        state = self._state_or_none()
        if state is None:
            self._run("apply", "-auto-approve", "-input=false", self._var_file)
        else:
            plan = self._run(
                "plan", "-input=false", "-detailed-exitcode", self._var_file, allowed=(0, 2)
            )
            if plan.returncode == 2:
                self._run("apply", "-auto-approve", "-input=false", self._var_file)
        proof = self.prove()
        if not proof["resource_addresses"]:
            raise EnvironmentOperationError(f"{self.stage} state owns no resources")
        self._run("plan", "-input=false", "-detailed-exitcode", self._var_file)
        return proof

    def prove(self) -> dict[str, Any]:
        state = self._state_or_none()
        if state is None:
            raise EnvironmentOperationError(f"{self.stage} state is absent")
        if not state.get("lineage") or type(state.get("serial")) is not int:
            raise EnvironmentOperationError(f"{self.stage} state identity is invalid")
        addresses = self._run("state", "list").stdout.splitlines()
        raw_outputs = json.loads(self._run("output", "-json").stdout)
        outputs = {key: value.get("value") for key, value in raw_outputs.items()}
        identity = outputs.get("identity")
        if identity != {
            "composition": "aws-fargate-k3s",
            "environment_id": self.identity.environment_id,
            "account_id": self.identity.account_id,
            "region": self.identity.region,
            "stage": self.stage,
        }:
            raise EnvironmentOperationError(f"{self.stage} outputs differ from target")
        return {
            "lineage": state["lineage"],
            "serial": state["serial"],
            "resource_addresses": addresses,
            "outputs": outputs,
        }

    def destroy(self) -> dict[str, Any]:
        self.initialize()
        state = self._state_or_none()
        if state is None:
            return {"lineage": None, "serial": None, "resource_addresses": []}
        self._run("destroy", "-auto-approve", "-input=false", self._var_file)
        state = self._state_or_none()
        if state is None:
            raise EnvironmentOperationError(f"{self.stage} final state is absent")
        addresses = self._run("state", "list").stdout.splitlines()
        if addresses:
            raise EnvironmentOperationError(f"{self.stage} teardown left resources")
        return {
            "lineage": state.get("lineage"),
            "serial": state.get("serial"),
            "resource_addresses": [],
        }

    def initialize(self) -> None:
        self._run(
            "init",
            "-input=false",
            "-reconfigure",
            f"-backend-config={self.backend_file}",
        )

    @property
    def _var_file(self) -> str:
        return f"-var-file={self.variables_file}"

    def _state_or_none(self) -> dict[str, Any] | None:
        result = self._run("state", "pull", allowed=(0, 1))
        if result.returncode == 1:
            return None
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise EnvironmentOperationError(f"{self.stage} state is not valid JSON") from exc
        if not isinstance(value, dict):
            raise EnvironmentOperationError(f"{self.stage} state must be an object")
        return value if value.get("lineage") else None

    def _run(self, *args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["tofu", *args, "-no-color"],
            cwd=self.stack,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
        )
        if result.returncode not in allowed:
            raise EnvironmentOperationError(f"tofu {self.stage} {args[0]} failed")
        return result
