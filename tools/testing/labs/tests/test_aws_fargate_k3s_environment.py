from copy import deepcopy

import pytest
from tools.testing.labs.aws_fargate_k3s import CompositionConfig
from tools.testing.labs.aws_fargate_k3s.environment import EnvironmentManager
from tools.testing.labs.aws_fargate_k3s.model import EnvironmentOperationError


def minimal_config():
    return CompositionConfig.from_dict(
        {
            "schema_version": 1,
            "composition": "aws-fargate-k3s",
            "environment": {
                "owner": "developer@example.invalid",
                "expires_at": "2026-09-21T18:00:00Z",
            },
            "aws": {"account_id": "111122223333", "region": "us-east-1"},
            "backend": {
                "records_bucket": "records",
                "records_region": "us-east-1",
                "lock_table": "locks",
                "state_prefix": "state/",
            },
            "evidence_retention_days": 30,
        }
    )


def complete_config():
    value = minimal_config().to_dict()
    value.update(
        registry={"type": "ecr"},
        artifacts={
            "source_revision": "a" * 40,
            "image_platform": "linux/arm64",
        },
        network={
            "vpc_id": "vpc-0123456789abcdef0",
            "public_subnets": [
                {
                    "subnet_id": "subnet-0123456789abcdef0",
                    "availability_zone": "us-east-1a",
                },
                {
                    "subnet_id": "subnet-0fedcba9876543210",
                    "availability_zone": "us-east-1b",
                },
            ],
        },
        database={
            "postgres_version": "16.4",
            "instance_class": "db.t4g.micro",
            "storage_gib": 20,
            "multi_az": False,
        },
        domain={
            "type": "public_aws",
            "base_domain": "lab.example.invalid",
            "hosted_zone_id": "Z0123456789EXAMPLE",
            "certificate_arn": (
                "arn:aws:acm:us-east-1:111122223333:"
                "certificate/00000000-0000-4000-8000-000000000000"
            ),
        },
        control_plane_host={
            "type": "ecs_fargate",
            "architecture": "arm64",
            "cpu": 512,
            "memory_mib": 1024,
            "log_retention_days": 7,
        },
    )
    return CompositionConfig.from_dict(value)


class FakeStore:
    def __init__(self):
        self.controls = {}
        self.objects = {}
        self.writes = 0
        self.fail_operation_create_once = False
        self.fail_phase_once = None

    def preflight(self, bucket, region, table):
        assert (bucket, region, table) == ("records", "us-east-1", "locks")

    def reserve(self, table, item):
        key = (table, item["LockID"])
        if key in self.controls:
            return False
        self.controls[key] = deepcopy(item)
        self.writes += 1
        return True

    def get_control(self, table, key):
        value = self.controls.get((table, key))
        return deepcopy(value) if value else None

    def replace_control(self, table, item, expected_revision, expected_operation_id):
        key = (table, item["LockID"])
        current = self.controls[key]
        assert current["revision"] == expected_revision
        assert current.get("current_operation_id") == expected_operation_id
        self.controls[key] = deepcopy(item)
        self.writes += 1

    def create_json(self, bucket, key, value):
        if self.fail_operation_create_once and "/operations/" in key:
            self.fail_operation_create_once = False
            raise EnvironmentOperationError("injected interruption")
        target = (bucket, key)
        if target in self.objects:
            raise EnvironmentOperationError("remote record already exists")
        self.objects[target] = deepcopy(value)
        self.writes += 1

    def put_json(self, bucket, key, value):
        self.objects[(bucket, key)] = deepcopy(value)
        self.writes += 1
        if self.fail_phase_once is not None and self.fail_phase_once == value.get("phase"):
            self.fail_phase_once = None
            raise EnvironmentOperationError("injected interruption")

    def get_json(self, bucket, key):
        value = self.objects.get((bucket, key))
        return deepcopy(value) if value else None

    def object_exists(self, bucket, key):
        return (bucket, key) in self.objects


class FakeStateFactory:
    def __init__(self):
        self.states = {}
        self.apply_count = 0
        self.fail_after_apply_once = False

    def __call__(self, identity, backend, state_key):
        factory = self

        class State:
            def proof(self):
                return {
                    "lineage": "lineage-1",
                    "serial": 1,
                    "resource_addresses": [],
                    "outputs": {
                        "composition": "aws-fargate-k3s",
                        "environment_id": identity.environment_id,
                        "account_id": identity.account_id,
                        "region": identity.region,
                        "state_key": state_key,
                        "lock_table": backend["lock_table"],
                        "lock_mode": "dynamodb",
                        "opentofu_version": "1.12.6",
                    },
                }

            def ensure(self):
                if state_key not in factory.states:
                    factory.apply_count += 1
                    factory.states[state_key] = self.proof()
                    if factory.fail_after_apply_once:
                        factory.fail_after_apply_once = False
                        raise EnvironmentOperationError("injected interruption")
                return self.proof()

            def prove(self):
                if state_key not in factory.states:
                    raise EnvironmentOperationError("state absent")
                return self.proof()

        return State()


