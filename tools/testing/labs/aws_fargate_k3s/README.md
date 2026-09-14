# AWS Fargate + K3s composition

This package contains the contracts and minimal environment lifecycle for the
`aws-fargate-k3s` test composition. The Control Plane and Console are intended to
run on ECS Fargate, while application workloads run on a single-server K3s cluster.

The version 1 configuration remains side-effect free. The environment lifecycle
uses its resolved `environment` stage to reserve an identity, persist records and
prove an isolated providerless OpenTofu state. Later stages add their own resources
and teardown; this lifecycle does not provision ECR, RDS, ECS, EC2 or K3s.

## Inputs and stages

Creation uses `CompositionConfig`. Status, resume and teardown use the narrower
version 2 `EnvironmentLocator`, whose record key is always derived as:

```text
tests/molejo/environments/<environment_id>/environment.json
```

The configured lock table is part of the locator so another local invocation can
find a reservation made before the S3 record existed. Credentials and profiles
remain local execution inputs.

The supported `through` values are cumulative:

1. `environment` requires environment identity policy, AWS target, shared record
   backend, and evidence retention;
2. `registry` also requires `registry` and `artifacts`;
3. `database` also requires `network` and `database`;
4. `control_plane_host` also requires `domain` and `control_plane_host`;
5. `control_plane` also requires `control_plane`;
6. `cluster` also requires `cluster`.

Sections for known later stages may be supplied early and are validated whenever
present. `cluster_connection` and application suites are outside the version 1
setup-stage contract.

Load and resolve the synthetic example without credentials:

```python
from pathlib import Path

from tools.testing.labs.aws_fargate_k3s import (
    CompositionConfig,
    EnvironmentIdentity,
    resolve,
)

document = Path("tools/testing/labs/aws_fargate_k3s/config.example.json").read_text()
config = CompositionConfig.from_json(document)
identity = EnvironmentIdentity("k7m2q", config.aws.account_id, config.aws.region)
resolved = resolve(config, "cluster", identity)
```

## Real infrastructure references

Real values are intentionally absent from the checked-in example. Before an
authorized AWS execution, copy the current operator-provided values into a private
ignored `.local/` configuration and verify them live in the target account.

The current Foundation inventory is documented in the sibling repository at:

```text
../foundation/iac/cloudformation/lab-tls/README.md
```

That inventory supplies the shared records bucket, backend region, lock table,
VPC, public subnets and availability zones, Route 53 hosted zone, and ACM
certificate. The composition must receive those values as configuration; runtime
code must not read the sibling Foundation checkout. A snapshot is not proof that
a resource still exists or belongs to the active AWS account.

## Environment lifecycle

Prepare a private configuration with current Foundation values. Setup writes the
locator immediately after the conditional DynamoDB reservation:

```bash
tools/testing/aws-fargate-k3s-lab.sh setup \
  --config .local/aws-fargate-k3s/config.json \
  --locator-out .local/aws-fargate-k3s/environment.json \
  --profile cp-sandbox \
  --apply
```

Operate the recorded target without configuration overrides:

```bash
tools/testing/aws-fargate-k3s-lab.sh status \
  --locator .local/aws-fargate-k3s/environment.json \
  --profile cp-sandbox

tools/testing/aws-fargate-k3s-lab.sh resume \
  --locator .local/aws-fargate-k3s/environment.json \
  --profile cp-sandbox \
  --apply

tools/testing/aws-fargate-k3s-lab.sh teardown \
  --locator .local/aws-fargate-k3s/environment.json \
  --profile cp-sandbox \
  --confirm-environment '<environment-id>' \
  --apply
```

`resume` is for a stopped local process. It inspects the remote journal and state
before continuing the same operation; it does not implement a distributed takeover.
`status` performs no remote writes. Teardown in this milestone accepts only
`completed_through: environment`, proves that the state has no resources, preserves
Foundation inputs and records `closed_at` plus `delete_after`.

The shared bucket currently has no automatic expiration. A Foundation-owned S3
Lifecycle policy may later enforce the recorded retention without giving this
runner authority to change or recursively clean the shared bucket.

## Lifecycle and outputs

Foundation resources have `lifecycle_scope: provided` and are preserved. ECR,
RDS, the Fargate host/service, and the K3s host have `lifecycle_scope: environment`
and are removed only by a future identity-checked environment teardown. Suite
fixtures are run-owned and do not belong in environment setup.

The four public outputs are `RegistryOutput`, `DatabaseOutput`,
`ControlPlaneOutput`, and `ClusterOutput`. Every output validates composition,
component, environment, account, and region. Secrets are represented only by an
SSM SecureString name and positive version under the environment namespace.

Run the offline gate with:

```bash
just lab-check
```
