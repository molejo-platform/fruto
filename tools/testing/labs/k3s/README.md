# Disposable AWS K3s lab

This Molejo test tool composes the existing registry lab with one K3s EC2 server.
It proves private TLS/authenticated image pulls and runnable workloads, then
removes resources in dependency order. It does not install Molejo, publish apps,
provision networks, or provide Kubernetes HA.

## Prerequisites and configuration

Install the pinned Python/Ansible dependencies and local binaries documented in
[`../registry/README.md`](../registry/README.md). Go is also
required to compile a small dependency-free Linux/amd64 acceptance fixture.

Use `config.example.json` as the schema. Store real inputs under ignored `.local/`
with directory mode 0700 and file mode 0600. The nested `registry` object has the
same fields as the standalone registry tool. Select the AWS profile, region,
expected account, existing VPC/public subnet, AMIs, IAM instance profiles and
private nonversioned Ansible transport bucket explicitly. AWS secrets are never
configuration fields. The initial node profile is AL2023 x86_64, t3.small, 16 GiB
root gp3; the registry defaults remain t3.micro and 12 GiB. Disks are encrypted
and deleted with their instances. Both instances use standard CPU credits.

Resolve an exact K3s GitHub release and provide SHA256 checksums for its `k3s`
binary and `install.sh` at that release tag. The playbook checks both before use.
The official installer manages systemd and installs the distribution-compatible
SELinux policy; it never uses the skip-SELinux option. This initial profile does
not pin every OS/RPM dependency or provide offline installation.

The K3s instance profile needs SSM management plus GetParameter on the **registry
run's** username/password parameters, not a new K3s credential namespace. It may
be a separate supplied instance profile. No shared IAM policy is rewritten.
`AmazonSSMManagedInstanceCore` itself grants broad parameter reads; a dedicated
least-privilege lab role should use equivalent agent permissions with parameter
reads restricted to this run. Preflight proves required permissions, not the
absence of every additional privilege in a supplied role.
The caller also needs EC2 security-group-rule lifecycle/tag/read permissions.

Pod/service CIDRs must not overlap each other or any associated VPC IPv4 CIDR.
The run ID must leave four characters for the `-k3s` suffix (maximum 36 here).
Every new run uses a new directory and ID. Inputs cannot be overridden on resume.

## Usage from the Molejo root

```sh
tools/testing/k3s-lab.sh plan --config .local/k3s-inputs.json \
  --run-dir .local/runs/k3s-plan-001
tools/testing/k3s-lab.sh cycle --apply --config .local/k3s-inputs.json \
  --run-dir .local/runs/k3s-cycle-001
```

`plan` performs read-only AWS preflight; it does not promise that all future
permissions, package downloads or AWS capacity are already proven. The concrete
node Terraform plan becomes available after the registry dependency exists.

`cycle` creates and verifies the registry **first**, creates/configures K3s,
verifies integration, and attempts teardown after success or failure. Use this
for acceptance. `cycle_timeout` bounds work, not teardown; the per-component
`timeout` bounds subprocess stages. Cleanup has a separate allowance.

For an intentional retained development session:

```sh
tools/testing/k3s-lab.sh up --apply --config .local/k3s-inputs.json \
  --run-dir .local/runs/k3s-dev-001
tools/testing/k3s-lab.sh verify --apply --run-dir .local/runs/k3s-dev-001
tools/testing/k3s-lab.sh down --apply --run-dir .local/runs/k3s-dev-001
```

`up` retains both instances on success, but attempts cleanup after failure.
`verify` mutates test workloads and restarts services; failed verification retains
that explicitly existing lab for diagnosis. Always finish with `down`.

## Boundaries and evidence

The registry binds its private IP with a certificate containing that IP's SAN.
Only TCP 5000 from the K3s security group is authorized, by a rule owned in the
K3s Terraform state. The K3s SG has no inbound permissions, including public API
or SSH. Public IPv4 addresses provide outbound SSM/package access and have costs.

Ansible installs the public registry CA. A guest-only helper reads Parameter
Store and writes root-only `registries.yaml`; password values never traverse
Ansible's S3 transport, Terraform state, command arguments or reports. This is
node-level authentication with the registry's existing push/pull identity, not
per-app authorization. Kubernetes administration stays on the guest via SSM;
no kubeconfig or node token is exported to the workstation.

The fixture is built locally, has a unique marker per pull, and is uploaded
through the registry's SSM tunnel. The node must not already have that digest.
Acceptance requires a ready Pod with the expected image digest and a Job that
checks DNS, ClusterIP and the marker. Fresh images after registry/K3s restarts
prove that persisted trust/auth still works. A nonexistent image must produce a
positively observed not-found pull error. Read failures never count as absence.

Each component retains its own state/journal in child directories. Use the
**parent** command for recovery. It destroys K3s and its dependent ingress first,
then the registry and credentials. If node cleanup fails, the registry is kept
and the parent reports cleanup failure. Do not run standalone lifecycle commands
against children of a composed run. Keep the full private working directory
until cleanup is proven. A hard kill/power loss requires manual `down`; tags do
not automatically expire resources.

Reports contain checks, immutable image references, observations and cleanup
outcomes. Do not publish raw state, inventories or working directories. OS logs
and arbitrary SSM output are not automatically copied to reports.

## Contributing and validation

Read `AGENTS.md` here and the registry helper instructions before editing.
Keep pure input/network rules in `model.py`, cloud effects in `cluster.py`,
composition in `cli.py`, and acceptance in `verify.py` / the guest helper.
Registry and K3s compose the concrete EC2/OpenTofu helper in `../compute.py`;
K3s alone owns registry-ingress recovery and validation. Node configuration uses
internal composition but its persisted child configuration remains flat and
compatible with version-1 journals. No general provisioner interface is introduced.

Remote checks validate the exact fields and boolean success values for `ready`,
`exercise`, `negative` and `resources` before recording observations or approval.
An exercise must return the digest of its requested image. Unknown fields, wrong
types and failed values are rejected; the guest response format is unchanged.

```sh
just lab-check
tofu fmt -check tools/testing/labs/opentofu/aws-k3s
ANSIBLE_LOCAL_TEMP=/tmp/k3s-syntax \
  .local/venvs/aws-lab/bin/ansible-playbook --syntax-check \
  -i node, tools/testing/labs/ansible/aws-k3s-lab.yml
```

AWS acceptance is separately authorized and creates billable resources. Its
success criterion includes verified destruction and a successful Pod.

## Validated baseline

The 2026-09-12 AWS acceptance passed with K3s v1.36.4+k3s1, the default two
instance sizes/disks, three cold image pulls and executable service checks.
Registry and K3s service restart recovery, missing-image classification,
Ansible idempotency and empty OpenTofu plans passed. A second `down` passed;
independent AWS queries found no remaining owned compute, volumes, groups/rules,
parameters or temporary IAM/bucket prerequisites, and existing networking matched
its captured configuration. That pre-migration validation included the Foundation suite; use `just lab-check`
for the independently owned Molejo lab suite.

The AL2023 host remained in its default SELinux Permissive mode, with the K3s
policy/integration installed. This lab is not a CIS hardening or production
capacity certification. Live account identifiers, credentials and full reports
stay in ignored local working sets.
