"""Minimal local environment lifecycle backed by durable AWS records."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from .model import (
    COMPOSITION,
    CONTROL_SCHEMA_VERSION,
    ENVIRONMENT_RECORD_SCHEMA_VERSION,
    LOCATOR_SCHEMA_VERSION,
    OPERATION_RECORD_SCHEMA_VERSION,
    STAGES,
    CompositionConfig,
    EnvironmentIdentity,
    EnvironmentLocator,
    EnvironmentOperationError,
    EnvironmentRecord,
    OperationRecord,
    canonical_json,
    document_sha256,
    resolve,
    stage_state_key,
)

ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
MAX_ID_ATTEMPTS = 16


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class EnvironmentManager:
    def __init__(
        self,
        store: Any,
        state_factory: Callable[[EnvironmentIdentity, dict[str, str], str], Any],
        *,
        stage_factory: Callable[
            [EnvironmentIdentity, dict[str, str], str, str, dict[str, Any]], Any
        ]
        | None = None,
        stage_actions: Any | None = None,
        id_generator: Callable[[], str] | None = None,
        clock: Callable[[], str] = utc_now,
        operation_guard: Callable[[str], Any] | None = None,
        progress: Callable[[str, str, str], None] | None = None,
    ):
        self.store = store
        self.state_factory = state_factory
        self.stage_factory = stage_factory
        self.stage_actions = stage_actions
        self.id_generator = id_generator or self._random_id
        self.clock = clock
        self.operation_guard = operation_guard or (lambda _environment_id: nullcontext())
        self.progress = progress or (lambda _action, _environment_id, _phase: None)

    def setup(
        self,
        config: CompositionConfig,
        write_locator: Callable[[EnvironmentLocator], None],
        through: str = "environment",
    ) -> EnvironmentLocator:
        backend = config.backend
        self.store.preflight(backend.records_bucket, backend.records_region, backend.lock_table)
        operation_id = uuid4().hex
        created_at = self.clock()
        config_value = config.to_dict()
        config_digest = document_sha256(config_value)
        if datetime.fromisoformat(config.environment.expires_at) <= datetime.fromisoformat(
            created_at
        ):
            raise EnvironmentOperationError("environment expiration must be in the future")
        for _ in range(MAX_ID_ATTEMPTS):
            environment_id = self.id_generator()
            identity = EnvironmentIdentity(environment_id, config.aws.account_id, config.aws.region)
            resolved = resolve(config, through, identity)
            state_keys = {
                stage: stage_state_key(backend.state_prefix, environment_id, stage)
                for stage in resolved.stages
            }
            record = EnvironmentRecord(
                ENVIRONMENT_RECORD_SCHEMA_VERSION,
                "environment",
                COMPOSITION,
                identity,
                config.environment.owner,
                config.environment.expires_at,
                config.evidence_retention_days,
                "environment",
                config_value,
                config_digest,
                state_keys,
                created_at,
            )
            control = self._new_control(record, backend.lock_table, operation_id, through)
            if len(canonical_json(control)) > 64 * 1024:
                raise EnvironmentOperationError("pending environment record exceeds 64 KiB")
            if self.store.reserve(backend.lock_table, control):
                locator = EnvironmentLocator(
                    LOCATOR_SCHEMA_VERSION,
                    COMPOSITION,
                    environment_id,
                    config.aws.account_id,
                    backend.records_bucket,
                    backend.records_region,
                    backend.lock_table,
                )
                with self.operation_guard(environment_id):
                    try:
                        write_locator(locator)
                        self._continue_setup(locator, control, record)
                    except BaseException as exc:
                        self._record_failure(locator, control, "setup", exc)
                        raise
                return locator
        raise EnvironmentOperationError("environment ID reservation attempts exhausted")

    def advance(self, locator: EnvironmentLocator, through: str) -> None:
        self._preflight(locator)
        with self.operation_guard(locator.environment_id):
            control = self._load_control(locator)
            if control["lifecycle_status"] != "active" or control.get("current_operation_id"):
                raise EnvironmentOperationError("environment is not ready to advance")
            raw_record = self.store.get_json(locator.records_bucket, locator.record_key)
            if raw_record is None:
                raise EnvironmentOperationError("environment record is missing")
            record = EnvironmentRecord.from_dict(raw_record, locator)
            config = CompositionConfig.from_dict(record.resolved_config)
            resolved = resolve(config, through, record.identity)
            current_index = STAGES.index(control["completed_through"])
            target_index = STAGES.index(through)
            if target_index < current_index or (
                target_index == current_index and through == "environment"
            ):
                raise EnvironmentOperationError("advance target precedes completed stage")
            record = replace(
                record,
                state_keys={
                    stage: stage_state_key(
                        config.backend.state_prefix, record.identity.environment_id, stage
                    )
                    for stage in resolved.stages
                },
            )
            self.store.put_json(locator.records_bucket, locator.record_key, record.to_dict())
            operation_id = uuid4().hex
            updated = {
                **control,
                "lifecycle_status": "provisioning",
                "target_through": through,
                "current_operation_id": operation_id,
                "revision": int(control["revision"]) + 1,
                "updated_at": self.clock(),
            }
            if target_index == current_index:
                updated["reverify_stage"] = through
            self.store.replace_control(
                locator.lock_table,
                updated,
                int(control["revision"]),
                expected_operation_id=None,
            )
            try:
                self._continue_setup(locator, updated, record)
            except BaseException as exc:
                self._record_failure(locator, updated, "setup", exc)
                raise

    def status(self, locator: EnvironmentLocator) -> dict[str, Any]:
        self._preflight(locator)
        control = self._load_control(locator)
        raw_record = self.store.get_json(locator.records_bucket, locator.record_key)
        record = EnvironmentRecord.from_dict(raw_record, locator) if raw_record else None
        if record:
            self._require_record_control(record, control)
        operation = None
        if control.get("current_operation_id"):
            raw_operation = self.store.get_json(
                locator.records_bucket,
                locator.operation_key(control["current_operation_id"]),
            )
            if raw_operation:
                operation = OperationRecord.from_dict(raw_operation, locator.environment_id)
        state_present: dict[str, bool] = {}
        if record:
            state_present = {
                stage: self.store.object_exists(locator.records_bucket, key)
                for stage, key in record.state_keys.items()
            }
        return {
            "environment_id": locator.environment_id,
            "lifecycle_status": control["lifecycle_status"],
            "completed_through": control["completed_through"],
            "target_through": control.get("target_through"),
            "current_operation_id": control.get("current_operation_id"),
            "operation": operation.to_dict() if operation else None,
            "environment_record_present": record is not None,
            "states_present": state_present,
            "stage_evidence": {
                stage: self.store.get_json(locator.records_bucket, locator.evidence_key(stage))
                for stage in STAGES[1 : STAGES.index(control["completed_through"]) + 1]
            },
            "closed_at": control.get("closed_at"),
            "delete_after": control.get("delete_after"),
        }

    def resume(self, locator: EnvironmentLocator) -> None:
        self._preflight(locator)
        with self.operation_guard(locator.environment_id):
            control = self._load_control(locator)
            if not control.get("current_operation_id"):
                raise EnvironmentOperationError("environment has no operation to resume")
            lifecycle = control["lifecycle_status"]
            action = "setup" if lifecycle == "provisioning" else "teardown"
            try:
                if lifecycle == "provisioning":
                    raw_record = self.store.get_json(locator.records_bucket, locator.record_key)
                    raw_record = raw_record or control.get("pending_record")
                    if not raw_record:
                        raise EnvironmentOperationError("pending environment record is missing")
                    record = EnvironmentRecord.from_dict(raw_record, locator)
                    self._continue_setup(locator, control, record)
                    return
                if lifecycle == "deprovisioning":
                    self._continue_teardown(locator, control)
                    return
                raise EnvironmentOperationError("environment lifecycle cannot be resumed")
            except BaseException as exc:
                self._record_failure(locator, control, action, exc)
                raise

    def teardown(self, locator: EnvironmentLocator) -> None:
        self._preflight(locator)
        with self.operation_guard(locator.environment_id):
            control = self._load_control(locator)
            if control["lifecycle_status"] == "closed":
                return
            if control["lifecycle_status"] not in {"active", "provisioning"}:
                raise EnvironmentOperationError("environment is not ready for teardown")
            cleanup_stage = control.get("in_progress_stage") or control["completed_through"]
            stage_proofs = control.get("stage_proofs", {})
            if control.get("in_progress_proof"):
                stage_proofs = {
                    **stage_proofs,
                    cleanup_stage: control["in_progress_proof"],
                }
            operation_id = uuid4().hex
            updated = {
                **control,
                "lifecycle_status": "deprovisioning",
                "completed_through": cleanup_stage,
                "stage_proofs": stage_proofs,
                "current_operation_id": operation_id,
                "revision": int(control["revision"]) + 1,
                "updated_at": self.clock(),
            }
            updated.pop("target_through", None)
            updated.pop("reverify_stage", None)
            updated.pop("in_progress_stage", None)
            updated.pop("in_progress_proof", None)
            self.store.replace_control(
                locator.lock_table,
                updated,
                int(control["revision"]),
                expected_operation_id=control.get("current_operation_id"),
            )
            try:
                self._continue_teardown(locator, updated)
            except BaseException as exc:
                self._record_failure(locator, updated, "teardown", exc)
                raise

    def _continue_setup(
        self,
        locator: EnvironmentLocator,
        control: dict[str, Any],
        record: EnvironmentRecord,
    ) -> None:
        operation = self._operation(locator, control, "setup", "reserved")
        raw_record = self.store.get_json(locator.records_bucket, locator.record_key)
        if raw_record is None:
            operation = self._write_operation(locator, operation, phase="record_intent")
            self.store.create_json(locator.records_bucket, locator.record_key, record.to_dict())
        else:
            record = EnvironmentRecord.from_dict(raw_record, locator)
        self._require_record_control(record, control)
        operation = self._write_operation(locator, operation, phase="recorded")
        current = self._load_control(locator)
        operation_id = current["current_operation_id"]
        if not current.get("state_proof"):
            operation = self._write_operation(locator, operation, phase="environment_state_intent")
            state = self.state_factory(
                record.identity,
                record.resolved_config["backend"],
                record.state_keys["environment"],
            )
            proof = state.ensure()
            operation = self._write_operation(
                locator, operation, phase="environment_state_observed"
            )
            current = self._replace_current(
                locator,
                current,
                operation_id,
                state_proof=proof,
            )

        target = current.get("target_through", "environment")
        completed_index = STAGES.index(current["completed_through"])
        target_index = STAGES.index(target)
        if target_index < completed_index:
            raise EnvironmentOperationError("setup target precedes completed stage")
        stages_to_run = STAGES[completed_index + 1 : target_index + 1]
        if current.get("reverify_stage"):
            stages_to_run = (current["reverify_stage"],)
        for stage in stages_to_run:
            if self.stage_factory is None or self.stage_actions is None:
                raise EnvironmentOperationError("managed stage executor is unavailable")
            operation = self._write_operation(locator, operation, phase=f"{stage}_apply_intent")
            current = self._replace_current(
                locator,
                current,
                operation_id,
                in_progress_stage=stage,
            )
            stage_proofs = current.get("stage_proofs", {})
            values = self.stage_actions.values(stage, record, stage_proofs)
            stack = self.stage_factory(
                record.identity,
                record.resolved_config["backend"],
                record.state_keys[stage],
                stage,
                values,
            )
            stage_proof = stack.ensure()
            current = self._replace_current(
                locator,
                current,
                operation_id,
                in_progress_proof=stage_proof,
            )
            operation = self._write_operation(locator, operation, phase=f"{stage}_verify_intent")
            evidence = self.stage_actions.verify(stage, record, stage_proof)
            self.store.put_json(locator.records_bucket, locator.evidence_key(stage), evidence)
            operation = self._write_operation(locator, operation, phase=f"{stage}_observed")
            current = self._replace_current(
                locator,
                current,
                operation_id,
                completed_through=stage,
                stage_proofs={**stage_proofs, stage: stage_proof},
                in_progress_stage=None,
                in_progress_proof=None,
            )

        operation = self._write_operation(locator, operation, phase="completed", status="succeeded")
        current = self._load_control(locator)
        if current["lifecycle_status"] == "active" and not current.get("current_operation_id"):
            return
        self._require_current(current, operation_id, "provisioning")
        final_record = replace(record, completed_through=current["completed_through"])
        self.store.put_json(locator.records_bucket, locator.record_key, final_record.to_dict())
        completed = {
            **current,
            "lifecycle_status": "active",
            "revision": int(current["revision"]) + 1,
            "updated_at": self.clock(),
        }
        completed.pop("current_operation_id", None)
        completed.pop("pending_record", None)
        completed.pop("target_through", None)
        completed.pop("reverify_stage", None)
        completed.pop("in_progress_stage", None)
        completed.pop("in_progress_proof", None)
        self.store.replace_control(
            locator.lock_table,
            completed,
            int(current["revision"]),
            operation_id,
        )

    def _continue_teardown(self, locator: EnvironmentLocator, control: dict[str, Any]) -> None:
        self._require_current(control, control["current_operation_id"], "deprovisioning")
        raw_record = self.store.get_json(locator.records_bucket, locator.record_key)
        if raw_record is None:
            raw_record = control.get("pending_record")
            if raw_record is None:
                raise EnvironmentOperationError("environment record is missing")
            self.store.create_json(locator.records_bucket, locator.record_key, raw_record)
        record = EnvironmentRecord.from_dict(raw_record, locator)
        self._require_record_control(record, control)
        operation = self._operation(locator, control, "teardown", "acquired")
        operation_id = control["current_operation_id"]
        current = self._load_control(locator)
        while current["completed_through"] != "environment":
            stage = current["completed_through"]
            if stage not in STAGES[1:]:
                raise EnvironmentOperationError("executor does not support teardown of this stage")
            if self.stage_factory is None or self.stage_actions is None:
                raise EnvironmentOperationError("managed stage executor is unavailable")
            operation = self._write_operation(locator, operation, phase=f"{stage}_destroy_intent")
            stage_proofs = current.get("stage_proofs", {})
            values = self.stage_actions.values(stage, record, stage_proofs)
            stack = self.stage_factory(
                record.identity,
                record.resolved_config["backend"],
                record.state_keys[stage],
                stage,
                values,
            )
            before_destroy = getattr(self.stage_actions, "before_destroy", None)
            if before_destroy is not None:
                before_destroy(stage, record, stage_proofs.get(stage))
            destroy_proof = stack.destroy()
            teardown_evidence = self.stage_actions.verify_destroyed(
                stage,
                record,
                stage_proofs.get(stage),
                destroy_proof,
            )
            self.store.put_json(
                locator.records_bucket,
                locator.evidence_key(stage),
                {
                    "stage": stage,
                    "teardown": "passed",
                    "resource_addresses": [],
                    "state": destroy_proof,
                    "verification": teardown_evidence,
                },
            )
            previous = STAGES[STAGES.index(stage) - 1]
            current = self._replace_current(
                locator,
                current,
                operation_id,
                completed_through=previous,
            )
            operation = self._write_operation(locator, operation, phase=f"{stage}_destroyed")
        operation = self._write_operation(locator, operation, phase="state_inspection_intent")
        state = self.state_factory(
            record.identity, record.resolved_config["backend"], record.state_keys["environment"]
        )
        proof = state.ensure()
        operation = self._write_operation(locator, operation, phase="state_empty")
        self._write_operation(locator, operation, phase="completed", status="succeeded")
        current = self._load_control(locator)
        if current["lifecycle_status"] == "closed" and not current.get("current_operation_id"):
            return
        self._require_current(current, control["current_operation_id"], "deprovisioning")
        final_record = replace(record, completed_through="environment")
        self.store.put_json(locator.records_bucket, locator.record_key, final_record.to_dict())
        closed_at = self.clock()
        delete_after = (
            (datetime.fromisoformat(closed_at) + timedelta(days=record.evidence_retention_days))
            .isoformat()
            .replace("+00:00", "Z")
        )
        completed = {
            **current,
            "lifecycle_status": "closed",
            "revision": int(current["revision"]) + 1,
            "updated_at": closed_at,
            "closed_at": closed_at,
            "delete_after": delete_after,
            "state_proof": proof,
        }
        completed.pop("current_operation_id", None)
        completed.pop("pending_record", None)
        self.store.replace_control(
            locator.lock_table,
            completed,
            int(current["revision"]),
            control["current_operation_id"],
        )

    def _replace_current(
        self,
        locator: EnvironmentLocator,
        control: dict[str, Any],
        operation_id: str,
        **changes: Any,
    ) -> dict[str, Any]:
        self._require_current(control, operation_id, control["lifecycle_status"])
        updated = {
            **control,
            **changes,
            "revision": int(control["revision"]) + 1,
            "updated_at": self.clock(),
        }
        self.store.replace_control(
            locator.lock_table,
            updated,
            int(control["revision"]),
            operation_id,
        )
        return updated

    def _operation(
        self, locator: EnvironmentLocator, control: dict[str, Any], action: str, phase: str
    ) -> OperationRecord:
        operation_id = control["current_operation_id"]
        key = locator.operation_key(operation_id)
        raw = self.store.get_json(locator.records_bucket, key)
        if raw is not None:
            operation = OperationRecord.from_dict(raw, locator.environment_id)
            if operation.operation_id != operation_id or operation.action != action:
                raise EnvironmentOperationError("operation record differs from control")
            return operation
        now = self.clock()
        operation = OperationRecord(
            OPERATION_RECORD_SCHEMA_VERSION,
            "operation",
            operation_id,
            locator.environment_id,
            action,
            "running",
            phase,
            now,
            now,
        )
        self.store.create_json(locator.records_bucket, key, operation.to_dict())
        return operation

    def _write_operation(
        self,
        locator: EnvironmentLocator,
        operation: OperationRecord,
        *,
        phase: str,
        status: str = "running",
    ) -> OperationRecord:
        updated = replace(operation, phase=phase, status=status, updated_at=self.clock())
        self.store.put_json(
            locator.records_bucket, locator.operation_key(operation.operation_id), updated.to_dict()
        )
        try:
            self.progress(updated.action, updated.environment_id, updated.phase)
        except OSError:
            pass
        return updated

    def _record_failure(
        self,
        locator: EnvironmentLocator,
        control: dict[str, Any],
        action: str,
        error: BaseException,
    ) -> None:
        try:
            operation = self._operation(locator, control, action, "interrupted")
            message = (
                str(error) if isinstance(error, EnvironmentOperationError) else type(error).__name__
            )
            failed = replace(
                operation,
                status="failed",
                updated_at=self.clock(),
                error=message,
            )
            self.store.put_json(
                locator.records_bucket,
                locator.operation_key(operation.operation_id),
                failed.to_dict(),
            )
        except BaseException:  # noqa: BLE001 -- diagnostics cannot replace the primary failure
            return

    def _preflight(self, locator: EnvironmentLocator) -> None:
        self.store.preflight(locator.records_bucket, locator.records_region, locator.lock_table)

    def _load_control(self, locator: EnvironmentLocator) -> dict[str, Any]:
        control = self.store.get_control(locator.lock_table, locator.control_key)
        if control is None:
            raise EnvironmentOperationError("environment control record is missing")
        allowed = {
            "LockID",
            "schema_version",
            "record_type",
            "composition",
            "environment_id",
            "account_id",
            "region",
            "records_bucket",
            "records_region",
            "lock_table",
            "config_sha256",
            "lifecycle_status",
            "completed_through",
            "current_operation_id",
            "revision",
            "created_at",
            "updated_at",
            "pending_record",
            "state_proof",
            "stage_proofs",
            "target_through",
            "reverify_stage",
            "in_progress_stage",
            "in_progress_proof",
            "closed_at",
            "delete_after",
        }
        if set(control) - allowed:
            raise EnvironmentOperationError("environment control contains unsupported fields")
        expected = {
            "LockID": locator.control_key,
            "schema_version": CONTROL_SCHEMA_VERSION,
            "record_type": "environment_control",
            "composition": COMPOSITION,
            "environment_id": locator.environment_id,
            "account_id": locator.expected_account_id,
            "records_bucket": locator.records_bucket,
            "records_region": locator.records_region,
            "lock_table": locator.lock_table,
        }
        if any(control.get(key) != value for key, value in expected.items()):
            raise EnvironmentOperationError("environment control identity differs from locator")
        if control.get("lifecycle_status") not in {
            "provisioning",
            "active",
            "deprovisioning",
            "closed",
        }:
            raise EnvironmentOperationError("environment control lifecycle is invalid")
        if control.get("completed_through") not in STAGES:
            raise EnvironmentOperationError("environment completed stage is invalid")
        if type(control.get("revision")) is not int or control["revision"] < 1:
            raise EnvironmentOperationError("environment control revision is invalid")
        lifecycle = control["lifecycle_status"]
        current = control.get("current_operation_id")
        if lifecycle in {"provisioning", "deprovisioning"} and not current:
            raise EnvironmentOperationError("mutable environment lifecycle lacks an operation")
        if lifecycle in {"active", "closed"} and current:
            raise EnvironmentOperationError("stable environment lifecycle has an operation")
        target = control.get("target_through")
        if lifecycle == "provisioning" and (
            target not in STAGES
            or STAGES.index(target) < STAGES.index(control["completed_through"])
        ):
            raise EnvironmentOperationError("provisioning environment target is invalid")
        if control.get("reverify_stage") not in {None, control["completed_through"]}:
            raise EnvironmentOperationError("stage re-verification target is invalid")
        in_progress = control.get("in_progress_stage")
        if in_progress is not None and (
            lifecycle != "provisioning"
            or in_progress not in STAGES[1:]
            or STAGES.index(in_progress) > STAGES.index(target)
        ):
            raise EnvironmentOperationError("in-progress stage is invalid")
        if control.get("in_progress_proof") is not None and in_progress is None:
            raise EnvironmentOperationError("in-progress proof lacks a stage")
        if lifecycle == "closed" and not (control.get("closed_at") and control.get("delete_after")):
            raise EnvironmentOperationError("closed environment lacks retention timestamps")
        return control

    @staticmethod
    def _require_record_control(record: EnvironmentRecord, control: dict[str, Any]) -> None:
        if (
            record.identity.environment_id != control["environment_id"]
            or record.identity.account_id != control["account_id"]
            or record.identity.region != control["region"]
            or record.config_sha256 != control["config_sha256"]
        ):
            raise EnvironmentOperationError("environment record differs from control")
        if (
            control["lifecycle_status"] in {"active", "closed"}
            and record.completed_through != control["completed_through"]
        ):
            raise EnvironmentOperationError("environment record differs from control")

    def _new_control(
        self, record: EnvironmentRecord, lock_table: str, operation_id: str, target: str
    ) -> dict[str, Any]:
        backend = record.resolved_config["backend"]
        return {
            "LockID": f"molejo-env/{record.identity.environment_id}",
            "schema_version": CONTROL_SCHEMA_VERSION,
            "record_type": "environment_control",
            "composition": COMPOSITION,
            "environment_id": record.identity.environment_id,
            "account_id": record.identity.account_id,
            "region": record.identity.region,
            "records_bucket": backend["records_bucket"],
            "records_region": backend["records_region"],
            "lock_table": lock_table,
            "config_sha256": record.config_sha256,
            "lifecycle_status": "provisioning",
            "completed_through": "environment",
            "target_through": target,
            "current_operation_id": operation_id,
            "revision": 1,
            "created_at": record.created_at,
            "updated_at": record.created_at,
            "pending_record": record.to_dict(),
        }

    @staticmethod
    def _require_current(control: dict[str, Any], operation_id: str, lifecycle: str) -> None:
        if (
            control.get("current_operation_id") != operation_id
            or control.get("lifecycle_status") != lifecycle
        ):
            raise EnvironmentOperationError("environment operation changed")

    @staticmethod
    def _random_id() -> str:
        return "".join(secrets.choice(ID_ALPHABET) for _ in range(5))
