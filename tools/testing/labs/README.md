# Disposable infrastructure for Molejo tests

Molejo owns these concrete test stacks. OpenTofu provisions compute and dedicated
security groups on supplied existing networking; Ansible configures the guests.
The Python harness coordinates preflight, verification, durable ownership and
reverse-order teardown. No sibling repository is a runtime dependency.

- [Registry lab](registry/README.md): one small EC2 registry, private TLS and
  Parameter Store credentials, authenticated push/pull and destruction.
- [K3s lab](k3s/README.md): registry first, then one EC2 K3s server, cold image
  pulls, runnable workloads, restart recovery and ordered destruction.

These checks establish infrastructure readiness. Molejo product journeys belong
in `tools/internal/conformance`. Installing Molejo and invoking those profiles
on this target is a subsequent integration, not implemented by these labs.
Foundation remains responsible for its reference installation artifacts.

## Local development

From the Molejo root, install Python >=3.12 and the pinned dependencies:

```sh
uv venv .local/venvs/aws-lab
uv pip install --python .local/venvs/aws-lab/bin/python \
  -r tools/testing/labs/requirements.txt \
  -r tools/testing/labs/requirements-test.txt
ANSIBLE_LOCAL_TEMP=/tmp/molejo-lab-ansible \
  .local/venvs/aws-lab/bin/ansible-galaxy collection install \
  -r tools/testing/labs/collections.yml -p .local/ansible-collections
just lab-check
just script-check
```

`lab-check` runs Ruff and offline unit tests, including checkout isolation. CI
runs this gate without AWS credentials. Live acceptance uses the separate shell
entry points and requires explicit configuration and `--apply`; consult each
lab guide for the remaining binaries and AWS prerequisites.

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