class FakeManagedFactory:
    def __init__(self):
        self.states = {}
        self.applies = []
        self.destroys = []
        self.fail_after_apply_once = None

    def __call__(self, identity, backend, state_key, stage, values):
        factory = self

        class Stack:
            @staticmethod
            def _proof():
                return {
                    "lineage": f"lineage-{stage}",
                    "serial": 1,
                    "resource_addresses": [f"aws_test.{stage}"],
                    "outputs": {
                        "identity": {
                            "composition": "aws-fargate-k3s",
                            "environment_id": identity.environment_id,
                            "account_id": identity.account_id,
                            "region": identity.region,
                            "stage": stage,
                        },
                        "values": values,
                    },
                }

            def ensure(self):
                if state_key not in factory.states:
                    factory.applies.append(stage)
                    factory.states[state_key] = self._proof()
                    if factory.fail_after_apply_once == stage:
                        factory.fail_after_apply_once = None
                        raise EnvironmentOperationError("injected managed interruption")
                return factory.states[state_key]

            def destroy(self):
                factory.destroys.append(stage)
                proof = deepcopy(factory.states[state_key])
                proof["resource_addresses"] = []
                factory.states[state_key] = proof
                return proof

        return Stack()


class FakeStageActions:
    def __init__(self):
        self.verified = []
        self.destroyed = []

    def values(self, stage, record, stage_proofs):
        return {"stage": stage, "previous": sorted(stage_proofs)}

    def verify(self, stage, record, proof):
        self.verified.append(stage)
        return {"stage": stage, "result": "passed"}

    def verify_destroyed(self, stage, record, proof, destroy_proof):
        self.destroyed.append(stage)
        return {"stage": stage, "result": "absent"}


def manager(store, states, ids):
    values = iter(ids)
    return EnvironmentManager(
        store,
        states,
        id_generator=lambda: next(values),
        clock=lambda: "2026-09-14T20:00:00Z",
    )


def stage_manager(store, states, stages, actions, ids, progress=None):
    values = iter(ids)
    return EnvironmentManager(
        store,
        states,
        stage_factory=stages,
        stage_actions=actions,
        id_generator=lambda: next(values),
        clock=lambda: "2026-09-14T20:00:00Z",
        progress=progress,
    )


def setup_environment(store, states, ids):
    locators = []
    value = manager(store, states, ids).setup(minimal_config(), locators.append)
    assert locators == [value]
    return value


def test_three_environments_are_isolated_and_collision_moves_to_next_id():
    store = FakeStore()
    states = FakeStateFactory()
    first = setup_environment(store, states, ["aaaaa"])
    second = setup_environment(store, states, ["aaaaa", "bbbbb"])
    third = setup_environment(store, states, ["ccccc"])

    assert [first.environment_id, second.environment_id, third.environment_id] == [
        "aaaaa",
        "bbbbb",
        "ccccc",
    ]
    assert len(store.controls) == 3
    assert states.apply_count == 3
    for locator in (first, second, third):
        control = store.get_control(locator.lock_table, locator.control_key)
        assert control["lifecycle_status"] == "active"
        assert control["state_proof"]["resource_addresses"] == []


def test_resume_after_reservation_uses_the_pending_remote_record():
    store = FakeStore()
    store.fail_operation_create_once = True
    states = FakeStateFactory()
    locators = []
    value = manager(store, states, ["aaaaa"])

    with pytest.raises(EnvironmentOperationError, match="injected interruption"):
        value.setup(minimal_config(), locators.append)

    value.resume(locators[0])
    control = store.get_control("locks", "molejo-env/aaaaa")
    assert control["lifecycle_status"] == "active"
    assert "pending_record" not in control
    assert states.apply_count == 1


def test_resume_observes_existing_state_instead_of_applying_twice():
    store = FakeStore()
    states = FakeStateFactory()
    states.fail_after_apply_once = True
    locators = []
    value = manager(store, states, ["aaaaa"])

    with pytest.raises(EnvironmentOperationError, match="injected interruption"):
        value.setup(minimal_config(), locators.append)

    value.resume(locators[0])
    assert states.apply_count == 1
    assert store.get_control("locks", "molejo-env/aaaaa")["lifecycle_status"] == "active"


def test_resume_after_observed_state_finishes_the_same_operation():
    store = FakeStore()
    store.fail_phase_once = "environment_state_observed"
    states = FakeStateFactory()
    locators = []
    value = manager(store, states, ["aaaaa"])

    with pytest.raises(EnvironmentOperationError, match="injected interruption"):
        value.setup(minimal_config(), locators.append)

    operation_id = store.get_control("locks", "molejo-env/aaaaa")["current_operation_id"]
    value.resume(locators[0])
    operation = store.get_json("records", locators[0].operation_key(operation_id))
    assert operation["status"] == "succeeded"
    assert operation["phase"] == "completed"
    assert states.apply_count == 1


