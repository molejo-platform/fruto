# AWS Fargate + K3s composition

This package contains the contracts and local environment lifecycle for the
`aws-fargate-k3s` test composition. The Control Plane and Console are intended to
run on ECS Fargate, while application workloads run on a single-server K3s cluster.

The version 1 configuration remains side-effect free. The runner implements the
complete minimal path from environment reservation through conformance-tested
stateless and stateful applications.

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
6. `cluster` also requires `cluster`;
7. `runtime` connects the configured Control Plane and cluster;
8. `stateless_application` also requires `domain` and runs the HTTP application proof;
9. `stateful_application` adds a source-restricted PostgreSQL TCP route and runs
   the persistence and volume-lifecycle proof.

Sections may be supplied early and are validated whenever present. Runtime and
application settings intentionally reuse the existing sections so the local lab
does not introduce configuration that the minimal path does not need.
Version 1 supports only the accepted low-cost topology: `linux/arm64`, Fargate
`512/1024`, one `t4g.small` K3s node with a 20 GiB disk, and one task replica.
Additional shapes require an explicit contract change and their own acceptance.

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
  --through stateful_application \
  --profile cp-sandbox \
  --apply
```

Operate the recorded target without configuration overrides:

```bash
tools/testing/aws-fargate-k3s-lab.sh status \
  --locator .local/aws-fargate-k3s/environment.json \
  --profile cp-sandbox

tools/testing/aws-fargate-k3s-lab.sh advance \
  --locator .local/aws-fargate-k3s/environment.json \
  --through database \
  --profile cp-sandbox \
  --apply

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

`setup` defaults to `environment`; `--through` can select any implemented stage.
`advance` adds missing stages and, when the requested stage is already complete,
reapplies and verifies that stage without replacing its resources. `resume` is for
a stopped local process. It inspects the remote journal and states before continuing
the same operation; it does not implement a distributed takeover. `status` performs
no remote writes.

Mutating commands print each durable operation phase to standard error as soon as it
is recorded, for example `[teardown abcde] database_destroy_intent`. Standard output
remains available for the setup locator JSON. A failed SSM command reports its command
ID, instance ID, terminal status and response code so the operator can inspect that
invocation directly; remote output is not echoed because it may contain sensitive data.

Teardown destroys every environment-owned stage in reverse order, removes runtime
secrets and temporary Kubernetes edge resources, and then proves the providerless
environment state. It preserves Foundation inputs and retained S3 evidence, and
records `closed_at` plus `delete_after`. A state or stage unknown to this executor
blocks cleanup instead of being ignored. If setup was interrupted after a managed
stack started, the recorded in-progress stage is included in cleanup even before it
passed acceptance.

## Implemented stage boundaries

- `registry` creates four immutable ECR repositories, a repository-scoped pull
  policy and `/outputs/registry`. The local publisher builds the configured Git
  revision, pushes and pulls images by digest, uploads `molejoctl` and deterministic
  chart archives to S3, then writes `artifacts/delivery.json`. Its Docker credentials
  live only in a temporary `DOCKER_CONFIG`.
- `database` creates one private Single-AZ RDS PostgreSQL instance, its subnet group,
  database/probe security groups, a versioned SSM SecureString and `/outputs/database`.
  A temporary public-subnet EC2 uses SSM, applies the Control Plane migrations from
  the recorded image, verifies TLS read/write, and is terminated before the stage
  completes.
- `control_plane_host` creates an empty ECS cluster, separate execution/task roles,
  a short-retention log group, task/ALB security groups, an ALB, target group without
  targets, HTTPS listener, Route 53 alias and `/outputs/control-plane-host`. The TLS
  probe verifies DNS, alias, listener certificate, public subnet routes and hostname
  validation while reporting that no Control Plane service is installed.
- `control_plane` runs migrations and bootstrap as finite Fargate jobs, then starts
  one Control Plane and Console task. The Console proxies `/api` over task-local HTTP;
  public TLS terminates at the environment ALB. Owner credentials exist only as SSM
  SecureStrings and a transient local password file used by conformance.
- `cluster` creates one SSM-managed EC2 K3s server without inbound administration.
  It installs the upstream ECR credential provider and proves two digest pulls with
  a K3s restart between them.
- `runtime` adds private Cloud Map discovery and one security-group path for Agent
  mTLS. It enrolls the Agent with a one-use token, installs the native Molejo chart,
  attaches the cluster to the workspace and proves recovery after a Control Plane
  task replacement.
- `stateless_application` copies the selected immutable Testkit image into the
  environment ECR repository, routes its temporary Gateway through a host-based
  rule on the Control Plane ALB, and requires passing `alpha-core` and
  `http-publication` reports with cleanup. The stage owns the rule, target group,
  two security-group rules and DNS aliases; teardown preserves the shared ALB.
- `stateful_application` reuses the public K3s node and Traefik Gateway with a
  fixed TCP NodePort. Its Security Group rule admits one configured IPv4 `/32`;
  no NLB or second EC2 instance is created. PostgreSQL terminates its own TLS
  after the `TCPRoute`, while the Control Plane stores versioned secret values
  in an environment-owned encrypted DynamoDB table. The compiled
  `stateful-application/v1` profile proves a real SQL write, Pod recreation, read
  on a new connection, invalid credentials, denied source, retained-volume
  behavior, explicit volume deletion, and fixture cleanup.

After OpenTofu reaches an empty state, teardown also checks the corresponding AWS
APIs. The checks cover ECR repositories and policies, RDS instance/snapshots/backups,
temporary probes, EC2 and volumes, secrets and parameters, service discovery, task
definitions, and the ECS/ALB/IAM/log/DNS resources.

An AWS run additionally needs OpenTofu 1.12.6, Docker Buildx, Go, OpenSSL, `psql`, and permissions
for the resources above. The local gates use controlled adapters and require no
credentials.

The shared bucket currently has no automatic expiration. A Foundation-owned S3
Lifecycle policy may later enforce the recorded retention without giving this
runner authority to change or recursively clean the shared bucket.

The Testkit source is resolved from the latest published release when this stage
starts and its immutable digest is recorded. If verification stops before the
stage proof is committed, a later resume can observe a newer latest release; a
future reusable suite input should make that source explicit.

## Lifecycle and outputs

Foundation resources have `lifecycle_scope: provided` and are preserved. ECR,
RDS and the Fargate hosting infrastructure have `lifecycle_scope: environment`
and are removed by the identity-checked environment teardown. Suite fixtures are
run-owned and do not belong in environment setup.

The typed outputs are `RegistryOutput`, `DatabaseOutput`, `ControlPlaneHostOutput`,
`ControlPlaneOutput`, and `ClusterOutput`. Every output validates composition,
component, environment, account, and region. Secrets are represented only by an
SSM SecureString name and positive version under the environment namespace.

Run the offline gate with:

```bash
just lab-check
```
