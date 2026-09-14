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
        if self.fail_phase_once == value.get("phase"):
            self.fail_phase_once = None
            raise EnvironmentOperationError("injected interruption")

    def get_json(self, bucket, key):
        value = self.objects.get((bucket, key))
        return deepcopy(value) if value else None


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


def manager(store, states, ids):
    values = iter(ids)
    return EnvironmentManager(
        store,
        states,
        id_generator=lambda: next(values),
        clock=lambda: "2026-09-14T20:00:00Z",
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
    store.fail_phase_once = "state_observed"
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


def test_teardown_rejects_a_stage_owned_by_a_future_milestone():
    store = FakeStore()
    states = FakeStateFactory()
    locator = setup_environment(store, states, ["aaaaa"])
    control = store.controls[("locks", locator.control_key)]
    control["completed_through"] = "registry"

    with pytest.raises(EnvironmentOperationError, match="does not support teardown"):
        manager(store, states, []).teardown(locator)