def test_status_is_read_only_and_teardown_preserves_other_environments():
    store = FakeStore()
    states = FakeStateFactory()
    locators = [
        setup_environment(store, states, [environment_id])
        for environment_id in ("aaaaa", "bbbbb", "ccccc")
    ]
    before = store.writes
    status = manager(store, states, []).status(locators[1])
    assert store.writes == before
    assert status["lifecycle_status"] == "active"
    assert status["states_present"] == {"environment": False}

    snapshots = {
        locator.environment_id: store.get_control(locator.lock_table, locator.control_key)
        for locator in locators
    }
    manager(store, states, []).teardown(locators[1])

    assert store.get_control("locks", "molejo-env/bbbbb")["lifecycle_status"] == "closed"
    assert store.get_control("locks", "molejo-env/bbbbb")["delete_after"] == (
        "2026-10-14T20:00:00Z"
    )
    for environment_id in ("aaaaa", "ccccc"):
        assert (
            store.get_control("locks", f"molejo-env/{environment_id}") == snapshots[environment_id]
        )


def test_teardown_rejects_a_completed_stage_without_an_executor():
    store = FakeStore()
    states = FakeStateFactory()
    locator = setup_environment(store, states, ["aaaaa"])
    control = store.controls[("locks", locator.control_key)]
    control["completed_through"] = "control_plane"

    with pytest.raises(EnvironmentOperationError, match="managed stage executor is unavailable"):
        manager(store, states, []).teardown(locator)


def test_setup_through_control_plane_host_runs_each_owned_stage_once():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    actions = FakeStageActions()
    locators = []
    value = stage_manager(store, environment_states, stages, actions, ["aaaaa"])

    locator = value.setup(complete_config(), locators.append, "control_plane_host")

    control = store.get_control("locks", locator.control_key)
    record = store.get_json("records", locator.record_key)
    assert control["lifecycle_status"] == "active"
    assert control["completed_through"] == "control_plane_host"
    assert record["completed_through"] == "control_plane_host"
    assert list(record["state_keys"]) == [
        "environment",
        "registry",
        "database",
        "control_plane_host",
    ]
    assert stages.applies == ["registry", "database", "control_plane_host"]
    assert actions.verified == ["registry", "database", "control_plane_host"]


def test_progress_reports_durable_operation_phases():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    actions = FakeStageActions()
    progress = []
    value = stage_manager(
        store,
        environment_states,
        stages,
        actions,
        ["aaaaa"],
        lambda action, environment_id, phase: progress.append((action, environment_id, phase)),
    )

    value.setup(complete_config(), lambda _locator: None, "registry")

    assert ("setup", "aaaaa", "registry_apply_intent") in progress
    assert ("setup", "aaaaa", "registry_verify_intent") in progress
    assert progress[-1] == ("setup", "aaaaa", "completed")


def test_advance_reuses_environment_and_only_applies_missing_stages():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    actions = FakeStageActions()
    locators = []
    value = stage_manager(store, environment_states, stages, actions, ["aaaaa"])
    locator = value.setup(complete_config(), locators.append)

    value.advance(locator, "database")

    assert environment_states.apply_count == 1
    assert stages.applies == ["registry", "database"]
    assert store.get_control("locks", locator.control_key)["completed_through"] == "database"

    value.advance(locator, "database")
    assert stages.applies == ["registry", "database"]
    assert actions.verified == ["registry", "database", "database"]


def test_resume_observes_managed_state_before_finishing_stage():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    stages.fail_after_apply_once = "registry"
    actions = FakeStageActions()
    locators = []
    value = stage_manager(store, environment_states, stages, actions, ["aaaaa"])

    with pytest.raises(EnvironmentOperationError, match="managed interruption"):
        value.setup(complete_config(), locators.append, "registry")

    value.resume(locators[0])
    assert stages.applies == ["registry"]
    assert actions.verified == ["registry"]


def test_teardown_after_interrupted_stage_destroys_the_in_progress_stack():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    stages.fail_after_apply_once = "registry"
    actions = FakeStageActions()
    locators = []
    value = stage_manager(store, environment_states, stages, actions, ["aaaaa"])

    with pytest.raises(EnvironmentOperationError, match="managed interruption"):
        value.setup(complete_config(), locators.append, "registry")

    value.teardown(locators[0])

    control = store.get_control("locks", locators[0].control_key)
    assert stages.destroys == ["registry"]
    assert actions.destroyed == ["registry"]
    assert control["lifecycle_status"] == "closed"
    assert control["completed_through"] == "environment"


def test_teardown_destroys_owned_stages_in_reverse_and_closes_environment():
    store = FakeStore()
    environment_states = FakeStateFactory()
    stages = FakeManagedFactory()
    actions = FakeStageActions()
    locators = []
    value = stage_manager(store, environment_states, stages, actions, ["aaaaa"])
    locator = value.setup(complete_config(), locators.append, "control_plane_host")

    value.teardown(locator)

    control = store.get_control("locks", locator.control_key)
    assert stages.destroys == ["control_plane_host", "database", "registry"]
    assert actions.destroyed == ["control_plane_host", "database", "registry"]
    assert control["lifecycle_status"] == "closed"
    assert control["completed_through"] == "environment"
    assert store.get_json("records", locator.record_key)["completed_through"] == "environment"
