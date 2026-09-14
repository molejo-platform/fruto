# Disposable infrastructure for Molejo tests

Molejo owns these concrete test stacks. OpenTofu provisions compute and dedicated
security groups on supplied existing networking; Ansible configures the guests.
The Python harness coordinates preflight, verification, durable ownership and
reverse-order teardown. No sibling repository is a runtime dependency.

- [Registry lab](registry/README.md): one small EC2 registry, private TLS and
  Parameter Store credentials, authenticated push/pull and destruction.
- [K3s lab](k3s/README.md): registry first, then one EC2 K3s server, cold image
  pulls, runnable workloads, restart recovery and ordered destruction.
- [Molejo installation](k3s_install/README.md): compose the K3s lab with a local
  Linux/amd64 build, native runtime/Control Plane installation and cleanup recovery.
- [AWS Fargate + K3s composition](aws_fargate_k3s/README.md): reserve an environment
  identity, persist its remote records and prove an isolated providerless state.

Registry and K3s checks establish infrastructure readiness; the installation
composition additionally verifies the native Molejo installer on that substrate.
Molejo product journeys belong in `tools/internal/conformance`; invoking those
profiles on this target remains a subsequent integration.
Foundation remains responsible for its reference installation artifacts.

## Local development

Use uv **0.11.26** and Python **3.12.14**, the versions used by CI. From the
Molejo root, prepare this checkout's environment from the committed lock:

```sh
export UV_CACHE_DIR="$PWD/.local/cache/uv"
export UV_PROJECT_ENVIRONMENT="$PWD/.local/venvs/aws-lab"
uv sync --project tools/testing/labs --python 3.12.14 --locked --group dev
ANSIBLE_LOCAL_TEMP=/tmp/molejo-lab-ansible \
  .local/venvs/aws-lab/bin/ansible-galaxy collection install \
  -r tools/testing/labs/collections.yml -p .local/ansible-collections
just lab-check
just script-check
```

`pyproject.toml` owns Python dependencies; `uv.lock` fixes their resolution.
The Ansible collection and OpenTofu providers keep their separate locks.
Guest Python remains managed by the playbooks. Preparation may download packages;
`lab-check` runs Ruff lint, Ruff format checking and pytest without AWS access.
Its isolated-checkout test creates its own environment using the prepared uv cache
with `--offline`; it neither copies the current environment nor downloads packages.

The wrappers require `.local/venvs/aws-lab/bin/python` in their own checkout,
including for `--help`, and work when invoked outside the repository root.
They never fall back to a global Python. Live acceptance uses these shell entry
points with explicit configuration and `--apply`; consult each lab guide for
external binaries and AWS prerequisites.

When stack preparation, paths or dependencies change, also check both Ansible
playbooks with `--syntax-check` and both stacks with `tofu fmt -check`.
Run `tofu init -backend=false -lockfile=readonly -input=false` followed by
`tofu validate` in temporary copies of each stack, retaining its provider lock.
These checks may initialize providers but never plan or provision AWS resources.

Keep run inputs and journals in a fresh private directory under `.local/`.
Never copy virtual environments, old run state, credentials or evidence between
repositories. New installations recreate dependencies from the manifests here.
A failed cleanup must retain its journal for `down`; never delete that working
set until resource absence has been verified. Published evidence must be sanitized.

## Repository migration acceptance — 2026-09-12

The Registry and K3s stacks, playbooks, helpers and tests were transferred from
Foundation into this directory. Imports, artifact paths, shell entry points and
local dependency installation now resolve from the Molejo checkout. Existing
execution journals and credentials were not transferred.

The offline suite passed 46 tests, including an isolated checkout with no sibling
repository or inherited Python path. Ruff, ShellCheck, Ansible syntax, OpenTofu
formatting and Molejo distribution tests passed. The remaining Foundation suite
passed 119 tests after removal of the transferred code.

A fresh AWS cycle from these entry points passed registry TLS/authentication,
push/pull by digest, three uncached K3s workload exercises, internal service/DNS
checks, registry and K3s restart recovery, missing-image classification, Ansible
idempotence and empty plans for both stacks. This validates the existing lab
flow after relocation; installation of Molejo on this target remains separate.

Ordered teardown and a repeated `down` passed. Independent AWS reads confirmed
two terminated instances, two absent volumes, two absent security groups, removal
of the registry ingress and three run parameters, and absence of the temporary
IAM role/profile and transport bucket. Existing network configuration matched the
pre-run snapshot. Credential checks found no matches in the examined source,
state or reports. Private acceptance evidence stays under ignored `.local/`.

## Refactor acceptance — 2026-09-12

A clean checkout reproduced the locked setup with uv 0.11.26 and Python 3.12.14.
All 141 offline tests, Ruff lint/format, ShellCheck, both Ansible syntax checks
and OpenTofu formatting/validation passed. The complete `just ci` gate passed,
including generation, distribution, frontend and PostgreSQL integration checks,
without leaving tracked changes in the validation checkout.

A fresh AWS run exercised standalone Registry planning and the composed K3s
`plan`, `up`, `verify` and `down` commands. Registry TLS/authentication, digest
round trips, three distinct cold workload images, DNS/ClusterIP, both service
restarts, negative-image classification and idempotence passed. Each recorded
exercise digest matched its requested image under the stricter response checks.

Both active OpenTofu states were backed up privately and removed before `down`.
Recovery imported the owned compute and K3s ingress, then removed them in
dependency order. Repeated `down` passed. Independent AWS reads confirmed two
terminated instances, two absent volumes, two absent security groups, no owned
ingress rule, three absent parameters and removal of the temporary IAM
role/profile and transport bucket. The existing network snapshot was unchanged.
Credential scanning found zero matches in 980 examined source, state and report
files. Private evidence and recovery backups remain under ignored `.local/`.
This acceptance establishes infrastructure integration; Molejo product profiles
and the Kind harness were unchanged.
